/*
 * Declarations shared by seqd's modules:
 *   seqd_main.c    sockets, the poll() loop, control requests, logging
 *   seqd_kernel.c  the emulated sequencer core (clients, ports,
 *                  subscriptions, ioctls, event delivery)
 *   seqd_feeder.c  the feeder protocol (MIDI 1.0 messages in, events out)
 */
#ifndef SEQD_H
#define SEQD_H

#include <stdbool.h>
#include <stdint.h>
#include <sys/ioctl.h>
#include <sys/types.h>

#include <sound/asequencer.h>

#include "seqemu_proto.h"

/*
 * Limits of the kernel sequencer, linux include/sound/seq_kernel.h and
 * sound/core/seq/seq_clientmgr.c (v6.12). They are kernel-internal, so the
 * UAPI header does not export them.
 */
#define SEQD_MAX_CLIENTS 192           /* SNDRV_SEQ_MAX_CLIENTS */
#define SEQD_DYNAMIC_CLIENTS_BEGIN 128 /* SNDRV_SEQ_DYNAMIC_CLIENTS_BEGIN */
#define SEQD_MAX_PORTS 254             /* SNDRV_SEQ_MAX_PORTS */

/*
 * The sequencer protocol version seqd reports through
 * SNDRV_SEQ_IOCTL_PVERSION: 1.0.2, the last version before UMP (MIDI 2.0)
 * support. alsa-lib then never issues SNDRV_SEQ_IOCTL_USER_PVERSION, keeps
 * every client a legacy MIDI 1.0 client and refuses UMP requests itself.
 */
#define SEQD_PROTOCOL_VERSION SNDRV_PROTOCOL_VERSION(1, 0, 2)

/* "[seqd] " + message + newline on stderr, as one write(). */
void seqd_log(const char *fmt, ...) __attribute__((format(printf, 1, 2)));

/* Counters reported in the exit line; the tests check them. */
struct seqd_counters {
	unsigned long long unimplemented_ioctls; /* in the kernel's table, not in seqd's */
	unsigned long long unknown_ioctls;       /* not sequencer ioctls at all */
	unsigned long long refused_writes;
	unsigned long long dropped_events;       /* a reader's queue was full */
};
extern struct seqd_counters seqd_counters;

/* ------------------------------------------------------------------ */
/* emulated sequencer core (seqd_kernel.c)                             */

struct seqd_client;

/*
 * Creates the System client (0) with its Timer and Announce ports and the
 * Browser MIDI client with the given number. Returns false after logging
 * why on failure.
 */
bool seqd_kernel_init(int browser_midi_client);

/* Number of the Browser MIDI client. */
int seqd_browser_midi_client(void);

/*
 * A process opened the device: creates a user client. mode is
 * SEQEMU_OPEN_INPUT and/or SEQEMU_OPEN_OUTPUT; data_fd is seqd's end of the
 * event socket and belongs to the client from now on. Returns NULL with
 * *error set (ENOMEM: no free client number) and data_fd untouched.
 */
struct seqd_client *seqd_client_open(uint32_t mode, pid_t pid, int data_fd, int *error);

/* The device was closed: destroys the client (snd_seq_release()). */
void seqd_client_close(struct seqd_client *client);

int seqd_client_number(const struct seqd_client *client);
const char *seqd_client_name(const struct seqd_client *client);

/* seqd's end of the event socket while it should be polled, otherwise -1. */
int seqd_client_poll_fd(const struct seqd_client *client);

/* The event socket became readable or hung up (see seqd_kernel.c). */
void seqd_client_event_socket_ready(struct seqd_client *client, short revents);

struct seqd_ioctl_outcome {
	int32_t result;   /* ioctl() return value, or -1 */
	int32_t error;    /* errno when result is -1 */
	uint32_t out_len; /* bytes in out to copy back */
};

/*
 * Runs one ioctl the way snd_seq_ioctl() does. in holds in_len =
 * seqemu_ioctl_in_size(cmd) bytes unless arg_unreadable; out has room for
 * SEQEMU_IOCTL_MAX_SIZE bytes.
 */
void seqd_client_ioctl(struct seqd_client *client, uint32_t cmd, bool arg_unreadable,
		       const unsigned char *in, uint32_t in_len, unsigned char *out,
		       struct seqd_ioctl_outcome *outcome);

/* write() on the device: logs, counts and returns the errno to report. */
int seqd_client_write(struct seqd_client *client, uint32_t count);

/*
 * Sends a fixed-length event from the Browser MIDI port to its subscribers
 * the way a kernel client dispatches it. The caller fills type, flags and
 * data; addresses, queue and time are set here.
 */
void seqd_browser_midi_dispatch(struct snd_seq_event *event);

/* ------------------------------------------------------------------ */
/* feeder protocol (seqd_feeder.c)                                     */

struct seqd_feeder;

struct seqd_feeder *seqd_feeder_new(int fd, pid_t pid, unsigned int id);
int seqd_feeder_fd(const struct seqd_feeder *feeder);

/*
 * Handles a readable (or hung-up) connection. Returns false when the
 * connection must be closed; the reason is kept for seqd_feeder_close().
 */
bool seqd_feeder_readable(struct seqd_feeder *feeder);

/*
 * Releases the connection's held notes and sustain pedals, closes it, logs
 * one line with the reason (the stored one, or `reason` when not NULL) and
 * frees it.
 */
void seqd_feeder_close(struct seqd_feeder *feeder, const char *reason);

#endif /* SEQD_H */
