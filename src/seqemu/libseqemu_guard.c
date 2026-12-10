/*
 * libseqemu.so, the layer above alsa-lib: a closed input handle stays safe
 * for the thread that still reads it.
 *
 * MuseScore 4.7.8 reads MIDI input on a thread that calls
 * snd_seq_event_input() on its handle every 2 ms for as long as it is
 * connected (AlsaMidiInPort::doProcess(),
 * src/framework/midi/internal/platform/lin/alsamidiinport.cpp:267-347).
 * AlsaMidiInPort::disconnect() (alsamidiinport.cpp:195-212) calls
 * snd_seq_close() on that handle before stop() ends the thread. alsa-lib's
 * snd_seq_close() frees the handle and its input buffer (alsa-lib v1.2.14
 * src/seq/seq.c:1119-1136). snd_seq_event_input() reads the buffer's fill
 * level from the handle, then read()s into the buffer (seq.c:4506-4584). A
 * poll that falls between the close and the end of the thread therefore
 * writes into freed memory. MuseScore is always connected to Browser MIDI,
 * so this can happen at every quit
 * (https://github.com/musescore/MuseScore/issues/35998).
 *
 * This file interposes snd_seq_open(), snd_seq_open_lconf(),
 * snd_seq_connect_from(), snd_seq_event_input() and snd_seq_close().
 *
 * - A handle opened for input is tracked. It becomes *receiving* once it
 *   subscribes to a sender (snd_seq_connect_from()) or is read
 *   (snd_seq_event_input()). MuseScore subscribes before it starts its
 *   input thread, so the handle is marked before any read can begin.
 * - snd_seq_close() on a receiving handle ends the connection the way
 *   alsa-lib's own close does (seq_hw.c:42-53): it close()s the handle's
 *   descriptor, and seqd destroys the client. If a snd_seq_event_input() on
 *   that handle is in progress, the descriptor is closed when that call
 *   returns instead, so a read never reaches a descriptor number that
 *   another file may have taken.
 * - The handle's memory is kept for the rest of the process. The pointer
 *   the reading thread still holds stays valid, and no later open can reuse
 *   its address. Every later snd_seq_event_input() or
 *   snd_seq_connect_from() on it answers EBADFD without entering alsa-lib,
 *   and a second snd_seq_close() is refused the same way.
 *
 * A kept handle costs its input buffer, 500 events of 32 bytes
 * (seq_hw.c:581-582), plus the handle itself. MuseScore keeps one when it
 * quits, and one each time its MIDI input device changes.
 *
 * Handles that never receive are closed by alsa-lib at once, as usual.
 * MuseScore opens one every 5 s to list the MIDI devices, and closes it on
 * the same thread (midideviceslistener.cpp:66-77, alsamidiinport.cpp:73-134).
 * Handles opened only for output are not tracked.
 *
 * alsa-lib's functions are found with dlsym(RTLD_NEXT), on first use: the
 * library is preloaded into processes that never load alsa-lib.
 */
#define _GNU_SOURCE

#include <alsa/asoundlib.h>

#include <errno.h>
#include <poll.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#include "libseqemu.h"

typedef int (*seq_open_fn)(snd_seq_t **, const char *, int, int);
typedef int (*seq_open_lconf_fn)(snd_seq_t **, const char *, int, int, snd_config_t *);
typedef int (*seq_close_fn)(snd_seq_t *);
typedef int (*seq_connect_from_fn)(snd_seq_t *, int, int, int);
typedef int (*seq_event_input_fn)(snd_seq_t *, snd_seq_event_t **);
typedef int (*seq_poll_descriptors_fn)(snd_seq_t *, struct pollfd *, unsigned int, short);
typedef int (*seq_client_id_fn)(snd_seq_t *);

/* alsa-lib's implementations, resolved once on first use. */
static struct {
	seq_open_fn open;
	seq_open_lconf_fn open_lconf;
	seq_close_fn close;
	seq_connect_from_fn connect_from;
	seq_event_input_fn event_input;
	seq_poll_descriptors_fn poll_descriptors;
	seq_client_id_fn client_id;
} alsa;

/* An input handle, from its snd_seq_open() until its snd_seq_close(), or for good once it has received. */
struct handle {
	struct handle *next;
	snd_seq_t *seq;
	int client;            /* the sequencer client number, for messages */
	int fd;                /* the descriptor alsa-lib reads; -1 once closed */
	unsigned int reading;  /* snd_seq_event_input() calls in progress */
	bool receiving;        /* subscribed to a sender, or read: kept when closed */
	bool closed;           /* snd_seq_close() was called */
	bool late_reported;    /* a read after the close was reported */
};

/* Guards the list and every field of its entries. Never held while alsa-lib or close() runs. */
static pthread_mutex_t handles_lock = PTHREAD_MUTEX_INITIALIZER;
static struct handle *handles;

static pthread_once_t guard_once = PTHREAD_ONCE_INIT;

static void lock_handles(void)
{
	pthread_mutex_lock(&handles_lock);
}

static void unlock_handles(void)
{
	pthread_mutex_unlock(&handles_lock);
}

static void guard_init(void)
{
	alsa.open = (seq_open_fn)resolve("alsa-lib's", "snd_seq_open");
	alsa.open_lconf = (seq_open_lconf_fn)resolve("alsa-lib's", "snd_seq_open_lconf");
	alsa.close = (seq_close_fn)resolve("alsa-lib's", "snd_seq_close");
	alsa.connect_from = (seq_connect_from_fn)resolve("alsa-lib's", "snd_seq_connect_from");
	alsa.event_input = (seq_event_input_fn)resolve("alsa-lib's", "snd_seq_event_input");
	alsa.poll_descriptors = (seq_poll_descriptors_fn)resolve("alsa-lib's", "snd_seq_poll_descriptors");
	alsa.client_id = (seq_client_id_fn)resolve("alsa-lib's", "snd_seq_client_id");
	/* a child forked while another thread held the lock must not inherit it locked */
	if (pthread_atfork(lock_handles, unlock_handles, unlock_handles) != 0) {
		say("pthread_atfork() failed; libseqemu.so cannot work in this process");
		abort();
	}
}

static void guard_ensure_init(void)
{
	if (pthread_once(&guard_once, guard_init) != 0)
		abort();
}

/* Called with handles_lock held. */
static struct handle **find(const snd_seq_t *seq)
{
	struct handle **link = &handles;

	while (*link != NULL && (*link)->seq != seq)
		link = &(*link)->next;
	return link;
}

/*
 * Tracks a handle snd_seq_open() or snd_seq_open_lconf() just opened for
 * input. Untracked, the handle could not be kept safe when closed, so a
 * handle that cannot be tracked is closed again and the open fails.
 */
static int track(snd_seq_t **seqp, int streams, const char *call)
{
	struct pollfd p;
	struct handle *h;
	int client;

	if ((streams & SND_SEQ_OPEN_INPUT) == 0)
		return 0;
	client = alsa.client_id(*seqp);
	if (alsa.poll_descriptors(*seqp, &p, 1, POLLIN) != 1) {
		say("%s(): sequencer client %d has no input descriptor to poll; closing it, and the open fails with ENXIO",
		    call, client);
		alsa.close(*seqp);
		*seqp = NULL;
		return -ENXIO;
	}
	h = calloc(1, sizeof *h);
	if (h == NULL) {
		say("%s(): no memory to track sequencer client %d; closing it, and the open fails with ENOMEM", call,
		    client);
		alsa.close(*seqp);
		*seqp = NULL;
		return -ENOMEM;
	}
	h->seq = *seqp;
	h->client = client;
	h->fd = p.fd;
	lock_handles();
	h->next = handles;
	handles = h;
	unlock_handles();
	return 0;
}

/* Ends a kept handle's connection, as alsa-lib's snd_seq_hw_close() does: 0, or a negative errno. */
static int end_connection(int client, int fd)
{
	int err;

	if (close(fd) == 0)
		return 0;
	err = -errno;
	say("closing descriptor %d of sequencer client %d failed: %s", fd, client, strerror(-err));
	return err;
}

/* The answer to a call on a closed handle. Called with handles_lock held, which it releases. */
static int refuse_closed(struct handle *h, const char *call)
{
	const bool first = !h->late_reported;
	const int client = h->client;

	h->late_reported = true;
	unlock_handles();
	if (first)
		say("%s() on sequencer client %d after its snd_seq_close(); answered EBADFD, as is every later call on it (the caller still uses a handle it closed; see https://github.com/musescore/MuseScore/issues/35998)",
		    call, client);
	return -EBADFD;
}

int snd_seq_open(snd_seq_t **seqp, const char *name, int streams, int mode)
{
	int err;

	guard_ensure_init();
	err = alsa.open(seqp, name, streams, mode);
	if (err < 0)
		return err;
	return track(seqp, streams, "snd_seq_open");
}

int snd_seq_open_lconf(snd_seq_t **seqp, const char *name, int streams, int mode, snd_config_t *lconf)
{
	int err;

	guard_ensure_init();
	err = alsa.open_lconf(seqp, name, streams, mode, lconf);
	if (err < 0)
		return err;
	return track(seqp, streams, "snd_seq_open_lconf");
}

int snd_seq_connect_from(snd_seq_t *seq, int myport, int src_client, int src_port)
{
	struct handle *h;
	int err;

	guard_ensure_init();
	lock_handles();
	h = *find(seq);
	if (h != NULL && h->closed)
		return refuse_closed(h, "snd_seq_connect_from");
	unlock_handles();
	err = alsa.connect_from(seq, myport, src_client, src_port);
	if (err >= 0) {
		lock_handles();
		h = *find(seq);
		if (h != NULL && !h->closed)
			h->receiving = true;
		unlock_handles();
	}
	return err;
}

int snd_seq_event_input(snd_seq_t *seq, snd_seq_event_t **ev)
{
	struct handle *h;
	int saved_errno;
	int fd = -1;
	int client;
	int err;

	guard_ensure_init();
	lock_handles();
	h = *find(seq);
	if (h == NULL) {
		unlock_handles();
		return alsa.event_input(seq, ev);
	}
	if (h->closed) {
		*ev = NULL;
		return refuse_closed(h, "snd_seq_event_input");
	}
	/* receiving from here on, so h stays allocated after this call */
	h->receiving = true;
	h->reading++;
	unlock_handles();

	err = alsa.event_input(seq, ev);
	saved_errno = errno;

	lock_handles();
	h->reading--;
	if (h->closed && h->reading == 0) {
		fd = h->fd;
		h->fd = -1;
	}
	client = h->client;
	unlock_handles();
	if (fd >= 0)
		end_connection(client, fd);
	errno = saved_errno;
	return err;
}

int snd_seq_close(snd_seq_t *seq)
{
	struct handle **link;
	struct handle *h;
	int fd = -1;
	int client;

	guard_ensure_init();
	lock_handles();
	link = find(seq);
	h = *link;
	if (h == NULL) {
		unlock_handles();
		return alsa.close(seq);
	}
	if (h->closed)
		return refuse_closed(h, "snd_seq_close");
	if (!h->receiving) {
		/* unlinked before alsa-lib frees it, so a new handle at the same address is tracked afresh */
		*link = h->next;
		unlock_handles();
		free(h);
		return alsa.close(seq);
	}
	h->closed = true;
	if (h->reading == 0) {
		fd = h->fd;
		h->fd = -1;
	}
	client = h->client;
	unlock_handles();
	/* otherwise the snd_seq_event_input() in progress ends the connection when it returns */
	return fd >= 0 ? end_connection(client, fd) : 0;
}
