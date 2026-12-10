/*
 * seqemu-test: drives libseqemu.so and seqd through the real alsa-lib.
 *
 * run-tests.sh runs it with LD_PRELOAD=<build>/libseqemu.so and
 * MSW_SEQEMU_DIR=<seqd's directory>. Each subcommand checks one area and
 * exits 0 only when every check passed; the first failed check prints
 * "seqemu-test <subcommand>: FAIL: ..." and exits 1. Events are compared
 * field by field over all 28 bytes against values written out here, not
 * computed by the code under test.
 */
#define _GNU_SOURCE
/* this file calls open() and the _FORTIFY_SOURCE entry points directly */
#undef _FORTIFY_SOURCE

#include <alsa/asoundlib.h>

#include <errno.h>
#include <fcntl.h>
#include <malloc.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdarg.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#include "seqemu_proto.h"

static_assert(sizeof(snd_seq_event_t) == SEQEMU_EVENT_SIZE, "alsa-lib's snd_seq_event_t is the kernel's 28-byte event");

/* glibc declares these only for _FORTIFY_SOURCE builds; libseqemu.so interposes them. */
int __open_2(const char *path, int flags);
int __open64_2(const char *path, int flags);
int __openat_2(int dirfd, const char *path, int flags);
int __openat64_2(int dirfd, const char *path, int flags);

/*
 * Request numbers and the protocol version from the kernel UAPI
 * (include/uapi/sound/asequencer.h), written out because that header cannot
 * be included next to alsa-lib's, which defines the same structures.
 */
#define RAW_IOCTL_PVERSION _IOR('S', 0x00, int)
#define RAW_IOCTL_CLIENT_ID _IOR('S', 0x01, int)
#define EXPECTED_PROTOCOL_VERSION 0x010002 /* 1.0.2, see seqd.h */

#define BROWSER_MIDI "Browser MIDI"
#define EVENT_TIMEOUT_MS 3000

static const char *subcommand = "";

/* ------------------------------------------------------------------ */
/* failing                                                             */

static void fail(const char *fmt, ...) __attribute__((format(printf, 1, 2), noreturn));
static void fail(const char *fmt, ...)
{
	va_list ap;

	fflush(stdout);
	fprintf(stderr, "seqemu-test %s: FAIL: ", subcommand);
	va_start(ap, fmt);
	vfprintf(stderr, fmt, ap);
	va_end(ap);
	fputc('\n', stderr);
	exit(1);
}

#define CHECK(cond, ...)                \
	do {                            \
		if (!(cond))            \
			fail(__VA_ARGS__); \
	} while (0)

static void check_alsa(int err, const char *what)
{
	if (err < 0)
		fail("%s failed: %s (%d)", what, snd_strerror(err), err);
}

static int parse_int(const char *text, const char *what)
{
	char *end;
	long v;

	errno = 0;
	v = strtol(text, &end, 10);
	CHECK(errno == 0 && end != text && *end == '\0' && v >= 0 && v <= 0x7fffffff,
	      "%s \"%s\" is not a non-negative number", what, text);
	return (int)v;
}

static long long now_ms(void)
{
	struct timespec ts;

	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (long long)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

static void sleep_ms(long ms)
{
	struct timespec ts = { .tv_sec = ms / 1000, .tv_nsec = (ms % 1000) * 1000000L };

	while (nanosleep(&ts, &ts) != 0 && errno == EINTR)
		continue;
}

static void write_file(const char *path, const char *text)
{
	FILE *f = fopen(path, "w");

	CHECK(f != NULL, "cannot create %s: %s", path, strerror(errno));
	CHECK(fputs(text, f) >= 0 && fclose(f) == 0, "cannot write %s", path);
}

/* ------------------------------------------------------------------ */
/* events                                                              */

static void format_event(char *out, size_t size, const snd_seq_event_t *ev)
{
	const unsigned char *b = (const unsigned char *)ev;
	size_t len = 0;

	out[0] = '\0';
	for (size_t i = 0; i < sizeof *ev && len < size; i++) {
		int n = snprintf(out + len, size - len, "%s%02x", i == 0 ? "" : " ", b[i]);

		if (n < 0)
			return;
		len += (size_t)n;
	}
}

/* An event as the sequencer delivers a direct, fixed-length event. */
static void event_header(snd_seq_event_t *ev, int type, int src_client, int src_port, int dst_client, int dst_port)
{
	memset(ev, 0, sizeof *ev);
	ev->type = (snd_seq_event_type_t)type;
	ev->flags = SND_SEQ_EVENT_LENGTH_FIXED | SND_SEQ_TIME_STAMP_TICK | SND_SEQ_TIME_MODE_ABS;
	ev->queue = SND_SEQ_QUEUE_DIRECT;
	ev->source.client = (unsigned char)src_client;
	ev->source.port = (unsigned char)src_port;
	ev->dest.client = (unsigned char)dst_client;
	ev->dest.port = (unsigned char)dst_port;
}

struct reader {
	snd_seq_t *seq;
	int client;
	int port;
	int fd; /* the device descriptor */
};

static int device_fd(snd_seq_t *seq, short events)
{
	struct pollfd p;

	CHECK(snd_seq_poll_descriptors_count(seq, events) == 1, "expected one poll descriptor");
	CHECK(snd_seq_poll_descriptors(seq, &p, 1, events) == 1, "snd_seq_poll_descriptors failed");
	return p.fd;
}

static void wait_readable(struct reader *r, int timeout_ms, const char *what)
{
	struct pollfd p = { .fd = r->fd, .events = POLLIN };
	int n;

	if (snd_seq_event_input_pending(r->seq, 0) > 0)
		return;
	do
		n = poll(&p, 1, timeout_ms);
	while (n < 0 && errno == EINTR);
	CHECK(n >= 0, "%s: poll() failed: %s", what, strerror(errno));
	CHECK(n == 1 && (p.revents & POLLIN) != 0, "%s: no event arrived within %d ms (revents 0x%x)", what,
	      timeout_ms, (unsigned int)p.revents);
}

static snd_seq_event_t *next_event(struct reader *r, int timeout_ms, const char *what)
{
	snd_seq_event_t *ev = NULL;
	int err;

	wait_readable(r, timeout_ms, what);
	err = snd_seq_event_input(r->seq, &ev);
	CHECK(err >= 0, "%s: snd_seq_event_input failed: %s (%d)", what, snd_strerror(err), err);
	CHECK(ev != NULL, "%s: snd_seq_event_input returned no event", what);
	return ev;
}

static void expect_event_within(struct reader *r, const snd_seq_event_t *want, int timeout_ms, const char *what)
{
	const snd_seq_event_t *got = next_event(r, timeout_ms, what);

	if (memcmp(got, want, sizeof *want) != 0) {
		char g[128];
		char w[128];

		format_event(g, sizeof g, got);
		format_event(w, sizeof w, want);
		fail("%s: received the event\n    %s\n  expected\n    %s", what, g, w);
	}
}

static void expect_event(struct reader *r, const snd_seq_event_t *want, const char *what)
{
	expect_event_within(r, want, EVENT_TIMEOUT_MS, what);
}

static void expect_quiet(struct reader *r, int ms, const char *what)
{
	struct pollfd p = { .fd = r->fd, .events = POLLIN };
	int n;

	CHECK(snd_seq_event_input_pending(r->seq, 0) == 0, "%s: an unexpected event is buffered", what);
	do
		n = poll(&p, 1, ms);
	while (n < 0 && errno == EINTR);
	CHECK(n >= 0, "%s: poll() failed: %s", what, strerror(errno));
	if (n > 0) {
		snd_seq_event_t *ev = NULL;
		char g[128] = "(none)";

		if (snd_seq_event_input(r->seq, &ev) >= 0 && ev != NULL)
			format_event(g, sizeof g, ev);
		fail("%s: an unexpected event arrived: %s", what, g);
	}
}

/* Expected events from Browser MIDI port 0 to the reader. */
static void note_event(snd_seq_event_t *ev, int type, int bm, const struct reader *r, int channel, int note,
		       int velocity)
{
	event_header(ev, type, bm, 0, r->client, r->port);
	ev->data.note.channel = (unsigned char)channel;
	ev->data.note.note = (unsigned char)note;
	ev->data.note.velocity = (unsigned char)velocity;
}

static void control_event(snd_seq_event_t *ev, int type, int bm, const struct reader *r, int channel,
			  unsigned int param, int value)
{
	event_header(ev, type, bm, 0, r->client, r->port);
	ev->data.control.channel = (unsigned char)channel;
	ev->data.control.param = param;
	ev->data.control.value = value;
}

/* ------------------------------------------------------------------ */
/* MuseScore 4.7.8, src/framework/midi/internal/platform/lin/          */

struct device {
	char name[64];
	int client;
	int port;
};

/* AlsaMidiInPort::availableDevices() and AlsaMidiOutPort::availableDevices() */
static int musescore_devices(int streams, unsigned int cap, struct device *out, int max)
{
	const unsigned int type_hw = SND_SEQ_PORT_TYPE_HARDWARE;
	const unsigned int type_sw = SND_SEQ_PORT_TYPE_SOFTWARE;
	snd_seq_client_info_t *cinfo;
	snd_seq_port_info_t *pinfo;
	snd_seq_t *handle;
	int count = 0;

	check_alsa(snd_seq_open(&handle, "hw", streams, 0), "snd_seq_open(\"hw\") for the device list");
	snd_seq_client_info_alloca(&cinfo);
	snd_seq_client_info_set_client(cinfo, -1);
	while (snd_seq_query_next_client(handle, cinfo) >= 0) {
		int client = snd_seq_client_info_get_client(cinfo);

		if (client == SND_SEQ_CLIENT_SYSTEM)
			continue;
		snd_seq_port_info_alloca(&pinfo);
		snd_seq_port_info_set_client(pinfo, client);
		snd_seq_port_info_set_port(pinfo, -1);
		while (snd_seq_query_next_port(handle, pinfo) >= 0) {
			unsigned int types = snd_seq_port_info_get_type(pinfo);
			unsigned int caps = snd_seq_port_info_get_capability(pinfo);
			bool can_connect = ((caps & cap) == cap) &&
					   (((types & type_hw) == type_hw) || ((types & type_sw) == type_sw));

			if (can_connect) {
				CHECK(count < max, "more than %d devices listed", max);
				CHECK(snprintf(out[count].name, sizeof out[count].name, "%s",
					       snd_seq_client_info_get_name(cinfo)) >= 0, "snprintf failed");
				out[count].client = snd_seq_port_info_get_client(pinfo);
				out[count].port = snd_seq_port_info_get_port(pinfo);
				count++;
			}
		}
	}
	check_alsa(snd_seq_close(handle), "snd_seq_close after the device list");
	return count;
}

/* AlsaMidiInPort::connect(), with the client name made a parameter. */
static void musescore_connect(struct reader *r, const char *client_name, int bm)
{
	check_alsa(snd_seq_open(&r->seq, "default", SND_SEQ_OPEN_INPUT, SND_SEQ_NONBLOCK),
		   "snd_seq_open(\"default\", INPUT, NONBLOCK)");
	check_alsa(snd_seq_set_client_name(r->seq, client_name), "snd_seq_set_client_name");
	r->port = snd_seq_create_simple_port(r->seq, "MuseScore Input Port", SND_SEQ_PORT_CAP_WRITE,
					     SND_SEQ_PORT_TYPE_MIDI_GENERIC);
	check_alsa(r->port, "snd_seq_create_simple_port");
	CHECK(r->port == 0, "the first port is %d, not 0", r->port);
	check_alsa(snd_seq_connect_from(r->seq, 0, bm, 0), "snd_seq_connect_from(Browser MIDI)");
	r->client = snd_seq_client_id(r->seq);
	check_alsa(r->client, "snd_seq_client_id");
	r->fd = device_fd(r->seq, POLLIN);
}

/* AlsaMidiInPort::disconnect(): the port cannot be written, so the kernel answers EPERM. */
static void musescore_disconnect(struct reader *r, int bm)
{
	int err = snd_seq_disconnect_to(r->seq, 0, bm, 0);

	CHECK(err == -EPERM, "snd_seq_disconnect_to returned %d (%s); the kernel answers -EPERM", err,
	      snd_strerror(err));
	check_alsa(snd_seq_close(r->seq), "snd_seq_close");
	r->seq = NULL;
}

/* AlsaMidiInPort::doProcess(): the MIDI 1.0 message MuseScore rebuilds from an event. */
static uint32_t musescore_decode(const snd_seq_event_t *ev)
{
	uint32_t value;

	switch (ev->type) {
	case SND_SEQ_EVENT_NOTEOFF:
		return 0x80 | (ev->data.note.channel & 0x0F) | ((ev->data.note.note & 0x7F) << 8) |
		       ((uint32_t)(ev->data.note.velocity & 0x7F) << 16);
	case SND_SEQ_EVENT_NOTEON:
		return 0x90 | (ev->data.note.channel & 0x0F) | ((ev->data.note.note & 0x7F) << 8) |
		       ((uint32_t)(ev->data.note.velocity & 0x7F) << 16);
	case SND_SEQ_EVENT_KEYPRESS:
		return 0xA0 | (ev->data.note.channel & 0x0F) | ((ev->data.note.note & 0x7F) << 8) |
		       ((uint32_t)(ev->data.note.velocity & 0x7F) << 16);
	case SND_SEQ_EVENT_CONTROLLER:
		return 0xB0 | (ev->data.control.channel & 0x0F) | ((ev->data.control.param & 0x7F) << 8) |
		       ((uint32_t)(ev->data.control.value & 0x7F) << 16);
	case SND_SEQ_EVENT_PGMCHANGE:
		return 0xC0 | (ev->data.control.channel & 0x0F) | ((ev->data.control.value & 0x7F) << 8);
	case SND_SEQ_EVENT_CHANPRESS:
		return 0xD0 | (ev->data.control.channel & 0x0F) | ((ev->data.control.value & 0x7F) << 8);
	case SND_SEQ_EVENT_PITCHBEND:
		value = (uint32_t)(ev->data.control.value + 8192);
		return 0xE0 | (ev->data.note.channel & 0x0F) | ((value & 0x7F) << 8) | (((value >> 7) & 0x7F) << 16);
	default:
		fail("MuseScore does not handle event type %d", ev->type);
	}
}

/* ------------------------------------------------------------------ */
/* inspection through a second client                                  */

static snd_seq_t *open_inspector(void)
{
	snd_seq_t *h;

	check_alsa(snd_seq_open(&h, "hw", SND_SEQ_OPEN_DUPLEX, 0), "snd_seq_open(\"hw\", DUPLEX) for inspection");
	return h;
}

static void check_client(snd_seq_t *h, int client, const char *name, snd_seq_client_type_t type, int pid,
			 int num_ports)
{
	snd_seq_client_info_t *info;

	snd_seq_client_info_alloca(&info);
	check_alsa(snd_seq_get_any_client_info(h, client, info), "snd_seq_get_any_client_info");
	CHECK(snd_seq_client_info_get_client(info) == client, "client %d: number %d", client,
	      snd_seq_client_info_get_client(info));
	CHECK(strcmp(snd_seq_client_info_get_name(info), name) == 0, "client %d is named \"%s\", not \"%s\"",
	      client, snd_seq_client_info_get_name(info), name);
	CHECK(snd_seq_client_info_get_type(info) == type, "client %d has type %d, not %d", client,
	      (int)snd_seq_client_info_get_type(info), (int)type);
	CHECK(snd_seq_client_info_get_pid(info) == pid, "client %d has pid %d, not %d", client,
	      snd_seq_client_info_get_pid(info), pid);
	CHECK(snd_seq_client_info_get_card(info) == -1, "client %d has card %d, not -1", client,
	      snd_seq_client_info_get_card(info));
	CHECK(snd_seq_client_info_get_num_ports(info) == num_ports, "client %d has %d ports, not %d", client,
	      snd_seq_client_info_get_num_ports(info), num_ports);
	CHECK(snd_seq_client_info_get_event_lost(info) == 0, "client %d reports lost events", client);
	CHECK(snd_seq_client_info_get_midi_version(info) == SND_SEQ_CLIENT_LEGACY_MIDI,
	      "client %d is not a legacy MIDI client", client);
}

struct port_expect {
	const char *name;
	unsigned int capability;
	unsigned int type;
	int midi_channels;
	int midi_voices;
	int read_use;
	int write_use;
	int direction;
};

/*
 * A port's info through QUERY_NEXT_PORT from the port before it: the request
 * MuseScore and aconnect enumerate with (seqd does not implement
 * GET_PORT_INFO, which none of them issues).
 */
static void get_port(snd_seq_t *h, int client, int port, snd_seq_port_info_t *info)
{
	snd_seq_port_info_set_client(info, client);
	snd_seq_port_info_set_port(info, port - 1);
	check_alsa(snd_seq_query_next_port(h, info), "snd_seq_query_next_port");
	CHECK(snd_seq_port_info_get_client(info) == client && snd_seq_port_info_get_port(info) == port,
	      "port %d:%d does not exist: the next port is %d:%d", client, port, snd_seq_port_info_get_client(info),
	      snd_seq_port_info_get_port(info));
}

static void check_port(snd_seq_t *h, int client, int port, const struct port_expect *e)
{
	snd_seq_port_info_t *info;

	snd_seq_port_info_alloca(&info);
	get_port(h, client, port, info);
	CHECK(strcmp(snd_seq_port_info_get_name(info), e->name) == 0, "port %d:%d is named \"%s\", not \"%s\"",
	      client, port, snd_seq_port_info_get_name(info), e->name);
	CHECK(snd_seq_port_info_get_capability(info) == e->capability, "port %d:%d has capabilities 0x%x, not 0x%x",
	      client, port, snd_seq_port_info_get_capability(info), e->capability);
	CHECK(snd_seq_port_info_get_type(info) == e->type, "port %d:%d has type 0x%x, not 0x%x", client, port,
	      snd_seq_port_info_get_type(info), e->type);
	CHECK(snd_seq_port_info_get_midi_channels(info) == e->midi_channels &&
	      snd_seq_port_info_get_midi_voices(info) == e->midi_voices &&
	      snd_seq_port_info_get_synth_voices(info) == 0,
	      "port %d:%d has %d channels, %d voices, %d synth voices", client, port,
	      snd_seq_port_info_get_midi_channels(info), snd_seq_port_info_get_midi_voices(info),
	      snd_seq_port_info_get_synth_voices(info));
	CHECK(snd_seq_port_info_get_read_use(info) == e->read_use && snd_seq_port_info_get_write_use(info) == e->write_use,
	      "port %d:%d has read_use %d and write_use %d, not %d and %d", client, port,
	      snd_seq_port_info_get_read_use(info), snd_seq_port_info_get_write_use(info), e->read_use, e->write_use);
	CHECK(snd_seq_port_info_get_direction(info) == e->direction, "port %d:%d has direction %d, not %d", client,
	      port, snd_seq_port_info_get_direction(info), e->direction);
	CHECK(snd_seq_port_info_get_timestamping(info) == 0 && snd_seq_port_info_get_ump_group(info) == 0,
	      "port %d:%d has timestamping or a UMP group", client, port);
}

static void check_subscribers(snd_seq_t *h, int client, int port, snd_seq_query_subs_type_t type,
			      const snd_seq_addr_t *want, int count)
{
	snd_seq_query_subscribe_t *q;
	snd_seq_addr_t root = { .client = (unsigned char)client, .port = (unsigned char)port };

	snd_seq_query_subscribe_alloca(&q);
	snd_seq_query_subscribe_set_root(q, &root);
	snd_seq_query_subscribe_set_type(q, type);
	for (int i = 0; i <= count; i++) {
		const snd_seq_addr_t *a;
		int err;

		snd_seq_query_subscribe_set_index(q, i);
		err = snd_seq_query_port_subscribers(h, q);
		if (i == count) {
			CHECK(err == -ENOENT, "port %d:%d: subscriber query %d of type %d returned %d, not -ENOENT", client,
			      port, i, (int)type, err);
			break;
		}
		check_alsa(err, "snd_seq_query_port_subscribers");
		a = snd_seq_query_subscribe_get_addr(q);
		CHECK(a->client == want[i].client && a->port == want[i].port,
		      "port %d:%d: subscriber %d of type %d is %d:%d, not %d:%d", client, port, i, (int)type, a->client,
		      a->port, want[i].client, want[i].port);
		CHECK(snd_seq_query_subscribe_get_num_subs(q) == count, "port %d:%d: %d subscribers of type %d, not %d",
		      client, port, snd_seq_query_subscribe_get_num_subs(q), (int)type, count);
		CHECK(!snd_seq_query_subscribe_get_exclusive(q) && !snd_seq_query_subscribe_get_time_update(q),
		      "port %d:%d: subscription %d has flags", client, port, i);
	}
}

static int read_use(snd_seq_t *h, int client, int port)
{
	snd_seq_port_info_t *info;

	snd_seq_port_info_alloca(&info);
	get_port(h, client, port, info);
	return snd_seq_port_info_get_read_use(info);
}

/* ------------------------------------------------------------------ */
/* feeder                                                              */

static int feeder_connect(void)
{
	const char *dir = getenv(SEQEMU_DIR_ENV);
	struct sockaddr_un addr;
	int fd;
	int n;

	CHECK(dir != NULL, "%s is not set", SEQEMU_DIR_ENV);
	memset(&addr, 0, sizeof addr);
	addr.sun_family = AF_UNIX;
	n = snprintf(addr.sun_path, sizeof addr.sun_path, "%s/%s", dir, SEQEMU_FEEDER_SOCKET_NAME);
	CHECK(n > 0 && (size_t)n < sizeof addr.sun_path, "feeder socket path too long");
	fd = socket(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0);
	CHECK(fd >= 0, "socket() failed: %s", strerror(errno));
	CHECK(connect(fd, (const struct sockaddr *)&addr, sizeof addr) == 0, "cannot connect to %s: %s",
	      addr.sun_path, strerror(errno));
	return fd;
}

static void feeder_send(int fd, const unsigned char *bytes, size_t len, const char *what)
{
	ssize_t n = send(fd, bytes, len, MSG_NOSIGNAL);

	CHECK(n == (ssize_t)len, "%s: sending %zu bytes to the feeder socket returned %zd (%s)", what, len, n,
	      n < 0 ? strerror(errno) : "short");
}

/* seqd must close the connection: end of stream, or a reset when packets were left unread. */
static void feeder_expect_closed(int fd, const char *what)
{
	struct pollfd p = { .fd = fd, .events = POLLIN };
	unsigned char b[4];
	ssize_t n;
	int r;

	do
		r = poll(&p, 1, EVENT_TIMEOUT_MS);
	while (r < 0 && errno == EINTR);
	CHECK(r == 1, "%s: seqd did not close the feeder connection within %d ms", what, EVENT_TIMEOUT_MS);
	n = recv(fd, b, sizeof b, MSG_DONTWAIT);
	CHECK(n == 0 || (n < 0 && errno == ECONNRESET), "%s: the feeder connection is still open (recv returned %zd)",
	      what, n);
	close(fd);
}

/* ------------------------------------------------------------------ */
/* musescore: MuseScore's exact calls, every field of every event      */

struct fed {
	unsigned char m[3];
	size_t len;
	int type;
	int channel;
	int a; /* note number or controller */
	int b; /* velocity or value */
};

static const struct fed musescore_messages[] = {
	{ { 0x90, 0x3c, 0x64 }, 3, SND_SEQ_EVENT_NOTEON, 0, 60, 100 },
	{ { 0x80, 0x3c, 0x40 }, 3, SND_SEQ_EVENT_NOTEOFF, 0, 60, 64 },
	{ { 0x9f, 0x7f, 0x01 }, 3, SND_SEQ_EVENT_NOTEON, 15, 127, 1 },
	{ { 0x99, 0x24, 0x00 }, 3, SND_SEQ_EVENT_NOTEON, 9, 36, 0 }, /* stays a note on, velocity 0 */
	{ { 0xa3, 0x40, 0x7f }, 3, SND_SEQ_EVENT_KEYPRESS, 3, 64, 127 },
	{ { 0xb5, 0x07, 0x64 }, 3, SND_SEQ_EVENT_CONTROLLER, 5, 7, 100 },
	{ { 0xc0, 0x05 }, 2, SND_SEQ_EVENT_PGMCHANGE, 0, 0, 5 },
	{ { 0xd1, 0x30 }, 2, SND_SEQ_EVENT_CHANPRESS, 1, 0, 48 },
	{ { 0xe0, 0x00, 0x00 }, 3, SND_SEQ_EVENT_PITCHBEND, 0, 0, -8192 },
	{ { 0xe0, 0x00, 0x40 }, 3, SND_SEQ_EVENT_PITCHBEND, 0, 0, 0 },
	{ { 0xe2, 0x7f, 0x7f }, 3, SND_SEQ_EVENT_PITCHBEND, 2, 0, 8191 },
	{ { 0xe0, 0x01, 0x00 }, 3, SND_SEQ_EVENT_PITCHBEND, 0, 0, -8191 },
	{ { 0x8f, 0x7f, 0x00 }, 3, SND_SEQ_EVENT_NOTEOFF, 15, 127, 0 },
};

static void expected_for(snd_seq_event_t *ev, const struct fed *f, int bm, const struct reader *r)
{
	switch (f->type) {
	case SND_SEQ_EVENT_NOTEON:
	case SND_SEQ_EVENT_NOTEOFF:
	case SND_SEQ_EVENT_KEYPRESS:
		note_event(ev, f->type, bm, r, f->channel, f->a, f->b);
		break;
	default:
		control_event(ev, f->type, bm, r, f->channel, (unsigned int)f->a, f->b);
		break;
	}
}

static int cmd_musescore(int bm, int seqd_pid)
{
	const snd_seq_addr_t none[1] = { { .client = 0, .port = 0 } };
	struct device devices[8];
	snd_seq_event_t sentinel;
	snd_seq_event_t *ev = &sentinel;
	snd_seq_event_t want;
	struct reader ms;
	snd_seq_t *insp;
	unsigned char buf[64];
	int count;
	int fd;
	int err;
	int fl;

	/* the device lists MuseScore shows */
	count = musescore_devices(SND_SEQ_OPEN_INPUT, SND_SEQ_PORT_CAP_SUBS_READ | SND_SEQ_PORT_CAP_READ, devices, 8);
	CHECK(count == 1, "MuseScore lists %d MIDI input devices; expected Browser MIDI only", count);
	CHECK(strcmp(devices[0].name, BROWSER_MIDI) == 0 && devices[0].client == bm && devices[0].port == 0,
	      "MuseScore lists \"%s\" at %d:%d; expected \"%s\" at %d:0", devices[0].name, devices[0].client,
	      devices[0].port, BROWSER_MIDI, bm);
	count = musescore_devices(SND_SEQ_OPEN_OUTPUT, SND_SEQ_PORT_CAP_SUBS_WRITE | SND_SEQ_PORT_CAP_WRITE, devices, 8);
	CHECK(count == 0, "MuseScore lists %d MIDI output devices; expected none", count);

	musescore_connect(&ms, "MuseScore", bm);

	/* what the sequencer reports about the connection */
	insp = open_inspector();
	check_client(insp, ms.client, "MuseScore", SND_SEQ_USER_CLIENT, (int)getpid(), 1);
	check_client(insp, bm, BROWSER_MIDI, SND_SEQ_USER_CLIENT, seqd_pid, 1);
	check_client(insp, SND_SEQ_CLIENT_SYSTEM, "System", SND_SEQ_KERNEL_CLIENT, -1, 2);
	check_port(insp, bm, 0,
		   &(struct port_expect){ BROWSER_MIDI, SND_SEQ_PORT_CAP_READ | SND_SEQ_PORT_CAP_SUBS_READ,
					   SND_SEQ_PORT_TYPE_MIDI_GENERIC | SND_SEQ_PORT_TYPE_SOFTWARE |
						   SND_SEQ_PORT_TYPE_PORT,
					   16, 64, 1, 0, SND_SEQ_PORT_DIR_INPUT });
	check_port(insp, ms.client, 0,
		   &(struct port_expect){ "MuseScore Input Port", SND_SEQ_PORT_CAP_WRITE, SND_SEQ_PORT_TYPE_MIDI_GENERIC,
					   16, 64, 0, 1, SND_SEQ_PORT_DIR_OUTPUT });
	check_port(insp, SND_SEQ_CLIENT_SYSTEM, SND_SEQ_PORT_SYSTEM_TIMER,
		   &(struct port_expect){ "Timer",
					   SND_SEQ_PORT_CAP_WRITE | SND_SEQ_PORT_CAP_READ | SND_SEQ_PORT_CAP_SUBS_READ,
					   0, 0, 0, 0, 0, SND_SEQ_PORT_DIR_BIDIRECTION });
	check_port(insp, SND_SEQ_CLIENT_SYSTEM, SND_SEQ_PORT_SYSTEM_ANNOUNCE,
		   &(struct port_expect){ "Announce", SND_SEQ_PORT_CAP_READ | SND_SEQ_PORT_CAP_SUBS_READ, 0, 0, 0, 0,
					   0, SND_SEQ_PORT_DIR_INPUT });
	{
		snd_seq_addr_t to_reader[1] = { { .client = (unsigned char)ms.client, .port = 0 } };
		snd_seq_addr_t from_bm[1] = { { .client = (unsigned char)bm, .port = 0 } };

		check_subscribers(insp, bm, 0, SND_SEQ_QUERY_SUBS_READ, to_reader, 1);
		check_subscribers(insp, bm, 0, SND_SEQ_QUERY_SUBS_WRITE, none, 0);
		check_subscribers(insp, ms.client, 0, SND_SEQ_QUERY_SUBS_WRITE, from_bm, 1);
	}
	{
		snd_seq_client_info_t *ci;
		snd_seq_port_info_t *pi;

		snd_seq_client_info_alloca(&ci);
		snd_seq_port_info_alloca(&pi);
		err = snd_seq_get_any_client_info(insp, 127, ci);
		CHECK(err == -ENOENT, "client info of a missing client returned %d, not -ENOENT", err);
		snd_seq_port_info_set_client(pi, bm);
		snd_seq_port_info_set_port(pi, 0);
		err = snd_seq_query_next_port(insp, pi);
		CHECK(err == -ENOENT, "the port after Browser MIDI's only port returned %d, not -ENOENT", err);
		snd_seq_port_info_set_client(pi, 127);
		snd_seq_port_info_set_port(pi, -1);
		err = snd_seq_query_next_port(insp, pi);
		CHECK(err == -ENXIO, "the ports of a missing client returned %d, not -ENXIO", err);
	}

	/* nothing queued: the non-blocking reader gets EAGAIN, never end of file */
	err = snd_seq_event_input(ms.seq, &ev);
	CHECK(err == -EAGAIN && ev == NULL, "snd_seq_event_input with no event returned %d and %s; expected -EAGAIN and NULL",
	      err, ev == NULL ? "NULL" : "an event");
	fd = ms.fd;
	errno = 0;
	CHECK(read(fd, buf, SEQEMU_EVENT_SIZE) == -1 && errno == EAGAIN, "read() with no event did not fail with EAGAIN (%s)",
	      strerror(errno));
	CHECK(read(fd, buf, SEQEMU_EVENT_SIZE - 1) == 0, "read() of less than one event did not return 0");
	fl = fcntl(fd, F_GETFL);
	CHECK(fl >= 0 && (fl & O_ACCMODE) == O_RDONLY && (fl & O_NONBLOCK) != 0,
	      "F_GETFL is 0%o; expected O_RDONLY with O_NONBLOCK", (unsigned int)fl);
	CHECK((fcntl(fd, F_GETFD) & FD_CLOEXEC) != 0, "the device descriptor is not close-on-exec");

	/* every message MuseScore handles, through a poll() wake-up each */
	{
		int f = feeder_connect();

		for (size_t i = 0; i < sizeof musescore_messages / sizeof musescore_messages[0]; i++) {
			const struct fed *m = &musescore_messages[i];
			const uint32_t packed = m->m[0] | ((uint32_t)m->m[1] << 8) | (m->len == 3 ? (uint32_t)m->m[2] << 16 : 0);
			char what[64];
			uint32_t decoded;

			snprintf(what, sizeof what, "message %zu (%02x %02x %02x)", i, m->m[0], m->m[1], m->len == 3 ? m->m[2] : 0);
			feeder_send(f, m->m, m->len, what);
			expected_for(&want, m, bm, &ms);
			ev = next_event(&ms, EVENT_TIMEOUT_MS, what);
			if (memcmp(ev, &want, sizeof want) != 0) {
				char g[128];
				char w[128];

				format_event(g, sizeof g, ev);
				format_event(w, sizeof w, &want);
				fail("%s: received the event\n    %s\n  expected\n    %s", what, g, w);
			}
			decoded = musescore_decode(ev);
			CHECK(decoded == packed, "%s: MuseScore would rebuild 0x%06x, not 0x%06x", what, decoded, packed);
		}

		/* notes and pedals left down are released when the feeder goes away */
		feeder_send(f, (const unsigned char[]){ 0x91, 0x40, 0x50 }, 3, "held note");
		note_event(&want, SND_SEQ_EVENT_NOTEON, bm, &ms, 1, 64, 80);
		expect_event(&ms, &want, "held note");
		feeder_send(f, (const unsigned char[]){ 0xb0, 0x40, 0x7f }, 3, "sustain pedal");
		control_event(&want, SND_SEQ_EVENT_CONTROLLER, bm, &ms, 0, 64, 127);
		expect_event(&ms, &want, "sustain pedal");
		close(f);
		note_event(&want, SND_SEQ_EVENT_NOTEOFF, bm, &ms, 1, 64, 64);
		expect_event(&ms, &want, "release of the held note");
		control_event(&want, SND_SEQ_EVENT_CONTROLLER, bm, &ms, 0, 64, 0);
		expect_event(&ms, &want, "release of the sustain pedal");
		expect_quiet(&ms, 200, "after the release");
	}

	musescore_disconnect(&ms, bm);
	{
		snd_seq_client_info_t *ci;

		snd_seq_client_info_alloca(&ci);
		err = snd_seq_get_any_client_info(insp, ms.client, ci);
		CHECK(err == -ENOENT, "client %d still exists after snd_seq_close (%d)", ms.client, err);
	}
	CHECK(read_use(insp, bm, 0) == 0, "Browser MIDI still has subscribers after MuseScore closed");
	check_subscribers(insp, bm, 0, SND_SEQ_QUERY_SUBS_READ, none, 0);
	check_alsa(snd_seq_close(insp), "snd_seq_close(inspector)");
	printf("musescore: ok\n");
	return 0;
}

/* ------------------------------------------------------------------ */
/* ioctls: the file layer and unknown requests                         */

static void check_open_variant(snd_seq_t *insp, const char *name, int fd)
{
	snd_seq_client_info_t *ci;
	int v = 0;
	int err;

	CHECK(fd >= 0, "%s(\"%s\") failed: %s", name, SEQEMU_DEVICE_PATH, strerror(errno));
	CHECK(ioctl(fd, RAW_IOCTL_PVERSION, &v) == 0 && v == EXPECTED_PROTOCOL_VERSION,
	      "%s: SNDRV_SEQ_IOCTL_PVERSION gave 0x%x (%s)", name, (unsigned int)v, strerror(errno));
	CHECK(ioctl(fd, RAW_IOCTL_CLIENT_ID, &v) == 0 && v >= 128, "%s: SNDRV_SEQ_IOCTL_CLIENT_ID gave %d", name, v);
	CHECK((fcntl(fd, F_GETFD) & FD_CLOEXEC) != 0, "%s: O_CLOEXEC was not applied", name);
	CHECK(close(fd) == 0, "%s: close() failed: %s", name, strerror(errno));
	snd_seq_client_info_alloca(&ci);
	err = snd_seq_get_any_client_info(insp, v, ci);
	CHECK(err == -ENOENT, "%s: client %d still exists after close() (%d)", name, v, err);
}

static int cmd_ioctls(void)
{
	const int flags = O_RDWR | O_CLOEXEC;
	unsigned char zero[SEQEMU_EVENT_SIZE] = { 0 };
	unsigned char buf[SEQEMU_EVENT_SIZE];
	snd_seq_system_info_t *si;
	snd_seq_t *h;
	snd_seq_t *insp;
	int one = 1;
	int off = 0;
	int other;
	int fd;
	int fl;
	int v = 0;
	int err;

	check_alsa(snd_seq_open(&h, "hw", SND_SEQ_OPEN_DUPLEX, 0), "snd_seq_open(\"hw\", DUPLEX)");
	fd = device_fd(h, POLLIN);

	/* in the kernel's table but not implemented: counted as unimplemented */
	snd_seq_system_info_alloca(&si);
	err = snd_seq_system_info(h, si);
	CHECK(err == -ENOTTY, "SNDRV_SEQ_IOCTL_SYSTEM_INFO returned %d, not -ENOTTY", err);

	/* not sequencer requests: ENOTTY as from the kernel, counted as unknown (3) */
	errno = 0;
	CHECK(ioctl(fd, FIONREAD, &v) == -1 && errno == ENOTTY, "FIONREAD did not fail with ENOTTY (%s)", strerror(errno));
	errno = 0;
	CHECK(ioctl(fd, _IO('S', 0x7f)) == -1 && errno == ENOTTY, "_IO('S', 0x7f) did not fail with ENOTTY (%s)",
	      strerror(errno));
	errno = 0;
	CHECK(ioctl(fd, _IOW('S', 0x7e, int), NULL) == -1 && errno == ENOTTY,
	      "_IOW('S', 0x7e, int) with NULL did not fail with ENOTTY (%s)", strerror(errno));

	/* argument copying as in the kernel */
	CHECK(ioctl(fd, RAW_IOCTL_PVERSION, &v) == 0 && v == EXPECTED_PROTOCOL_VERSION,
	      "SNDRV_SEQ_IOCTL_PVERSION gave 0x%x", (unsigned int)v);
	errno = 0;
	CHECK(ioctl(fd, RAW_IOCTL_PVERSION, NULL) == -1 && errno == EFAULT,
	      "SNDRV_SEQ_IOCTL_PVERSION with NULL did not fail with EFAULT (%s)", strerror(errno));
	CHECK(ioctl(fd, RAW_IOCTL_CLIENT_ID, &v) == 0 && v == snd_seq_client_id(h), "SNDRV_SEQ_IOCTL_CLIENT_ID gave %d", v);

	/* events from clients are refused (counted) */
	errno = 0;
	CHECK(write(fd, zero, sizeof zero) == -1 && errno == ENOSYS, "write() did not fail with ENOSYS (%s)",
	      strerror(errno));

	/* duplicating the descriptor is refused */
	other = open("/dev/null", O_RDONLY | O_CLOEXEC);
	CHECK(other >= 0, "cannot open /dev/null: %s", strerror(errno));
	errno = 0;
	CHECK(dup(fd) == -1 && errno == ENOTSUP, "dup() was not refused with ENOTSUP");
	errno = 0;
	CHECK(dup2(fd, other) == -1 && errno == ENOTSUP, "dup2() from the device was not refused with ENOTSUP");
	errno = 0;
	CHECK(dup2(other, fd) == -1 && errno == ENOTSUP, "dup2() onto the device was not refused with ENOTSUP");
	errno = 0;
	CHECK(dup3(fd, other, O_CLOEXEC) == -1 && errno == ENOTSUP, "dup3() was not refused with ENOTSUP");
	errno = 0;
	CHECK(fcntl(fd, F_DUPFD, 0) == -1 && errno == ENOTSUP, "F_DUPFD was not refused with ENOTSUP");
	errno = 0;
	CHECK(fcntl(fd, F_DUPFD_CLOEXEC, 0) == -1 && errno == ENOTSUP, "F_DUPFD_CLOEXEC was not refused with ENOTSUP");
	CHECK(dup2(fd, fd) == fd, "dup2() of the device onto itself did not return it");
	CHECK(close(other) == 0, "close(/dev/null) failed");

	/* status and descriptor flags */
	fl = fcntl(fd, F_GETFL);
	CHECK(fl >= 0 && (fl & O_ACCMODE) == O_RDWR && (fl & O_NONBLOCK) == 0, "F_GETFL is 0%o; expected O_RDWR",
	      (unsigned int)fl);
	check_alsa(snd_seq_nonblock(h, 1), "snd_seq_nonblock(1)");
	fl = fcntl(fd, F_GETFL);
	CHECK((fl & O_NONBLOCK) != 0 && (fl & O_ACCMODE) == O_RDWR, "snd_seq_nonblock(1) left F_GETFL 0%o", (unsigned int)fl);
	check_alsa(snd_seq_nonblock(h, 0), "snd_seq_nonblock(0)");
	CHECK((fcntl(fd, F_GETFL) & O_NONBLOCK) == 0, "snd_seq_nonblock(0) did not clear O_NONBLOCK");
	CHECK(ioctl(fd, FIONBIO, &one) == 0 && (fcntl(fd, F_GETFL) & O_NONBLOCK) != 0, "FIONBIO 1 did not set O_NONBLOCK");
	CHECK(ioctl(fd, FIONBIO, &off) == 0 && (fcntl(fd, F_GETFL) & O_NONBLOCK) == 0, "FIONBIO 0 did not clear O_NONBLOCK");
	CHECK((fcntl(fd, F_GETFD) & FD_CLOEXEC) != 0, "alsa-lib's O_CLOEXEC was not applied");
	CHECK(ioctl(fd, FIONCLEX) == 0 && (fcntl(fd, F_GETFD) & FD_CLOEXEC) == 0, "FIONCLEX did not clear FD_CLOEXEC");
	CHECK(ioctl(fd, FIOCLEX) == 0 && (fcntl(fd, F_GETFD) & FD_CLOEXEC) != 0, "FIOCLEX did not set FD_CLOEXEC");
	check_alsa(snd_seq_close(h), "snd_seq_close");

	/* access modes */
	check_alsa(snd_seq_open(&h, "hw", SND_SEQ_OPEN_INPUT, 0), "snd_seq_open(\"hw\", INPUT)");
	fd = device_fd(h, POLLIN);
	CHECK((fcntl(fd, F_GETFL) & O_ACCMODE) == O_RDONLY, "an input handle is not O_RDONLY");
	errno = 0;
	CHECK(write(fd, zero, sizeof zero) == -1 && errno == EBADF, "write() on an input-only handle did not fail with EBADF");
	check_alsa(snd_seq_close(h), "snd_seq_close");
	check_alsa(snd_seq_open(&h, "hw", SND_SEQ_OPEN_OUTPUT, 0), "snd_seq_open(\"hw\", OUTPUT)");
	fd = device_fd(h, POLLOUT);
	CHECK((fcntl(fd, F_GETFL) & O_ACCMODE) == O_WRONLY, "an output handle is not O_WRONLY");
	errno = 0;
	CHECK(read(fd, buf, sizeof buf) == -1 && errno == EBADF, "read() on an output-only handle did not fail with EBADF");
	check_alsa(snd_seq_close(h), "snd_seq_close");

	/* every open entry point; the client is gone when close() returns */
	insp = open_inspector();
	check_open_variant(insp, "open", open(SEQEMU_DEVICE_PATH, flags));
	check_open_variant(insp, "open64", open64(SEQEMU_DEVICE_PATH, flags));
	check_open_variant(insp, "openat", openat(AT_FDCWD, SEQEMU_DEVICE_PATH, flags));
	check_open_variant(insp, "openat64", openat64(AT_FDCWD, SEQEMU_DEVICE_PATH, flags));
	{
		int root = open("/", O_RDONLY | O_DIRECTORY | O_CLOEXEC);

		CHECK(root >= 0, "cannot open /: %s", strerror(errno));
		check_open_variant(insp, "openat(dirfd)", openat(root, SEQEMU_DEVICE_PATH, flags));
		CHECK(close(root) == 0, "close(/) failed");
	}
	check_open_variant(insp, "__open_2", __open_2(SEQEMU_DEVICE_PATH, flags));
	check_open_variant(insp, "__open64_2", __open64_2(SEQEMU_DEVICE_PATH, flags));
	check_open_variant(insp, "__openat_2", __openat_2(AT_FDCWD, SEQEMU_DEVICE_PATH, flags));
	check_open_variant(insp, "__openat64_2", __openat64_2(AT_FDCWD, SEQEMU_DEVICE_PATH, flags));

	/* O_NONBLOCK without O_CLOEXEC */
	fd = open(SEQEMU_DEVICE_PATH, O_RDONLY | O_NONBLOCK);
	CHECK(fd >= 0, "open(O_RDONLY | O_NONBLOCK) failed: %s", strerror(errno));
	fl = fcntl(fd, F_GETFL);
	CHECK((fl & O_ACCMODE) == O_RDONLY && (fl & O_NONBLOCK) != 0, "F_GETFL is 0%o after O_RDONLY | O_NONBLOCK",
	      (unsigned int)fl);
	CHECK((fcntl(fd, F_GETFD) & FD_CLOEXEC) == 0, "FD_CLOEXEC is set without O_CLOEXEC");
	errno = 0;
	CHECK(read(fd, buf, sizeof buf) == -1 && errno == EAGAIN, "read() did not fail with EAGAIN");
	CHECK(close(fd) == 0, "close() failed");

	/* flags the device does not support */
	errno = 0;
	CHECK(open(SEQEMU_DEVICE_PATH, O_RDWR | O_APPEND) == -1 && errno == EINVAL, "O_APPEND was not refused with EINVAL");
	errno = 0;
	CHECK(open(SEQEMU_DEVICE_PATH, O_ACCMODE) == -1 && errno == EINVAL, "access mode 3 was not refused with EINVAL");
	errno = 0;
	CHECK(open(SEQEMU_DEVICE_PATH, O_RDWR | O_CREAT, 0600) == -1 && errno == EINVAL, "O_CREAT was not refused with EINVAL");

	check_alsa(snd_seq_close(insp), "snd_seq_close(inspector)");
	printf("ioctls: ok\n");
	return 0;
}

/* ------------------------------------------------------------------ */
/* announce: System announcements in the kernel's order                */

static void expect_announce(struct reader *w, int type, int client, int port, const char *what)
{
	snd_seq_event_t want;

	event_header(&want, type, SND_SEQ_CLIENT_SYSTEM, SND_SEQ_PORT_SYSTEM_ANNOUNCE, w->client, w->port);
	want.data.addr.client = (unsigned char)client;
	want.data.addr.port = (unsigned char)port;
	expect_event(w, &want, what);
}

static void expect_connection(struct reader *w, int type, int sender_client, int sender_port, int dest_client,
			      int dest_port, const char *what)
{
	snd_seq_event_t want;

	event_header(&want, type, SND_SEQ_CLIENT_SYSTEM, SND_SEQ_PORT_SYSTEM_ANNOUNCE, w->client, w->port);
	want.data.connect.sender.client = (unsigned char)sender_client;
	want.data.connect.sender.port = (unsigned char)sender_port;
	want.data.connect.dest.client = (unsigned char)dest_client;
	want.data.connect.dest.port = (unsigned char)dest_port;
	expect_event(w, &want, what);
}

static int cmd_announce(int bm)
{
	const unsigned int actor_caps = SND_SEQ_PORT_CAP_WRITE | SND_SEQ_PORT_CAP_SUBS_WRITE;
	const unsigned int actor_type = SND_SEQ_PORT_TYPE_MIDI_GENERIC | SND_SEQ_PORT_TYPE_APPLICATION;
	struct reader w;
	snd_seq_t *a;
	snd_seq_t *o;
	int actor;
	int other;

	check_alsa(snd_seq_open(&w.seq, "hw", SND_SEQ_OPEN_INPUT, SND_SEQ_NONBLOCK), "snd_seq_open(watcher)");
	w.port = snd_seq_create_simple_port(w.seq, "watcher", SND_SEQ_PORT_CAP_WRITE, SND_SEQ_PORT_TYPE_APPLICATION);
	check_alsa(w.port, "snd_seq_create_simple_port(watcher)");
	w.client = snd_seq_client_id(w.seq);
	w.fd = device_fd(w.seq, POLLIN);
	check_alsa(snd_seq_connect_from(w.seq, w.port, SND_SEQ_CLIENT_SYSTEM, SND_SEQ_PORT_SYSTEM_ANNOUNCE),
		   "subscribing to System:Announce");
	expect_connection(&w, SND_SEQ_EVENT_PORT_SUBSCRIBED, SND_SEQ_CLIENT_SYSTEM, SND_SEQ_PORT_SYSTEM_ANNOUNCE,
			  w.client, w.port, "the watcher's own subscription");

	check_alsa(snd_seq_open(&a, "hw", SND_SEQ_OPEN_DUPLEX, 0), "snd_seq_open(actor)");
	actor = snd_seq_client_id(a);
	expect_announce(&w, SND_SEQ_EVENT_CLIENT_START, actor, 0, "client start");
	CHECK(snd_seq_create_simple_port(a, "actor", actor_caps, actor_type) == 0, "the actor's port is not 0");
	expect_announce(&w, SND_SEQ_EVENT_PORT_START, actor, 0, "port start");
	check_alsa(snd_seq_connect_from(a, 0, bm, 0), "connect from Browser MIDI");
	expect_connection(&w, SND_SEQ_EVENT_PORT_SUBSCRIBED, bm, 0, actor, 0, "subscription");
	check_alsa(snd_seq_disconnect_from(a, 0, bm, 0), "disconnect from Browser MIDI");
	expect_connection(&w, SND_SEQ_EVENT_PORT_UNSUBSCRIBED, bm, 0, actor, 0, "unsubscription");
	check_alsa(snd_seq_connect_from(a, 0, bm, 0), "connect from Browser MIDI again");
	expect_connection(&w, SND_SEQ_EVENT_PORT_SUBSCRIBED, bm, 0, actor, 0, "second subscription");
	/* closing deletes the port, which ends its connections without UNSUBSCRIBED broadcasts */
	check_alsa(snd_seq_close(a), "snd_seq_close(actor)");
	expect_announce(&w, SND_SEQ_EVENT_PORT_EXIT, actor, 0, "port exit on close");
	expect_announce(&w, SND_SEQ_EVENT_CLIENT_EXIT, actor, 0, "client exit on close");

	check_alsa(snd_seq_open(&o, "hw", SND_SEQ_OPEN_OUTPUT, 0), "snd_seq_open(output)");
	other = snd_seq_client_id(o);
	expect_announce(&w, SND_SEQ_EVENT_CLIENT_START, other, 0, "output client start");
	check_alsa(snd_seq_close(o), "snd_seq_close(output)");
	expect_announce(&w, SND_SEQ_EVENT_CLIENT_EXIT, other, 0, "output client exit");
	expect_quiet(&w, 200, "after the announcements");
	check_alsa(snd_seq_close(w.seq), "snd_seq_close(watcher)");
	printf("announce: ok\n");
	return 0;
}

/* ------------------------------------------------------------------ */
/* feeder: refused packets close the connection and release notes      */

static int cmd_feeder(int bm)
{
	static const struct {
		const char *name;
		unsigned char bytes[17];
		size_t len;
	} bad[] = {
		{ "empty packet", { 0 }, 0 },
		{ "one byte", { 0x90 }, 1 },
		{ "four bytes", { 0x90, 0x3c, 0x64, 0x00 }, 4 },
		{ "running status", { 0x3c, 0x64 }, 2 },
		{ "data byte 1 not below 0x80", { 0x90, 0x80, 0x64 }, 3 },
		{ "data byte 2 not below 0x80", { 0x90, 0x3c, 0x80 }, 3 },
		{ "timing clock", { 0xf8 }, 1 },
		{ "system exclusive", { 0xf0, 0x7e, 0xf7 }, 3 },
		{ "song position", { 0xf2, 0x00, 0x00 }, 3 },
		{ "program change with 3 bytes", { 0xc0, 0x05, 0x06 }, 3 },
		{ "control change with 2 bytes", { 0xb0, 0x07 }, 2 },
		{ "17 bytes", { 0x90, 0x3c, 0x64, 0x90, 0x3c, 0x64, 0x90, 0x3c, 0x64, 0x90, 0x3c, 0x64, 0x90, 0x3c, 0x64,
				0x90, 0x3c }, 17 },
	};
	struct reader r;
	snd_seq_event_t on;
	snd_seq_event_t off;

	musescore_connect(&r, "feeder-check", bm);
	note_event(&on, SND_SEQ_EVENT_NOTEON, bm, &r, 0, 60, 100);
	note_event(&off, SND_SEQ_EVENT_NOTEOFF, bm, &r, 0, 60, 64);
	for (size_t i = 0; i < sizeof bad / sizeof bad[0]; i++) {
		int f = feeder_connect();

		feeder_send(f, (const unsigned char[]){ 0x90, 0x3c, 0x64 }, 3, bad[i].name);
		expect_event(&r, &on, bad[i].name);
		feeder_send(f, bad[i].bytes, bad[i].len, bad[i].name);
		feeder_expect_closed(f, bad[i].name);
		expect_event(&r, &off, bad[i].name);
		expect_quiet(&r, 100, bad[i].name);
	}
	musescore_disconnect(&r, bm);
	printf("feeder: ok\n");
	return 0;
}

/* ------------------------------------------------------------------ */
/* rate: the cap closes a flood, a steady 500/s passes                 */

/* Note on / note off (velocity 0) pairs, so the release (velocity 64) is distinguishable. */
static void pattern_message(unsigned long i, unsigned char m[3])
{
	m[0] = (i % 2 == 0) ? 0x90 : 0x80;
	m[1] = 0x3c;
	m[2] = (i % 2 == 0) ? 0x64 : 0x00;
}

static void pattern_event(snd_seq_event_t *ev, unsigned long i, int bm, const struct reader *r)
{
	note_event(ev, i % 2 == 0 ? SND_SEQ_EVENT_NOTEON : SND_SEQ_EVENT_NOTEOFF, bm, r, 0, 60, i % 2 == 0 ? 100 : 0);
}

static bool events_equal(const snd_seq_event_t *a, const snd_seq_event_t *b)
{
	return memcmp(a, b, sizeof *a) == 0;
}

/* The flood: 2000 messages a second until seqd closes the connection. */
static void flood(void)
{
	const long interval_ns = 500000;
	struct timespec next;
	int f = feeder_connect();

	clock_gettime(CLOCK_MONOTONIC, &next);
	for (unsigned long i = 0;; i++) {
		unsigned char m[3];
		ssize_t n;

		pattern_message(i, m);
		n = send(f, m, sizeof m, MSG_NOSIGNAL);
		if (n < 0 && (errno == EPIPE || errno == ECONNRESET))
			_exit(0);
		if (n != (ssize_t)sizeof m)
			_exit(2);
		if (i >= 20000)
			_exit(3); /* ten seconds above the cap and still open */
		next.tv_nsec += interval_ns;
		if (next.tv_nsec >= 1000000000L) {
			next.tv_nsec -= 1000000000L;
			next.tv_sec++;
		}
		while (clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &next, NULL) == EINTR)
			continue;
	}
}

static int cmd_rate(int bm)
{
	struct reader r;
	snd_seq_event_t want;
	snd_seq_event_t release;
	unsigned long delivered = 0;
	bool released = false;
	bool child_done = false;
	long long start;
	long long end = 0;
	long long quiet_since = 0;
	pid_t child;
	int status = 0;

	musescore_connect(&r, "rate-check", bm);
	note_event(&release, SND_SEQ_EVENT_NOTEOFF, bm, &r, 0, 60, 64);

	start = now_ms();
	fflush(stdout);
	child = fork();
	CHECK(child >= 0, "fork() failed: %s", strerror(errno));
	if (child == 0)
		flood();

	for (;;) {
		struct pollfd p = { .fd = r.fd, .events = POLLIN };
		int n;

		if (snd_seq_event_input_pending(r.seq, 0) == 0) {
			do
				n = poll(&p, 1, 100);
			while (n < 0 && errno == EINTR);
			CHECK(n >= 0, "poll() failed: %s", strerror(errno));
		} else {
			n = 1;
		}
		if (n == 0) {
			if (!child_done) {
				pid_t w = waitpid(child, &status, WNOHANG);

				CHECK(w >= 0, "waitpid() failed: %s", strerror(errno));
				if (w == child) {
					child_done = true;
					end = now_ms();
					quiet_since = end;
				}
			} else if (now_ms() - quiet_since >= 500) {
				break;
			}
			continue;
		}
		{
			snd_seq_event_t *ev = NULL;
			int err = snd_seq_event_input(r.seq, &ev);

			if (err == -EAGAIN)
				continue;
			CHECK(err >= 0 && ev != NULL, "snd_seq_event_input failed: %s", snd_strerror(err));
			CHECK(!released, "an event arrived after the release");
			pattern_event(&want, delivered, bm, &r);
			if (events_equal(ev, &want)) {
				delivered++;
			} else {
				CHECK(events_equal(ev, &release) && delivered % 2 == 1,
				      "event %lu of the flood is neither the next message nor the release", delivered);
				released = true;
			}
			quiet_since = now_ms();
		}
	}
	CHECK(WIFEXITED(status) && WEXITSTATUS(status) == 0,
	      "the flooding process ended with status 0x%x (3: seqd never closed the connection)", (unsigned int)status);
	CHECK(released == (delivered % 2 == 1), "%lu messages delivered, but the release %s", delivered,
	      released ? "arrived" : "did not arrive");
	{
		const double seconds = (double)(end - start) / 1000.0;
		const double ceiling = 1000.0 + 1000.0 * seconds + 1.0;

		CHECK(delivered >= 1000, "only %lu messages passed before the cap closed the connection; the burst is 1000",
		      delivered);
		CHECK((double)delivered <= ceiling, "%lu messages passed in %.3f s; the cap allows at most %.0f", delivered,
		      seconds, ceiling);
		printf("RATE-DELIVERED %lu\n", delivered);
	}

	/* 500 messages a second pass, in order */
	{
		const unsigned long total = 1250;
		unsigned long received = 0;
		int f = feeder_connect();

		for (unsigned long i = 0; i < total; i++) {
			unsigned char m[3];

			pattern_message(i, m);
			feeder_send(f, m, sizeof m, "steady rate");
			sleep_ms(2);
			for (;;) {
				snd_seq_event_t *ev = NULL;
				int err = snd_seq_event_input(r.seq, &ev);

				if (err == -EAGAIN)
					break;
				CHECK(err >= 0 && ev != NULL, "snd_seq_event_input failed: %s", snd_strerror(err));
				pattern_event(&want, received, bm, &r);
				CHECK(events_equal(ev, &want), "steady rate: event %lu is not message %lu", received, received);
				received++;
			}
		}
		while (received < total) {
			pattern_event(&want, received, bm, &r);
			expect_event(&r, &want, "steady rate, draining");
			received++;
		}
		close(f);
		expect_quiet(&r, 300, "after the steady rate");
	}
	musescore_disconnect(&r, bm);
	printf("rate: ok\n");
	return 0;
}

/* ------------------------------------------------------------------ */
/* capacity: a reader that stops reading loses events, others do not   */

#define CAPACITY_MESSAGES 900
#define CAPACITY_CHUNK 100

static void capacity_message(int i, unsigned char m[3])
{
	m[0] = 0xb0;
	m[1] = (unsigned char)(i / 128);
	m[2] = (unsigned char)(i % 128);
}

static void capacity_event(snd_seq_event_t *ev, int i, int bm, const struct reader *r)
{
	control_event(ev, SND_SEQ_EVENT_CONTROLLER, bm, r, 0, (unsigned int)(i / 128), i % 128);
}

static int cmd_capacity(int bm)
{
	struct reader stalled;
	struct reader reader;
	snd_seq_event_t want;
	unsigned char m[3];
	int kept = 0;
	int f;

	musescore_connect(&stalled, "stalled", bm);
	musescore_connect(&reader, "reader", bm);
	f = feeder_connect();
	for (int chunk = 0; chunk < CAPACITY_MESSAGES / CAPACITY_CHUNK; chunk++) {
		for (int i = chunk * CAPACITY_CHUNK; i < (chunk + 1) * CAPACITY_CHUNK; i++) {
			capacity_message(i, m);
			feeder_send(f, m, sizeof m, "capacity");
		}
		for (int i = chunk * CAPACITY_CHUNK; i < (chunk + 1) * CAPACITY_CHUNK; i++) {
			capacity_event(&want, i, bm, &reader);
			expect_event(&reader, &want, "the reading client");
		}
	}

	/* the stalled client kept a prefix, at least as many as the kernel's 200-event FIFO */
	for (;;) {
		snd_seq_event_t *ev = NULL;
		int err = snd_seq_event_input(stalled.seq, &ev);

		if (err == -EAGAIN)
			break;
		CHECK(err >= 0 && ev != NULL, "snd_seq_event_input failed: %s", snd_strerror(err));
		capacity_event(&want, kept, bm, &stalled);
		CHECK(events_equal(ev, &want), "the stalled client's event %d is not message %d", kept, kept);
		kept++;
	}
	CHECK(kept >= 200, "the stalled client kept only %d events; the kernel's queue holds 200", kept);
	CHECK(kept < CAPACITY_MESSAGES, "the stalled client kept all %d events; nothing was dropped", kept);
	printf("DROPPED %d\n", CAPACITY_MESSAGES - kept);

	/* delivery resumes once it reads */
	capacity_message(CAPACITY_MESSAGES, m);
	feeder_send(f, m, sizeof m, "after draining");
	capacity_event(&want, CAPACITY_MESSAGES, bm, &reader);
	expect_event(&reader, &want, "the reading client, after draining");
	capacity_event(&want, CAPACITY_MESSAGES, bm, &stalled);
	expect_event(&stalled, &want, "the stalled client, after draining");
	close(f);
	expect_quiet(&reader, 200, "the reading client at the end");
	expect_quiet(&stalled, 200, "the stalled client at the end");
	musescore_disconnect(&stalled, bm);
	musescore_disconnect(&reader, bm);
	printf("capacity: ok\n");
	return 0;
}

/* ------------------------------------------------------------------ */
/* blocking: poll() wakes on an event; a blocking read waits for one   */

static int cmd_blocking(int bm)
{
	struct reader r;
	snd_seq_event_t want;
	struct pollfd p;
	long long t0;
	pid_t child;
	int status = 0;
	int n;

	check_alsa(snd_seq_open(&r.seq, "default", SND_SEQ_OPEN_INPUT, 0), "snd_seq_open(\"default\", INPUT, blocking)");
	check_alsa(snd_seq_set_client_name(r.seq, "blocking"), "snd_seq_set_client_name");
	r.port = snd_seq_create_simple_port(r.seq, "in", SND_SEQ_PORT_CAP_WRITE, SND_SEQ_PORT_TYPE_MIDI_GENERIC);
	check_alsa(r.port, "snd_seq_create_simple_port");
	check_alsa(snd_seq_connect_from(r.seq, r.port, bm, 0), "snd_seq_connect_from");
	r.client = snd_seq_client_id(r.seq);
	r.fd = device_fd(r.seq, POLLIN);
	CHECK((fcntl(r.fd, F_GETFL) & O_NONBLOCK) == 0, "the blocking handle is non-blocking");

	fflush(stdout);
	child = fork();
	CHECK(child >= 0, "fork() failed: %s", strerror(errno));
	if (child == 0) {
		int f;

		sleep_ms(300);
		f = feeder_connect();
		if (send(f, (const unsigned char[]){ 0x90, 0x3c, 0x64 }, 3, MSG_NOSIGNAL) != 3)
			_exit(2);
		sleep_ms(300);
		if (send(f, (const unsigned char[]){ 0x80, 0x3c, 0x00 }, 3, MSG_NOSIGNAL) != 3)
			_exit(2);
		close(f);
		_exit(0);
	}

	t0 = now_ms();
	p = (struct pollfd){ .fd = r.fd, .events = POLLIN };
	do
		n = poll(&p, 1, 5000);
	while (n < 0 && errno == EINTR);
	CHECK(n == 1 && (p.revents & POLLIN) != 0, "poll() did not wake for the event (%d)", n);
	CHECK(now_ms() - t0 >= 250, "poll() returned after %lld ms, before the event was sent", now_ms() - t0);
	note_event(&want, SND_SEQ_EVENT_NOTEON, bm, &r, 0, 60, 100);
	expect_event(&r, &want, "the event poll() woke for");

	t0 = now_ms();
	{
		snd_seq_event_t *ev = NULL;
		int err = snd_seq_event_input(r.seq, &ev); /* blocks in read() */

		CHECK(err >= 0 && ev != NULL, "the blocking snd_seq_event_input failed: %s", snd_strerror(err));
		CHECK(now_ms() - t0 >= 250, "the blocking read returned after %lld ms, before the event was sent",
		      now_ms() - t0);
		note_event(&want, SND_SEQ_EVENT_NOTEOFF, bm, &r, 0, 60, 0);
		CHECK(events_equal(ev, &want), "the blocking read returned the wrong event");
	}
	CHECK(waitpid(child, &status, 0) == child && WIFEXITED(status) && WEXITSTATUS(status) == 0,
	      "the feeding process failed (status 0x%x)", (unsigned int)status);
	check_alsa(snd_seq_close(r.seq), "snd_seq_close");
	printf("blocking: ok\n");
	return 0;
}

/* ------------------------------------------------------------------ */
/* closed handles (libseqemu_guard.c)                                  */

static bool client_exists(snd_seq_t *insp, int client)
{
	snd_seq_client_info_t *ci;
	int err;

	snd_seq_client_info_alloca(&ci);
	err = snd_seq_get_any_client_info(insp, client, ci);
	CHECK(err == 0 || err == -ENOENT, "client info of client %d returned %d (%s)", client, err, snd_strerror(err));
	return err == 0;
}

static void wait_client_gone(snd_seq_t *insp, int client, const char *what)
{
	const long long deadline = now_ms() + EVENT_TIMEOUT_MS;

	while (client_exists(insp, client)) {
		CHECK(now_ms() < deadline, "%s: client %d still exists after %d ms", what, client, EVENT_TIMEOUT_MS);
		sleep_ms(5);
	}
}

/*
 * AlsaMidiInPort::doProcess(): reads the handle every 2 ms while running,
 * through the pointer it keeps, also after disconnect() closed the handle
 * and until stop() ends the thread.
 */
struct musescore_input {
	snd_seq_t *seq;
	atomic_bool running;  /* AlsaMidiInPort::m_running */
	atomic_bool closed;   /* snd_seq_close() has returned */
	atomic_int reads;
	atomic_int late;      /* reads that began after snd_seq_close() returned */
	/* written by the thread, read after it is joined */
	int wrong;            /* late reads that did not answer -EBADFD with no event */
	int first_wrong_err;
	bool first_wrong_event;
};

static void *musescore_input_thread(void *arg)
{
	struct musescore_input *in = arg;
	snd_seq_event_t sentinel;

	while (atomic_load(&in->running)) {
		const bool late = atomic_load(&in->closed);
		snd_seq_event_t *ev = &sentinel; /* the call must clear it */
		int err = snd_seq_event_input(in->seq, &ev);

		if (late) {
			if ((err != -EBADFD || ev != NULL) && in->wrong++ == 0) {
				in->first_wrong_err = err;
				in->first_wrong_event = ev != NULL;
			}
			atomic_fetch_add(&in->late, 1);
		}
		atomic_fetch_add(&in->reads, 1);
		sleep_ms(2);
	}
	return NULL;
}

static void wait_count(atomic_int *count, int target, const char *what)
{
	const long long deadline = now_ms() + EVENT_TIMEOUT_MS;

	while (atomic_load(count) < target) {
		CHECK(now_ms() < deadline, "%s: %d of %d within %d ms", what, atomic_load(count), target, EVENT_TIMEOUT_MS);
		sleep_ms(2);
	}
}

/* MuseScore's disconnect(): the handle is closed while its input thread still reads it (MuseScore issue 35998). */
static int cmd_close_while_reading(int bm)
{
	struct musescore_input in = { 0 };
	struct reader ms;
	snd_seq_t *insp;
	pthread_t thread;
	int err;

	musescore_connect(&ms, "MuseScore", bm);
	in.seq = ms.seq;
	atomic_init(&in.running, true);
	atomic_init(&in.closed, false);
	atomic_init(&in.reads, 0);
	atomic_init(&in.late, 0);
	CHECK(pthread_create(&thread, NULL, musescore_input_thread, &in) == 0, "pthread_create failed");
	wait_count(&in.reads, 5, "reads by the input thread before the close");

	insp = open_inspector();
	musescore_disconnect(&ms, bm);
	atomic_store(&in.closed, true);
	wait_client_gone(insp, ms.client, "after snd_seq_close");
	CHECK(read_use(insp, bm, 0) == 0, "Browser MIDI still has subscribers after MuseScore closed");
	wait_count(&in.late, 20, "reads by the input thread after the close");

	/* stop(): only now does the thread end */
	atomic_store(&in.running, false);
	CHECK(pthread_join(thread, NULL) == 0, "pthread_join failed");
	CHECK(in.wrong == 0,
	      "%d of %d reads after snd_seq_close were not answered -EBADFD with no event; the first returned %d (%s) and %s",
	      in.wrong, atomic_load(&in.late), in.first_wrong_err, snd_strerror(in.first_wrong_err),
	      in.first_wrong_event ? "an event" : "no event");

	/* the handle is still valid memory: closing it again is refused, not a second free */
	err = snd_seq_close(in.seq);
	CHECK(err == -EBADFD, "a second snd_seq_close of the handle returned %d (%s), not -EBADFD", err, snd_strerror(err));
	check_alsa(snd_seq_close(insp), "snd_seq_close(inspector)");
	printf("close-while-reading: ok\n");
	return 0;
}

/* A blocking read in progress while another thread closes the handle. */
struct blocked_read {
	snd_seq_t *seq;
	atomic_int tid;
	/* written by the thread, read after it is joined */
	int err;
	bool got;
	snd_seq_event_t event; /* copied out of the handle's input buffer, after the close */
	int late_err;
	snd_seq_event_t *late_ev;
};

static void *blocked_read_thread(void *arg)
{
	struct blocked_read *b = arg;
	snd_seq_event_t *ev = NULL;

	atomic_store(&b->tid, (int)gettid());
	b->err = snd_seq_event_input(b->seq, &ev); /* blocks in recv() until the feeder sends */
	if (b->err >= 0 && ev != NULL) {
		b->event = *ev;
		b->got = true;
	}
	b->late_ev = &b->event;
	b->late_err = snd_seq_event_input(b->seq, &b->late_ev);
	return NULL;
}

/* The system call a thread of this process is blocked in; -1 while it runs. */
static long blocked_syscall(int tid)
{
	char path[64];
	char line[256];
	long nr = -1;
	FILE *f;

	snprintf(path, sizeof path, "/proc/self/task/%d/syscall", tid);
	f = fopen(path, "r");
	CHECK(f != NULL, "cannot open %s: %s", path, strerror(errno));
	if (fgets(line, sizeof line, f) == NULL || sscanf(line, "%ld", &nr) != 1)
		nr = -1; /* "running" */
	fclose(f);
	return nr;
}

static int cmd_close_during_read(int bm)
{
	struct blocked_read b = { 0 };
	snd_seq_event_t want;
	struct reader r;
	struct timespec until;
	snd_seq_t *insp;
	pthread_t thread;
	long long deadline;
	long long t0;
	int tid;
	int err;
	int f;

	check_alsa(snd_seq_open(&r.seq, "default", SND_SEQ_OPEN_INPUT, 0), "snd_seq_open(\"default\", INPUT, blocking)");
	check_alsa(snd_seq_set_client_name(r.seq, "blocked"), "snd_seq_set_client_name");
	r.port = snd_seq_create_simple_port(r.seq, "in", SND_SEQ_PORT_CAP_WRITE, SND_SEQ_PORT_TYPE_MIDI_GENERIC);
	check_alsa(r.port, "snd_seq_create_simple_port");
	check_alsa(snd_seq_connect_from(r.seq, r.port, bm, 0), "snd_seq_connect_from");
	r.client = snd_seq_client_id(r.seq);
	b.seq = r.seq;
	atomic_init(&b.tid, 0);
	CHECK(pthread_create(&thread, NULL, blocked_read_thread, &b) == 0, "pthread_create failed");
	deadline = now_ms() + EVENT_TIMEOUT_MS;
	while ((tid = atomic_load(&b.tid)) == 0 || blocked_syscall(tid) != SYS_recvfrom) {
		CHECK(now_ms() < deadline, "the reading thread was not blocked in recvfrom() within %d ms", EVENT_TIMEOUT_MS);
		sleep_ms(5);
	}

	t0 = now_ms();
	err = snd_seq_close(r.seq);
	CHECK(err == 0, "snd_seq_close during a read returned %d (%s)", err, snd_strerror(err));
	CHECK(now_ms() - t0 < 1000, "snd_seq_close waited %lld ms for the read in progress", now_ms() - t0);
	insp = open_inspector();
	CHECK(client_exists(insp, r.client), "client %d was destroyed while a read on it was in progress", r.client);

	f = feeder_connect();
	feeder_send(f, (const unsigned char[]){ 0x90, 0x3c, 0x64 }, 3, "note on");
	CHECK(clock_gettime(CLOCK_REALTIME, &until) == 0, "clock_gettime failed");
	until.tv_sec += EVENT_TIMEOUT_MS / 1000;
	err = pthread_timedjoin_np(thread, NULL, &until);
	CHECK(err == 0, "the read in progress did not return within %d ms of the event (%s)", EVENT_TIMEOUT_MS,
	      strerror(err));
	CHECK(b.err >= 0 && b.got, "the read in progress returned %d (%s) and %s", b.err, snd_strerror(b.err),
	      b.got ? "an event" : "no event");
	note_event(&want, SND_SEQ_EVENT_NOTEON, bm, &r, 0, 60, 100);
	CHECK(events_equal(&b.event, &want), "the read in progress returned the wrong event");
	CHECK(b.late_err == -EBADFD && b.late_ev == NULL,
	      "the read after it returned %d (%s) and %s; expected -EBADFD and no event", b.late_err,
	      snd_strerror(b.late_err), b.late_ev != NULL ? "an event" : "no event");
	wait_client_gone(insp, r.client, "once the read in progress returned");
	close(f);
	check_alsa(snd_seq_close(insp), "snd_seq_close(inspector)");
	printf("close-during-read: ok\n");
	return 0;
}

/* AlsaMidiInPort::availableDevices() every 5 s: a handle that never receives is freed when it is closed. */
static int cmd_device_lists(void)
{
	const unsigned int cap = SND_SEQ_PORT_CAP_SUBS_READ | SND_SEQ_PORT_CAP_READ;
	const int lists = 200;
	struct device devices[8];
	struct mallinfo2 before;
	struct mallinfo2 after;

	musescore_devices(SND_SEQ_OPEN_INPUT, cap, devices, 8); /* alsa-lib reads its configuration once */
	before = mallinfo2();
	for (int i = 0; i < lists; i++)
		musescore_devices(SND_SEQ_OPEN_INPUT, cap, devices, 8);
	after = mallinfo2();
	CHECK(after.uordblks <= before.uordblks + 64 * 1024,
	      "the heap grew by %zu bytes over %d device lists; a handle kept after its close holds a 16000-byte input buffer",
	      after.uordblks - before.uordblks, lists);
	printf("device-lists: ok\n");
	return 0;
}

/* ------------------------------------------------------------------ */
/* helpers for run-tests.sh                                            */

/* A MuseScore-like client that stays connected until SIGTERM. */
static int cmd_hold(int bm, const char *ready_file)
{
	struct reader r;
	sigset_t set;
	int sig = 0;

	sigemptyset(&set);
	sigaddset(&set, SIGTERM);
	CHECK(sigprocmask(SIG_BLOCK, &set, NULL) == 0, "sigprocmask failed");
	musescore_connect(&r, "MuseScore", bm);
	write_file(ready_file, "ready\n");
	CHECK(sigwait(&set, &sig) == 0 && sig == SIGTERM, "sigwait failed");
	musescore_disconnect(&r, bm);
	return 0;
}

static int cmd_wait_readers(int bm, int count)
{
	snd_seq_t *insp = open_inspector();
	const long long deadline = now_ms() + 5000;
	int n;

	while ((n = read_use(insp, bm, 0)) != count) {
		CHECK(now_ms() < deadline, "Browser MIDI has %d subscribers after 5 s, not %d", n, count);
		sleep_ms(20);
	}
	check_alsa(snd_seq_close(insp), "snd_seq_close");
	return 0;
}

static int cmd_feed(int argc, char **argv)
{
	int f = feeder_connect();

	for (int i = 0; i < argc; i++) {
		unsigned char bytes[3];
		size_t len = 0;
		const char *s = argv[i];

		for (;;) {
			char *end;
			unsigned long v;

			CHECK(len < sizeof bytes, "\"%s\" has more than 3 bytes", argv[i]);
			errno = 0;
			v = strtoul(s, &end, 16);
			CHECK(errno == 0 && end == s + 2 && v <= 0xff, "\"%s\" is not hex bytes separated by ':'", argv[i]);
			bytes[len++] = (unsigned char)v;
			if (*end == '\0')
				break;
			CHECK(*end == ':', "\"%s\" is not hex bytes separated by ':'", argv[i]);
			s = end + 1;
		}
		feeder_send(f, bytes, len, argv[i]);
	}
	CHECK(close(f) == 0, "close() of the feeder socket failed");
	return 0;
}

static int cmd_find_client(const char *name)
{
	snd_seq_t *h = open_inspector();
	snd_seq_client_info_t *info;
	int found = -1;

	snd_seq_client_info_alloca(&info);
	snd_seq_client_info_set_client(info, -1);
	while (snd_seq_query_next_client(h, info) >= 0) {
		if (strcmp(snd_seq_client_info_get_name(info), name) == 0) {
			CHECK(found < 0, "more than one client is named \"%s\"", name);
			found = snd_seq_client_info_get_client(info);
		}
	}
	CHECK(found >= 0, "no client is named \"%s\"", name);
	check_alsa(snd_seq_close(h), "snd_seq_close");
	printf("%d\n", found);
	return 0;
}

/* With no seqd to reach, opening fails the way a missing device does. */
static int cmd_absent(void)
{
	snd_seq_t *h = NULL;
	int err = snd_seq_open(&h, "default", SND_SEQ_OPEN_INPUT, 0);
	int fd;

	CHECK(err == -ENODEV, "snd_seq_open returned %d (%s), not -ENODEV", err, snd_strerror(err));
	errno = 0;
	fd = open(SEQEMU_DEVICE_PATH, O_RDWR | O_CLOEXEC);
	CHECK(fd == -1 && errno == ENODEV, "open() returned %d with errno %d, not ENODEV", fd, errno);
	printf("absent: ok\n");
	return 0;
}

/* seqd stops with a note and the pedal down: both are released first. */
static int cmd_release_on_shutdown(int bm, const char *ready_file)
{
	struct reader r;
	snd_seq_event_t want;
	snd_seq_event_t sentinel;
	snd_seq_event_t *ev = &sentinel;
	snd_seq_client_info_t *ci;
	int f;
	int err;

	musescore_connect(&r, "shutdown-check", bm);
	f = feeder_connect();
	feeder_send(f, (const unsigned char[]){ 0x90, 0x3c, 0x64 }, 3, "note");
	note_event(&want, SND_SEQ_EVENT_NOTEON, bm, &r, 0, 60, 100);
	expect_event(&r, &want, "note");
	feeder_send(f, (const unsigned char[]){ 0xb0, 0x40, 0x7f }, 3, "pedal");
	control_event(&want, SND_SEQ_EVENT_CONTROLLER, bm, &r, 0, 64, 127);
	expect_event(&r, &want, "pedal");
	write_file(ready_file, "ready\n");

	note_event(&want, SND_SEQ_EVENT_NOTEOFF, bm, &r, 0, 60, 64);
	expect_event_within(&r, &want, 15000, "note release at shutdown");
	control_event(&want, SND_SEQ_EVENT_CONTROLLER, bm, &r, 0, 64, 0);
	expect_event(&r, &want, "pedal release at shutdown");
	feeder_expect_closed(f, "shutdown");

	/* with seqd gone, requests fail with ENODEV and reading finds no events, never end of file */
	snd_seq_client_info_alloca(&ci);
	{
		const long long deadline = now_ms() + 5000;

		while ((err = snd_seq_get_client_info(r.seq, ci)) == 0) {
			CHECK(now_ms() < deadline, "seqd still answers 5 s after it released the notes");
			sleep_ms(20);
		}
	}
	CHECK(err == -ENODEV, "a request after seqd exited returned %d (%s), not -ENODEV", err, snd_strerror(err));
	err = snd_seq_event_input(r.seq, &ev);
	CHECK(err == -EAGAIN && ev == NULL, "reading after seqd exited returned %d, not -EAGAIN", err);
	check_alsa(snd_seq_close(r.seq), "snd_seq_close after seqd exited");
	printf("release-on-shutdown: ok\n");
	return 0;
}

/* ------------------------------------------------------------------ */

static void usage(void) __attribute__((noreturn));
static void usage(void)
{
	fprintf(stderr,
		"usage: seqemu-test musescore <browser-midi-client> <seqd-pid>\n"
		"       seqemu-test ioctls\n"
		"       seqemu-test announce <browser-midi-client>\n"
		"       seqemu-test feeder <browser-midi-client>\n"
		"       seqemu-test rate <browser-midi-client>\n"
		"       seqemu-test capacity <browser-midi-client>\n"
		"       seqemu-test blocking <browser-midi-client>\n"
		"       seqemu-test close-while-reading <browser-midi-client>\n"
		"       seqemu-test close-during-read <browser-midi-client>\n"
		"       seqemu-test device-lists\n"
		"       seqemu-test hold <browser-midi-client> <ready-file>\n"
		"       seqemu-test wait-readers <browser-midi-client> <count>\n"
		"       seqemu-test feed <hex:hex[:hex]>...\n"
		"       seqemu-test find-client <name>\n"
		"       seqemu-test absent\n"
		"       seqemu-test release-on-shutdown <browser-midi-client> <ready-file>\n");
	exit(2);
}

int main(int argc, char **argv)
{
	const char *cmd;

	if (argc < 2)
		usage();
	cmd = argv[1];
	subcommand = cmd;
	setvbuf(stdout, NULL, _IOLBF, 0);

	if (strcmp(cmd, "musescore") == 0 && argc == 4)
		return cmd_musescore(parse_int(argv[2], "client"), parse_int(argv[3], "pid"));
	if (strcmp(cmd, "ioctls") == 0 && argc == 2)
		return cmd_ioctls();
	if (strcmp(cmd, "announce") == 0 && argc == 3)
		return cmd_announce(parse_int(argv[2], "client"));
	if (strcmp(cmd, "feeder") == 0 && argc == 3)
		return cmd_feeder(parse_int(argv[2], "client"));
	if (strcmp(cmd, "rate") == 0 && argc == 3)
		return cmd_rate(parse_int(argv[2], "client"));
	if (strcmp(cmd, "capacity") == 0 && argc == 3)
		return cmd_capacity(parse_int(argv[2], "client"));
	if (strcmp(cmd, "blocking") == 0 && argc == 3)
		return cmd_blocking(parse_int(argv[2], "client"));
	if (strcmp(cmd, "close-while-reading") == 0 && argc == 3)
		return cmd_close_while_reading(parse_int(argv[2], "client"));
	if (strcmp(cmd, "close-during-read") == 0 && argc == 3)
		return cmd_close_during_read(parse_int(argv[2], "client"));
	if (strcmp(cmd, "device-lists") == 0 && argc == 2)
		return cmd_device_lists();
	if (strcmp(cmd, "hold") == 0 && argc == 4)
		return cmd_hold(parse_int(argv[2], "client"), argv[3]);
	if (strcmp(cmd, "wait-readers") == 0 && argc == 4)
		return cmd_wait_readers(parse_int(argv[2], "client"), parse_int(argv[3], "count"));
	if (strcmp(cmd, "feed") == 0 && argc >= 3)
		return cmd_feed(argc - 2, argv + 2);
	if (strcmp(cmd, "find-client") == 0 && argc == 3)
		return cmd_find_client(argv[2]);
	if (strcmp(cmd, "absent") == 0 && argc == 2)
		return cmd_absent();
	if (strcmp(cmd, "release-on-shutdown") == 0 && argc == 4)
		return cmd_release_on_shutdown(parse_int(argv[2], "client"), argv[3]);
	usage();
}
