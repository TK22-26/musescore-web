/*
 * seqd's emulated sequencer core.
 *
 * A userspace model of the parts of the kernel sequencer
 * (linux v6.12 sound/core/seq/) that alsa-lib 1.2.14 exercises for
 * MuseScore 4.7.8 and alsa-utils 1.2.14: clients, ports, subscriptions,
 * the System client with its Announce port, direct event dispatch and the
 * thirteen ioctls those programs issue. Each function names the kernel
 * function it mirrors; the order of side effects (announcements, subscription
 * notifications) follows the kernel's.
 *
 * Deliberately absent, because nothing in the supported call sequences uses
 * them: queues and timers (so subscription and port timestamping never
 * change an event, as in the kernel when the queue does not exist), events
 * written by clients, bounce/error events (only scheduled events bounce),
 * UMP (seqd reports protocol 1.0.2, see seqd.h), and client pool sizes.
 * Their ioctls answer ENOTTY and are logged and counted.
 */
#define _GNU_SOURCE

#include <errno.h>
#include <limits.h>
#include <poll.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

#include "seqd.h"

/*
 * The kernel UAPI is the contract. These sizes, offsets and request numbers
 * are identical on x86_64 and aarch64 (LP64, asm-generic ioctl encoding);
 * a header that disagrees stops the build.
 */
static_assert(sizeof(struct snd_seq_event) == SEQEMU_EVENT_SIZE, "struct snd_seq_event");
static_assert(offsetof(struct snd_seq_event, time) == 4, "snd_seq_event.time");
static_assert(offsetof(struct snd_seq_event, source) == 12, "snd_seq_event.source");
static_assert(offsetof(struct snd_seq_event, dest) == 14, "snd_seq_event.dest");
static_assert(offsetof(struct snd_seq_event, data) == 16, "snd_seq_event.data");
static_assert(sizeof(struct snd_seq_addr) == 2, "struct snd_seq_addr");
static_assert(sizeof(struct snd_seq_running_info) == 16, "struct snd_seq_running_info");
static_assert(sizeof(struct snd_seq_client_info) == 188, "struct snd_seq_client_info");
static_assert(offsetof(struct snd_seq_client_info, reserved) == 140, "snd_seq_client_info.reserved");
static_assert(sizeof(struct snd_seq_port_info) == 168, "struct snd_seq_port_info");
static_assert(offsetof(struct snd_seq_port_info, kernel) == 96, "snd_seq_port_info.kernel");
static_assert(offsetof(struct snd_seq_port_info, time_queue) == 108, "snd_seq_port_info.time_queue");
static_assert(sizeof(struct snd_seq_port_subscribe) == 80, "struct snd_seq_port_subscribe");
static_assert(sizeof(struct snd_seq_query_subs) == 88, "struct snd_seq_query_subs");
static_assert(offsetof(struct snd_seq_query_subs, flags) == 20, "snd_seq_query_subs.flags");
static_assert(SNDRV_SEQ_IOCTL_PVERSION == 0x80045300u, "SNDRV_SEQ_IOCTL_PVERSION");
static_assert(SNDRV_SEQ_IOCTL_CLIENT_ID == 0x80045301u, "SNDRV_SEQ_IOCTL_CLIENT_ID");
static_assert(SNDRV_SEQ_IOCTL_RUNNING_MODE == 0xc0105303u, "SNDRV_SEQ_IOCTL_RUNNING_MODE");
static_assert(SNDRV_SEQ_IOCTL_GET_CLIENT_INFO == 0xc0bc5310u, "SNDRV_SEQ_IOCTL_GET_CLIENT_INFO");
static_assert(SNDRV_SEQ_IOCTL_SET_CLIENT_INFO == 0x40bc5311u, "SNDRV_SEQ_IOCTL_SET_CLIENT_INFO");
static_assert(SNDRV_SEQ_IOCTL_CREATE_PORT == 0xc0a85320u, "SNDRV_SEQ_IOCTL_CREATE_PORT");
static_assert(SNDRV_SEQ_IOCTL_DELETE_PORT == 0x40a85321u, "SNDRV_SEQ_IOCTL_DELETE_PORT");
static_assert(SNDRV_SEQ_IOCTL_GET_PORT_INFO == 0xc0a85322u, "SNDRV_SEQ_IOCTL_GET_PORT_INFO");
static_assert(SNDRV_SEQ_IOCTL_SUBSCRIBE_PORT == 0x40505330u, "SNDRV_SEQ_IOCTL_SUBSCRIBE_PORT");
static_assert(SNDRV_SEQ_IOCTL_UNSUBSCRIBE_PORT == 0x40505331u, "SNDRV_SEQ_IOCTL_UNSUBSCRIBE_PORT");
static_assert(SNDRV_SEQ_IOCTL_QUERY_SUBS == 0xc058534fu, "SNDRV_SEQ_IOCTL_QUERY_SUBS");
static_assert(SNDRV_SEQ_IOCTL_QUERY_NEXT_CLIENT == 0xc0bc5351u, "SNDRV_SEQ_IOCTL_QUERY_NEXT_CLIENT");
static_assert(SNDRV_SEQ_IOCTL_QUERY_NEXT_PORT == 0xc0a85352u, "SNDRV_SEQ_IOCTL_QUERY_NEXT_PORT");
/* alsa-lib accepts any 1.0.x kernel (SNDRV_PROTOCOL_INCOMPATIBLE compares major and minor) */
static_assert(SNDRV_PROTOCOL_MAJOR(SNDRV_SEQ_VERSION) == SNDRV_PROTOCOL_MAJOR(SEQD_PROTOCOL_VERSION) &&
	      SNDRV_PROTOCOL_MINOR(SNDRV_SEQ_VERSION) == SNDRV_PROTOCOL_MINOR(SEQD_PROTOCOL_VERSION),
	      "seqd's protocol version must be compatible with the UAPI header's");

#define NAME_SIZE 64 /* client and port names, as in the UAPI structs */

struct seqd_port {
	struct seqd_port *next; /* ascending port numbers, like the kernel's list */
	struct snd_seq_addr addr;
	char name[NAME_SIZE];
	unsigned int capability;
	unsigned int type;
	int midi_channels;
	int midi_voices;
	int synth_voices;
	bool timestamping;
	bool time_real;
	unsigned char time_queue;
};

struct seqd_client {
	int number;
	snd_seq_client_type_t type;
	char name[NAME_SIZE];
	unsigned int filter;
	unsigned char event_filter[32];
	unsigned int group_filter;
	int event_lost;
	int num_ports;
	pid_t pid; /* user clients: the process that opened the device */
	bool accept_input;
	bool accept_output;
	struct seqd_port *ports;
	/*
	 * seqd's end of the event socket (the kernel's input FIFO), or -1 for
	 * clients that live inside seqd (System, Browser MIDI).
	 */
	int data_fd;
	bool event_socket_closed; /* the reader's end is gone */
	bool queue_full;          /* in a run of dropped events */
	unsigned long long dropped_in_run;
	bool stray_data_logged;
};

/*
 * One connection. The kernel links it into the sender port's c_src group
 * and the destination port's c_dest group; here every subscription sits in
 * one list in creation order and the two flags say which groups it is in.
 * Filtering that list by port yields each group in the kernel's order
 * (list_add_tail on both groups when the connection is made).
 */
struct seqd_subscription {
	struct seqd_subscription *prev;
	struct seqd_subscription *next;
	struct snd_seq_port_subscribe info;
	bool on_src;
	bool on_dest;
};

static struct seqd_client *clients[SEQD_MAX_CLIENTS];
static struct seqd_subscription *subs_head;
static struct seqd_subscription *subs_tail;
static struct seqd_client *system_client;
static struct seqd_client *browser_midi;

/* ------------------------------------------------------------------ */
/* lookups                                                             */

/* snd_seq_client_use_ptr() */
static struct seqd_client *client_ptr(int number)
{
	if (number < 0 || number >= SEQD_MAX_CLIENTS)
		return NULL;
	return clients[number];
}

/* snd_seq_port_use_ptr() */
static struct seqd_port *port_ptr(const struct seqd_client *client, int number)
{
	if (client == NULL)
		return NULL;
	for (struct seqd_port *p = client->ports; p != NULL; p = p->next)
		if (p->addr.port == number)
			return p;
	return NULL;
}

/* get_client_port() in seq_ports.c */
static struct seqd_port *client_port(const struct snd_seq_addr *addr, struct seqd_client **client)
{
	*client = client_ptr(addr->client);
	return port_ptr(*client, addr->port);
}

static bool addr_eq(const struct snd_seq_addr *a, const struct snd_seq_addr *b)
{
	return a->client == b->client && a->port == b->port;
}

/* check_port_perm() */
static bool port_perm(const struct seqd_port *port, unsigned int flags)
{
	return (port->capability & flags) == flags;
}

/* strscpy(dst, src, NAME_SIZE): at most 63 characters, always terminated. */
static void copy_name(char *dst, const char *src)
{
	size_t len = strnlen(src, NAME_SIZE - 1);

	memcpy(dst, src, len);
	memset(dst + len, 0, NAME_SIZE - len);
}

/* ------------------------------------------------------------------ */
/* event delivery                                                      */

/*
 * snd_seq_fifo_event_in() for a user client: one packet on its event
 * socket. A full socket is the kernel's FIFO overflow: the event is dropped.
 * The kernel would also make the reader's next read() fail with ENOSPC; the
 * emulation logs the run of drops instead (see README).
 */
static void enqueue_event(struct seqd_client *dest, const struct snd_seq_event *event)
{
	ssize_t n;

	if (dest->event_socket_closed)
		return;
	n = send(dest->data_fd, event, sizeof *event, MSG_DONTWAIT | MSG_NOSIGNAL);
	if (n == (ssize_t)sizeof *event) {
		if (dest->queue_full) {
			seqd_log("client %d (%s) is reading events again; %llu events were dropped while its queue was full",
				 dest->number, dest->name, dest->dropped_in_run);
			dest->queue_full = false;
			dest->dropped_in_run = 0;
		}
		return;
	}
	if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
		if (!dest->queue_full) {
			seqd_log("client %d (%s) is not reading events: its queue is full, so events for it are dropped until it reads",
				 dest->number, dest->name);
			dest->queue_full = true;
		}
		dest->dropped_in_run++;
		seqd_counters.dropped_events++;
		return;
	}
	if (n < 0 && (errno == EPIPE || errno == ECONNRESET || errno == ECONNREFUSED)) {
		seqd_log("client %d (%s): its descriptor is closed; events for it are discarded",
			 dest->number, dest->name);
		dest->event_socket_closed = true;
		return;
	}
	if (n < 0)
		seqd_log("client %d (%s): sending an event failed: %s; the event is lost",
			 dest->number, dest->name, strerror(errno));
	else
		seqd_log("client %d (%s): the event socket took %zd of %zu bytes; the event is lost",
			 dest->number, dest->name, n, sizeof *event);
	seqd_counters.dropped_events++;
}

/*
 * snd_seq_deliver_single_event() for a direct event (no bounce): the
 * destination client must exist, accept input and pass its event filter,
 * and the destination port must exist and be writable. Port timestamping
 * needs a queue (update_timestamp_of_queue() finds none) and changes
 * nothing.
 */
static void deliver_single_event(const struct snd_seq_event *event)
{
	struct seqd_client *dest = client_ptr(event->dest.client);
	struct seqd_port *port;

	if (dest == NULL || !dest->accept_input)
		return;
	if ((dest->filter & SNDRV_SEQ_FILTER_USE_EVENT) != 0 &&
	    (dest->event_filter[event->type / 8] & (1u << (event->type % 8))) == 0)
		return;
	port = port_ptr(dest, event->dest.port);
	if (port == NULL || !port_perm(port, SNDRV_SEQ_PORT_CAP_WRITE))
		return;
	if (dest->data_fd < 0)
		return; /* a client inside seqd takes no input */
	enqueue_event(dest, event);
}

/* __deliver_to_subscribers(): every connection whose both ends are linked. */
static void deliver_to_subscribers(const struct seqd_client *from, const struct snd_seq_event *event)
{
	const struct seqd_port *src = port_ptr(from, event->source.port);

	if (src == NULL)
		return;
	for (const struct seqd_subscription *s = subs_head; s != NULL; s = s->next) {
		struct snd_seq_event copy;

		if (!s->on_src || !s->on_dest || !addr_eq(&s->info.sender, &src->addr))
			continue;
		copy = *event;
		copy.dest = s->info.dest;
		deliver_single_event(&copy);
	}
}

/* snd_seq_kernel_client_dispatch() followed by snd_seq_deliver_event(). */
static void kernel_dispatch(const struct seqd_client *from, struct snd_seq_event *event)
{
	event->queue = SNDRV_SEQ_QUEUE_DIRECT;
	event->source.client = (unsigned char)from->number;
	if (!from->accept_output)
		return;
	if (event->dest.client == SNDRV_SEQ_ADDRESS_SUBSCRIBERS)
		deliver_to_subscribers(from, event);
	else
		deliver_single_event(event);
}

/* snd_seq_system_broadcast() (seq_system.c) */
static void system_broadcast(int client, int port, int type)
{
	struct snd_seq_event event;

	memset(&event, 0, sizeof event);
	event.type = (snd_seq_event_type_t)type;
	event.flags = SNDRV_SEQ_EVENT_LENGTH_FIXED;
	event.source.client = SNDRV_SEQ_CLIENT_SYSTEM;
	event.source.port = SNDRV_SEQ_PORT_SYSTEM_ANNOUNCE;
	event.dest.client = SNDRV_SEQ_ADDRESS_SUBSCRIBERS;
	event.data.addr.client = (unsigned char)client;
	event.data.addr.port = (unsigned char)port;
	kernel_dispatch(system_client, &event);
}

/* snd_seq_client_notify_subscription() with snd_seq_system_notify() */
static void notify_subscription(int client, int port, const struct snd_seq_port_subscribe *info, int type)
{
	struct snd_seq_event event;

	memset(&event, 0, sizeof event);
	event.type = (snd_seq_event_type_t)type;
	event.flags = SNDRV_SEQ_EVENT_LENGTH_FIXED;
	event.source.client = SNDRV_SEQ_CLIENT_SYSTEM;
	event.source.port = SNDRV_SEQ_PORT_SYSTEM_ANNOUNCE;
	event.dest.client = (unsigned char)client;
	event.dest.port = (unsigned char)port;
	event.data.connect.dest = info->dest;
	event.data.connect.sender = info->sender;
	kernel_dispatch(system_client, &event);
}

/* ------------------------------------------------------------------ */
/* subscriptions (seq_ports.c)                                         */

static bool in_group(const struct seqd_subscription *s, const struct snd_seq_addr *port, bool is_src)
{
	if (is_src)
		return s->on_src && addr_eq(&s->info.sender, port);
	return s->on_dest && addr_eq(&s->info.dest, port);
}

/* grp->count */
static int group_count(const struct snd_seq_addr *port, bool is_src)
{
	int count = 0;

	for (const struct seqd_subscription *s = subs_head; s != NULL; s = s->next)
		if (in_group(s, port, is_src))
			count++;
	return count;
}

/*
 * grp->exclusive: an exclusive connection needs an empty group and blocks
 * further ones, so the group is exclusive exactly when it holds one.
 */
static bool group_exclusive(const struct snd_seq_addr *port, bool is_src)
{
	for (const struct seqd_subscription *s = subs_head; s != NULL; s = s->next)
		if (in_group(s, port, is_src) && (s->info.flags & SNDRV_SEQ_PORT_SUBS_EXCLUSIVE) != 0)
			return true;
	return false;
}

/* match_subs_info(): r is the request, s a connection */
static bool match_subs_info(const struct snd_seq_port_subscribe *r, const struct snd_seq_port_subscribe *s)
{
	if (addr_eq(&r->sender, &s->sender) && addr_eq(&r->dest, &s->dest)) {
		if (r->flags != 0 && r->flags == s->flags)
			return r->queue == s->queue;
		if (r->flags == 0)
			return true;
	}
	return false;
}

static struct seqd_subscription *subscription_new(const struct snd_seq_port_subscribe *info)
{
	struct seqd_subscription *s = calloc(1, sizeof *s);

	if (s == NULL)
		return NULL;
	s->info = *info;
	s->prev = subs_tail;
	if (subs_tail != NULL)
		subs_tail->next = s;
	else
		subs_head = s;
	subs_tail = s;
	return s;
}

static void subscription_free(struct seqd_subscription *s)
{
	if (s->prev != NULL)
		s->prev->next = s->next;
	else
		subs_head = s->next;
	if (s->next != NULL)
		s->next->prev = s->prev;
	else
		subs_tail = s->prev;
	free(s);
}

static void log_browser_midi_link(const struct snd_seq_port_subscribe *info, const char *change)
{
	const struct seqd_client *dest;

	if (info->sender.client != browser_midi->number || info->sender.port != 0)
		return;
	dest = client_ptr(info->dest.client);
	seqd_log("client %d (%s) port %d %s Browser MIDI", info->dest.client,
		 dest != NULL ? dest->name : "gone", info->dest.port, change);
}

/*
 * check_and_subscribe_port() with subscribe_port(): user ports have no
 * open callbacks; the owner of the port is told when someone else made the
 * connection (ack).
 */
static int check_and_subscribe_port(const struct seqd_client *owner, const struct seqd_port *port,
				    struct seqd_subscription *sub, bool is_src, bool exclusive, bool ack)
{
	if (exclusive) {
		if (group_count(&port->addr, is_src) > 0)
			return -EBUSY;
	} else {
		if (group_exclusive(&port->addr, is_src))
			return -EBUSY;
		for (const struct seqd_subscription *s = subs_head; s != NULL; s = s->next)
			if (in_group(s, &port->addr, is_src) && match_subs_info(&sub->info, &s->info))
				return -EBUSY;
	}
	if (ack && owner->type == USER_CLIENT)
		notify_subscription(port->addr.client, port->addr.port, &sub->info,
				    SNDRV_SEQ_EVENT_PORT_SUBSCRIBED);
	if (is_src)
		sub->on_src = true;
	else
		sub->on_dest = true;
	return 0;
}

/* delete_and_unsubscribe_port() with unsubscribe_port() */
static void delete_and_unsubscribe_port(const struct seqd_client *owner, const struct seqd_port *port,
					struct seqd_subscription *sub, bool is_src, bool ack)
{
	bool *linked = is_src ? &sub->on_src : &sub->on_dest;

	if (!*linked)
		return;
	*linked = false;
	if (ack && owner->type == USER_CLIENT)
		notify_subscription(port->addr.client, port->addr.port, &sub->info,
				    SNDRV_SEQ_EVENT_PORT_UNSUBSCRIBED);
}

/* snd_seq_port_connect() */
static int port_connect(const struct seqd_client *connector, const struct seqd_client *sender,
			const struct seqd_port *sport, const struct seqd_client *receiver,
			const struct seqd_port *dport, const struct snd_seq_port_subscribe *info)
{
	const bool exclusive = (info->flags & SNDRV_SEQ_PORT_SUBS_EXCLUSIVE) != 0;
	struct seqd_subscription *sub = subscription_new(info);
	int err;

	if (sub == NULL)
		return -ENOMEM;
	err = check_and_subscribe_port(sender, sport, sub, true, exclusive,
				       connector->number != sender->number);
	if (err < 0)
		goto error;
	err = check_and_subscribe_port(receiver, dport, sub, false, exclusive,
				       connector->number != receiver->number);
	if (err < 0)
		goto error_dest;
	return 0;

error_dest:
	delete_and_unsubscribe_port(sender, sport, sub, true, connector->number != sender->number);
error:
	subscription_free(sub);
	return err;
}

/* snd_seq_port_disconnect(): the first matching connection in the destination's group */
static int port_disconnect(const struct seqd_client *connector, const struct seqd_client *sender,
			   const struct seqd_port *sport, const struct seqd_client *receiver,
			   const struct seqd_port *dport, const struct snd_seq_port_subscribe *info)
{
	struct seqd_subscription *sub;

	for (sub = subs_head; sub != NULL; sub = sub->next)
		if (in_group(sub, &dport->addr, false) && match_subs_info(info, &sub->info))
			break;
	if (sub == NULL)
		return -ENOENT;
	delete_and_unsubscribe_port(receiver, dport, sub, false, connector->number != receiver->number);
	delete_and_unsubscribe_port(sender, sport, sub, true, connector->number != sender->number);
	subscription_free(sub);
	return 0;
}

/*
 * clear_subscriber_list(): the port is being deleted. Each connection is
 * unlinked here without notice; the other end, when its port can still be
 * found, is unlinked with a notification to its owner. A connection whose
 * other end cannot be found (being deleted too) is freed once both ends are
 * unlinked.
 */
static void clear_subscriber_list(const struct seqd_client *client, const struct seqd_port *port, bool is_src)
{
	struct seqd_subscription *s = subs_head;

	while (s != NULL) {
		struct seqd_subscription *next = s->next;
		struct seqd_client *other_client;
		struct seqd_port *other;

		if (!in_group(s, &port->addr, is_src)) {
			s = next;
			continue;
		}
		other = client_port(is_src ? &s->info.dest : &s->info.sender, &other_client);
		if (!is_src)
			log_browser_midi_link(&s->info, "was deleted, ending its connection from");
		delete_and_unsubscribe_port(client, port, s, is_src, false);
		if (other != NULL)
			delete_and_unsubscribe_port(other_client, other, s, !is_src, true);
		if (!s->on_src && !s->on_dest)
			subscription_free(s);
		s = next;
	}
}

/* ------------------------------------------------------------------ */
/* ports (seq_ports.c)                                                 */

/* snd_seq_create_port(): port < 0 takes the lowest free number. */
static int create_port(struct seqd_client *client, int port, struct seqd_port **created)
{
	struct seqd_port **link = &client->ports;
	struct seqd_port *new_port;
	int num = port > 0 ? port : 0;

	*created = NULL;
	if (client->num_ports >= SEQD_MAX_PORTS) {
		seqd_log("client %d (%s) has %d ports, the most a client can have",
			 client->number, client->name, SEQD_MAX_PORTS);
		return -EINVAL;
	}
	new_port = calloc(1, sizeof *new_port);
	if (new_port == NULL)
		return -ENOMEM;
	for (struct seqd_port *p = client->ports; p != NULL; p = p->next) {
		if (p->addr.port == port) {
			free(new_port);
			return -EBUSY;
		}
		if (p->addr.port > num)
			break;
		if (port < 0)
			num = p->addr.port + 1;
		link = &p->next;
	}
	new_port->next = *link;
	*link = new_port;
	client->num_ports++;
	new_port->addr.client = (unsigned char)client->number;
	new_port->addr.port = (unsigned char)num;
	if (snprintf(new_port->name, sizeof new_port->name, "port-%d", num) < 0)
		new_port->name[0] = '\0';
	*created = new_port;
	return 0;
}

/*
 * snd_seq_set_port_info(). direction, ump_group and
 * SNDRV_SEQ_PORT_FLG_IS_MIDI1 belong to protocol 1.0.3 and later and are not
 * interpreted at 1.0.2.
 */
static void set_port_info(struct seqd_port *port, const struct snd_seq_port_info *info)
{
	if (info->name[0] != '\0')
		copy_name(port->name, info->name);
	port->capability = info->capability;
	port->type = info->type;
	port->midi_channels = info->midi_channels;
	port->midi_voices = info->midi_voices;
	port->synth_voices = info->synth_voices;
	port->timestamping = (info->flags & SNDRV_SEQ_PORT_FLG_TIMESTAMP) != 0;
	port->time_real = (info->flags & SNDRV_SEQ_PORT_FLG_TIME_REAL) != 0;
	port->time_queue = info->time_queue;
}

/* snd_seq_get_port_info(); fields it does not set keep the caller's bytes. */
static void get_port_info(const struct seqd_port *port, struct snd_seq_port_info *info)
{
	strcpy(info->name, port->name);
	info->capability = port->capability;
	info->type = port->type;
	info->midi_channels = port->midi_channels;
	info->midi_voices = port->midi_voices;
	info->synth_voices = port->synth_voices;
	info->read_use = group_count(&port->addr, true);
	info->write_use = group_count(&port->addr, false);
	info->flags = 0;
	if (port->timestamping) {
		info->flags |= SNDRV_SEQ_PORT_FLG_TIMESTAMP;
		if (port->time_real)
			info->flags |= SNDRV_SEQ_PORT_FLG_TIME_REAL;
		info->time_queue = port->time_queue;
	}
}

/* port_delete(): the port is already unlinked from its client. */
static void port_delete(const struct seqd_client *client, struct seqd_port *port)
{
	clear_subscriber_list(client, port, true);
	clear_subscriber_list(client, port, false);
	free(port);
}

/* snd_seq_delete_port() */
static int delete_port(struct seqd_client *client, int number)
{
	for (struct seqd_port **link = &client->ports; *link != NULL; link = &(*link)->next) {
		struct seqd_port *port = *link;

		if (port->addr.port == number) {
			*link = port->next;
			client->num_ports--;
			port_delete(client, port);
			return 0;
		}
	}
	return -ENOENT;
}

/* snd_seq_delete_all_ports(): each port is announced gone before it is deleted. */
static void delete_all_ports(struct seqd_client *client)
{
	struct seqd_port *port = client->ports;

	client->ports = NULL;
	client->num_ports = 0;
	while (port != NULL) {
		struct seqd_port *next = port->next;

		system_broadcast(port->addr.client, port->addr.port, SNDRV_SEQ_EVENT_PORT_EXIT);
		port_delete(client, port);
		port = next;
	}
}

/* snd_seq_ioctl_create_port() after its permission checks */
static int create_port_from_info(struct seqd_client *client, struct snd_seq_port_info *info)
{
	struct seqd_port *port;
	int port_idx = (info->flags & SNDRV_SEQ_PORT_FLG_GIVEN_PORT) != 0 ? info->addr.port : -1;
	int err;

	if (port_idx >= SNDRV_SEQ_ADDRESS_UNKNOWN)
		return -EINVAL;
	err = create_port(client, port_idx, &port);
	if (err < 0)
		return err;
	info->addr = port->addr;
	set_port_info(port, info);
	system_broadcast(port->addr.client, port->addr.port, SNDRV_SEQ_EVENT_PORT_START);
	return 0;
}

/* snd_seq_port_query_nearest() */
static struct seqd_port *query_nearest(const struct seqd_client *client, const struct snd_seq_port_info *pinfo)
{
	const bool check_inactive = (pinfo->capability & SNDRV_SEQ_PORT_CAP_INACTIVE) != 0;
	const int num = pinfo->addr.port;
	struct seqd_port *found = NULL;

	for (struct seqd_port *p = client->ports; p != NULL; p = p->next) {
		if ((p->capability & SNDRV_SEQ_PORT_CAP_INACTIVE) != 0 && !check_inactive)
			continue;
		if (p->addr.port < num)
			continue;
		if (p->addr.port == num) {
			found = p;
			break;
		}
		if (found == NULL || p->addr.port < found->addr.port)
			found = p;
	}
	return found;
}

/* ------------------------------------------------------------------ */
/* clients (seq_clientmgr.c)                                           */

/* get_client_info(); name is copied with strcpy() as the kernel does. */
static void get_client_info(const struct seqd_client *c, struct snd_seq_client_info *info)
{
	info->client = c->number;
	info->type = c->type;
	strcpy(info->name, c->name);
	info->filter = c->filter;
	info->event_lost = c->event_lost;
	memcpy(info->event_filter, c->event_filter, sizeof info->event_filter);
	info->group_filter = c->group_filter;
	info->num_ports = c->num_ports;
	info->pid = c->type == USER_CLIENT ? c->pid : -1;
	info->card = -1; /* user clients, and kernel clients without a card (System) */
	info->midi_version = SNDRV_SEQ_CLIENT_LEGACY_MIDI;
	memset(info->reserved, 0, sizeof info->reserved);
}

static struct seqd_client *client_new(int number, snd_seq_client_type_t type, const char *name,
				      pid_t pid, bool accept_input, bool accept_output, int data_fd)
{
	struct seqd_client *c = calloc(1, sizeof *c);

	if (c == NULL)
		return NULL;
	c->number = number;
	c->type = type;
	copy_name(c->name, name);
	c->pid = pid;
	c->accept_input = accept_input;
	c->accept_output = accept_output;
	c->data_fd = data_fd;
	clients[number] = c;
	return c;
}

/* snd_seq_open() with seq_create_client1(-1, ...) */
struct seqd_client *seqd_client_open(uint32_t mode, pid_t pid, int data_fd, int *error)
{
	struct seqd_client *c;
	char name[NAME_SIZE];
	int number;

	for (number = SEQD_DYNAMIC_CLIENTS_BEGIN; number < SEQD_MAX_CLIENTS; number++)
		if (clients[number] == NULL)
			break;
	if (number == SEQD_MAX_CLIENTS) {
		seqd_log("pid %d opened the device, but all %d client numbers from %d are in use; answered ENOMEM as the kernel does",
			 (int)pid, SEQD_MAX_CLIENTS - SEQD_DYNAMIC_CLIENTS_BEGIN, SEQD_DYNAMIC_CLIENTS_BEGIN);
		*error = ENOMEM;
		return NULL;
	}
	if (snprintf(name, sizeof name, "Client-%d", number) < 0)
		name[0] = '\0';
	c = client_new(number, USER_CLIENT, name, pid, (mode & SEQEMU_OPEN_INPUT) != 0,
		       (mode & SEQEMU_OPEN_OUTPUT) != 0, data_fd);
	if (c == NULL) {
		*error = ENOMEM;
		return NULL;
	}
	system_broadcast(number, 0, SNDRV_SEQ_EVENT_CLIENT_START);
	return c;
}

/*
 * snd_seq_release() -> seq_free_client(): the client leaves the table
 * first, so lookups during port deletion no longer find it; then its ports
 * go, then its exit is announced.
 */
void seqd_client_close(struct seqd_client *client)
{
	const int number = client->number;

	clients[number] = NULL;
	delete_all_ports(client);
	if (client->queue_full)
		seqd_log("client %d (%s) closed; %llu events were dropped while its queue was full",
			 number, client->name, client->dropped_in_run);
	if (client->data_fd >= 0)
		close(client->data_fd);
	free(client);
	system_broadcast(number, 0, SNDRV_SEQ_EVENT_CLIENT_EXIT);
}

int seqd_client_number(const struct seqd_client *client)
{
	return client->number;
}

const char *seqd_client_name(const struct seqd_client *client)
{
	return client->name;
}

int seqd_client_poll_fd(const struct seqd_client *client)
{
	return client->data_fd >= 0 && !client->event_socket_closed ? client->data_fd : -1;
}

/*
 * Nothing should arrive on seqd's end of the event socket: write() is
 * forwarded as a request. Data sent with send(), writev() and the like is
 * discarded and reported once. A hangup means every descriptor of the
 * reader's end is closed.
 */
void seqd_client_event_socket_ready(struct seqd_client *client, short revents)
{
	if ((revents & POLLIN) != 0) {
		unsigned char scratch[256];
		size_t bytes = 0;

		for (int i = 0; i < 64; i++) {
			ssize_t n = recv(client->data_fd, scratch, sizeof scratch, MSG_DONTWAIT | MSG_TRUNC);

			if (n <= 0)
				break;
			bytes += (size_t)n;
		}
		if (bytes > 0 && !client->stray_data_logged) {
			seqd_log("client %d (%s) sent %zu bytes on its event socket without write(); seqd discards such data (reported once per client)",
				 client->number, client->name, bytes);
			client->stray_data_logged = true;
		}
	}
	if ((revents & (POLLHUP | POLLERR)) != 0)
		client->event_socket_closed = true;
}

/* ------------------------------------------------------------------ */
/* ioctl handlers (seq_clientmgr.c); each returns 0 or -errno          */

static int ioctl_pversion(struct seqd_client *client, void *arg)
{
	(void)client;
	*(int *)arg = SEQD_PROTOCOL_VERSION;
	return 0;
}

static int ioctl_client_id(struct seqd_client *client, void *arg)
{
	*(int *)arg = client->number;
	return 0;
}

/*
 * snd_seq_ioctl_running_mode(): validates the caller's byte order and word
 * size. convert32 only matters for 32-bit callers reading variable-length
 * events, which seqd never delivers.
 */
static int ioctl_running_mode(struct seqd_client *client, void *arg)
{
	const struct snd_seq_running_info *info = arg;

	(void)client;
	if (client_ptr(info->client) == NULL)
		return -ENOENT;
#if defined(__BYTE_ORDER__) && __BYTE_ORDER__ == __ORDER_BIG_ENDIAN__
	if (!info->big_endian)
		return -EINVAL;
#else
	if (info->big_endian)
		return -EINVAL;
#endif
	if (info->cpu_mode > sizeof(long))
		return -EINVAL;
	return 0;
}

static int ioctl_get_client_info(struct seqd_client *client, void *arg)
{
	struct snd_seq_client_info *info = arg;
	const struct seqd_client *c = client_ptr(info->client);

	(void)client;
	if (c == NULL)
		return -ENOENT;
	get_client_info(c, info);
	return 0;
}

/*
 * snd_seq_ioctl_set_client_info() for a client that never issued
 * USER_PVERSION (seqd does not offer it at 1.0.2): midi_version is neither
 * checked nor stored.
 */
static int ioctl_set_client_info(struct seqd_client *client, void *arg)
{
	const struct snd_seq_client_info *info = arg;

	if (client->number != info->client)
		return -EPERM;
	if (client->type != info->type)
		return -EINVAL;
	if (info->name[0] != '\0')
		copy_name(client->name, info->name);
	client->filter = info->filter;
	client->event_lost = info->event_lost;
	memcpy(client->event_filter, info->event_filter, sizeof client->event_filter);
	client->group_filter = info->group_filter;
	return 0;
}

/*
 * snd_seq_ioctl_create_port(). SNDRV_SEQ_PORT_CAP_UMP_ENDPOINT is a plain
 * capability bit at protocol 1.0.2.
 */
static int ioctl_create_port(struct seqd_client *client, void *arg)
{
	struct snd_seq_port_info *info = arg;

	if (info->addr.client != client->number)
		return -EPERM;
	if (client->type == USER_CLIENT && info->kernel != NULL)
		return -EINVAL;
	return create_port_from_info(client, info);
}

static int ioctl_delete_port(struct seqd_client *client, void *arg)
{
	const struct snd_seq_port_info *info = arg;
	int err;

	if (info->addr.client != client->number)
		return -EPERM;
	err = delete_port(client, info->addr.port);
	if (err >= 0)
		system_broadcast(client->number, info->addr.port, SNDRV_SEQ_EVENT_PORT_EXIT);
	return err;
}

static int ioctl_get_port_info(struct seqd_client *client, void *arg)
{
	struct snd_seq_port_info *info = arg;
	const struct seqd_client *c = client_ptr(info->addr.client);
	const struct seqd_port *port;

	(void)client;
	if (c == NULL)
		return -ENXIO;
	port = port_ptr(c, info->addr.port);
	if (port == NULL)
		return -ENOENT;
	get_port_info(port, info);
	return 0;
}

#define PERM_RD (SNDRV_SEQ_PORT_CAP_READ | SNDRV_SEQ_PORT_CAP_SUBS_READ)
#define PERM_WR (SNDRV_SEQ_PORT_CAP_WRITE | SNDRV_SEQ_PORT_CAP_SUBS_WRITE)

/* check_subscription_permission() */
static int check_subscription_permission(const struct seqd_client *client, const struct seqd_port *sport,
					 const struct seqd_port *dport,
					 const struct snd_seq_port_subscribe *subs)
{
	if (client->number != subs->sender.client && client->number != subs->dest.client) {
		/* connection by a third client: both ports must allow export */
		if (port_perm(sport, SNDRV_SEQ_PORT_CAP_NO_EXPORT))
			return -EPERM;
		if (port_perm(dport, SNDRV_SEQ_PORT_CAP_NO_EXPORT))
			return -EPERM;
	}
	if (client->number != subs->sender.client && !port_perm(sport, PERM_RD))
		return -EPERM;
	if (client->number != subs->dest.client && !port_perm(dport, PERM_WR))
		return -EPERM;
	return 0;
}

/* Resolves both ends of a subscribe request; false when one is missing. */
static bool subscription_ends(const struct snd_seq_port_subscribe *subs, struct seqd_client **sender,
			      struct seqd_port **sport, struct seqd_client **receiver,
			      struct seqd_port **dport)
{
	*receiver = client_ptr(subs->dest.client);
	if (*receiver == NULL)
		return false;
	*sender = client_ptr(subs->sender.client);
	if (*sender == NULL)
		return false;
	*sport = port_ptr(*sender, subs->sender.port);
	if (*sport == NULL)
		return false;
	*dport = port_ptr(*receiver, subs->dest.port);
	return *dport != NULL;
}

static int ioctl_subscribe_port(struct seqd_client *client, void *arg)
{
	const struct snd_seq_port_subscribe *subs = arg;
	struct seqd_client *sender, *receiver;
	struct seqd_port *sport, *dport;
	int result;

	if (!subscription_ends(subs, &sender, &sport, &receiver, &dport))
		return -EINVAL;
	result = check_subscription_permission(client, sport, dport, subs);
	if (result < 0)
		return result;
	result = port_connect(client, sender, sport, receiver, dport, subs);
	if (result == 0) {
		notify_subscription(SNDRV_SEQ_ADDRESS_SUBSCRIBERS, 0, subs, SNDRV_SEQ_EVENT_PORT_SUBSCRIBED);
		log_browser_midi_link(subs, "subscribed to");
	}
	return result;
}

static int ioctl_unsubscribe_port(struct seqd_client *client, void *arg)
{
	const struct snd_seq_port_subscribe *subs = arg;
	struct seqd_client *sender, *receiver;
	struct seqd_port *sport, *dport;
	int result;

	if (!subscription_ends(subs, &sender, &sport, &receiver, &dport))
		return -ENXIO;
	result = check_subscription_permission(client, sport, dport, subs);
	if (result < 0)
		return result;
	result = port_disconnect(client, sender, sport, receiver, dport, subs);
	if (result == 0) {
		notify_subscription(SNDRV_SEQ_ADDRESS_SUBSCRIBERS, 0, subs, SNDRV_SEQ_EVENT_PORT_UNSUBSCRIBED);
		log_browser_midi_link(subs, "unsubscribed from");
	}
	return result;
}

/* snd_seq_ioctl_query_subs() */
static int ioctl_query_subs(struct seqd_client *client, void *arg)
{
	struct snd_seq_query_subs *subs = arg;
	const struct seqd_client *c = client_ptr(subs->root.client);
	const struct seqd_port *port;
	bool is_src;
	int i = 0;

	(void)client;
	if (c == NULL)
		return -ENXIO;
	port = port_ptr(c, subs->root.port);
	if (port == NULL)
		return -ENXIO;
	switch (subs->type) {
	case SNDRV_SEQ_QUERY_SUBS_READ:
		is_src = true;
		break;
	case SNDRV_SEQ_QUERY_SUBS_WRITE:
		is_src = false;
		break;
	default:
		return -ENXIO;
	}
	subs->num_subs = group_count(&port->addr, is_src);
	for (const struct seqd_subscription *s = subs_head; s != NULL; s = s->next) {
		if (!in_group(s, &port->addr, is_src))
			continue;
		if (i++ == subs->index) {
			subs->addr = is_src ? s->info.dest : s->info.sender;
			subs->flags = s->info.flags;
			subs->queue = s->info.queue;
			return 0;
		}
	}
	return -ENOENT;
}

/* snd_seq_ioctl_query_next_client() */
static int ioctl_query_next_client(struct seqd_client *client, void *arg)
{
	struct snd_seq_client_info *info = arg;
	const struct seqd_client *c = NULL;

	(void)client;
	if (info->client < INT_MAX)
		info->client++;
	if (info->client < 0)
		info->client = 0;
	for (; info->client < SEQD_MAX_CLIENTS; info->client++) {
		c = client_ptr(info->client);
		if (c != NULL)
			break;
	}
	if (c == NULL)
		return -ENOENT;
	get_client_info(c, info);
	return 0;
}

/* snd_seq_ioctl_query_next_port(); addr.port is unsigned char, so -1 wraps to 0 */
static int ioctl_query_next_port(struct seqd_client *client, void *arg)
{
	struct snd_seq_port_info *info = arg;
	const struct seqd_client *c = client_ptr(info->addr.client);
	const struct seqd_port *port;

	(void)client;
	if (c == NULL)
		return -ENXIO;
	info->addr.port++;
	port = query_nearest(c, info);
	if (port == NULL)
		return -ENOENT;
	info->addr = port->addr;
	get_port_info(port, info);
	return 0;
}

/* ------------------------------------------------------------------ */
/* ioctl dispatch (snd_seq_ioctl())                                    */

typedef int (*ioctl_handler)(struct seqd_client *client, void *arg);

/*
 * Every request the v6.12 kernel answers on /dev/snd/seq (its
 * ioctl_handlers[] table plus the UMP requests it handles before the table).
 * A NULL handler is one seqd does not implement: answered ENOTTY, logged and
 * counted as unimplemented. Requests outside this table are answered ENOTTY
 * as the kernel answers them, and counted as unknown.
 */
static const struct seq_ioctl {
	uint32_t cmd;
	const char *name;
	ioctl_handler handler;
} seq_ioctls[] = {
#define SEQ_IOCTL(cmd, handler) { cmd, #cmd, handler }
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_PVERSION, ioctl_pversion),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_USER_PVERSION, NULL),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_CLIENT_ID, ioctl_client_id),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_SYSTEM_INFO, NULL),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_RUNNING_MODE, ioctl_running_mode),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_GET_CLIENT_INFO, ioctl_get_client_info),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_SET_CLIENT_INFO, ioctl_set_client_info),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_GET_CLIENT_UMP_INFO, NULL),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_SET_CLIENT_UMP_INFO, NULL),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_CREATE_PORT, ioctl_create_port),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_DELETE_PORT, ioctl_delete_port),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_GET_PORT_INFO, ioctl_get_port_info),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_SET_PORT_INFO, NULL),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_SUBSCRIBE_PORT, ioctl_subscribe_port),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_UNSUBSCRIBE_PORT, ioctl_unsubscribe_port),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_CREATE_QUEUE, NULL),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_DELETE_QUEUE, NULL),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_GET_QUEUE_INFO, NULL),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_SET_QUEUE_INFO, NULL),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_GET_NAMED_QUEUE, NULL),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_GET_QUEUE_STATUS, NULL),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_GET_QUEUE_TEMPO, NULL),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_SET_QUEUE_TEMPO, NULL),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_GET_QUEUE_TIMER, NULL),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_SET_QUEUE_TIMER, NULL),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_GET_QUEUE_CLIENT, NULL),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_SET_QUEUE_CLIENT, NULL),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_GET_CLIENT_POOL, NULL),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_SET_CLIENT_POOL, NULL),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_REMOVE_EVENTS, NULL),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_QUERY_SUBS, ioctl_query_subs),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_GET_SUBSCRIPTION, NULL),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_QUERY_NEXT_CLIENT, ioctl_query_next_client),
	SEQ_IOCTL(SNDRV_SEQ_IOCTL_QUERY_NEXT_PORT, ioctl_query_next_port),
#undef SEQ_IOCTL
};

/* The kernel's on-stack argument buffer: every implemented argument type. */
union seqd_ioctl_arg {
	int value;
	struct snd_seq_running_info running_info;
	struct snd_seq_client_info client_info;
	struct snd_seq_port_info port_info;
	struct snd_seq_port_subscribe port_subscribe;
	struct snd_seq_query_subs query_subs;
};

static const struct seq_ioctl *find_ioctl(uint32_t cmd)
{
	for (size_t i = 0; i < sizeof seq_ioctls / sizeof seq_ioctls[0]; i++)
		if (seq_ioctls[i].cmd == cmd)
			return &seq_ioctls[i];
	return NULL;
}

static void fail_outcome(struct seqd_ioctl_outcome *outcome, int error)
{
	outcome->result = -1;
	outcome->error = error;
	outcome->out_len = 0;
}

void seqd_client_ioctl(struct seqd_client *client, uint32_t cmd, bool arg_unreadable,
		       const unsigned char *in, uint32_t in_len, unsigned char *out,
		       struct seqd_ioctl_outcome *outcome)
{
	const struct seq_ioctl *h = find_ioctl(cmd);
	const uint32_t out_len = seqemu_ioctl_out_size(cmd);
	union seqd_ioctl_arg buf;
	int err;

	if (h == NULL) {
		seqd_counters.unknown_ioctls++;
		seqd_log("client %d (%s): ioctl 0x%08x is not a sequencer ioctl; answered ENOTTY as the kernel does (unknown ioctls so far: %llu)",
			 client->number, client->name, cmd, seqd_counters.unknown_ioctls);
		fail_outcome(outcome, ENOTTY);
		return;
	}
	if (h->handler == NULL) {
		seqd_counters.unimplemented_ioctls++;
		seqd_log("client %d (%s): %s (0x%08x) is not implemented by seqd; answered ENOTTY (unimplemented sequencer ioctls so far: %llu)",
			 client->number, client->name, h->name, cmd, seqd_counters.unimplemented_ioctls);
		fail_outcome(outcome, ENOTTY);
		return;
	}
	memset(&buf, 0, sizeof buf);
	if (in_len > 0) {
		memcpy(&buf, in, in_len);
	} else if (arg_unreadable) {
		fail_outcome(outcome, EFAULT); /* copy_from_user() failed */
		return;
	}
	err = h->handler(client, &buf);
	if (err < 0) {
		fail_outcome(outcome, -err);
		return;
	}
	outcome->result = err;
	outcome->error = 0;
	outcome->out_len = out_len;
	if (out_len > 0)
		memcpy(out, &buf, out_len);
}

int seqd_client_write(struct seqd_client *client, uint32_t count)
{
	seqd_counters.refused_writes++;
	seqd_log("client %d (%s): write() of %u bytes refused with ENOSYS: seqd does not accept events from clients (refused writes so far: %llu)",
		 client->number, client->name, count, seqd_counters.refused_writes);
	return ENOSYS;
}

/* ------------------------------------------------------------------ */
/* setup and the Browser MIDI source                                   */

static bool add_port(struct seqd_client *client, int number, const char *name, unsigned int capability,
		     unsigned int type, int midi_channels, int midi_voices)
{
	struct snd_seq_port_info info;
	int err;

	memset(&info, 0, sizeof info);
	info.addr.client = (unsigned char)client->number;
	info.addr.port = (unsigned char)number;
	copy_name(info.name, name);
	info.capability = capability;
	info.type = type;
	info.midi_channels = midi_channels;
	info.midi_voices = midi_voices;
	info.flags = SNDRV_SEQ_PORT_FLG_GIVEN_PORT;
	err = create_port_from_info(client, &info);
	if (err < 0) {
		seqd_log("cannot create port %d:%d (%s): %s", client->number, number, name, strerror(-err));
		return false;
	}
	return true;
}

bool seqd_kernel_init(int browser_midi_client)
{
	/* the handlers write into union seqd_ioctl_arg */
	for (size_t i = 0; i < sizeof seq_ioctls / sizeof seq_ioctls[0]; i++) {
		if (seq_ioctls[i].handler != NULL && _IOC_SIZE(seq_ioctls[i].cmd) > sizeof(union seqd_ioctl_arg)) {
			seqd_log("internal error: %s takes %u bytes, more than seqd's argument buffer",
				 seq_ioctls[i].name, (unsigned int)_IOC_SIZE(seq_ioctls[i].cmd));
			return false;
		}
	}
	if (browser_midi_client < SEQD_DYNAMIC_CLIENTS_BEGIN || browser_midi_client >= SEQD_MAX_CLIENTS) {
		seqd_log("internal error: Browser MIDI client number %d is outside %d..%d", browser_midi_client,
			 SEQD_DYNAMIC_CLIENTS_BEGIN, SEQD_MAX_CLIENTS - 1);
		return false;
	}

	/* snd_seq_system_client_init() (seq_system.c) */
	system_client = client_new(SNDRV_SEQ_CLIENT_SYSTEM, KERNEL_CLIENT, "System", -1, true, true, -1);
	if (system_client == NULL ||
	    !add_port(system_client, SNDRV_SEQ_PORT_SYSTEM_TIMER, "Timer",
		      SNDRV_SEQ_PORT_CAP_WRITE | SNDRV_SEQ_PORT_CAP_READ | SNDRV_SEQ_PORT_CAP_SUBS_READ, 0, 0, 0) ||
	    !add_port(system_client, SNDRV_SEQ_PORT_SYSTEM_ANNOUNCE, "Announce",
		      SNDRV_SEQ_PORT_CAP_READ | SNDRV_SEQ_PORT_CAP_SUBS_READ, 0, 0, 0)) {
		seqd_log("cannot create the System client");
		return false;
	}

	/*
	 * The source MuseScore lists: readable and subscribable, typed
	 * SOFTWARE (MuseScore lists HARDWARE or SOFTWARE ports), with the
	 * channel and voice counts snd_seq_create_simple_port() gives an
	 * application port. It lives inside seqd and takes no input.
	 */
	browser_midi = client_new(browser_midi_client, USER_CLIENT, "Browser MIDI", getpid(), false, true, -1);
	if (browser_midi == NULL ||
	    !add_port(browser_midi, 0, "Browser MIDI", SNDRV_SEQ_PORT_CAP_READ | SNDRV_SEQ_PORT_CAP_SUBS_READ,
		      SNDRV_SEQ_PORT_TYPE_MIDI_GENERIC | SNDRV_SEQ_PORT_TYPE_SOFTWARE | SNDRV_SEQ_PORT_TYPE_PORT,
		      16, 64)) {
		seqd_log("cannot create the Browser MIDI client");
		return false;
	}
	return true;
}

int seqd_browser_midi_client(void)
{
	return browser_midi->number;
}

void seqd_browser_midi_dispatch(struct snd_seq_event *event)
{
	memset(&event->time, 0, sizeof event->time);
	event->source.port = 0;
	event->dest.client = SNDRV_SEQ_ADDRESS_SUBSCRIBERS;
	event->dest.port = 0;
	kernel_dispatch(browser_midi, event);
}
