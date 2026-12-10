/*
 * The feeder protocol: how MIDI gets into the Browser MIDI client.
 *
 * A feeder connects to <directory>/feeder.sock (SOCK_SEQPACKET) and sends
 * one MIDI 1.0 channel voice message per packet: a status byte 0x80-0xEF
 * followed by exactly the data bytes that status takes (two, or one for
 * program change and channel pressure), each below 0x80. Running status,
 * system messages, several messages in one packet and empty packets are
 * refused: seqd logs why, with the packet's bytes, and closes the
 * connection. More than 1000 messages per second (beyond a one-second burst)
 * also closes it.
 *
 * Each message becomes the event the kernel's and alsa-lib's MIDI encoders
 * produce for it (linux sound/core/seq/seq_midi_event.c, alsa-lib
 * src/seq/seq_midi_event.c), sent from Browser MIDI port 0 to its
 * subscribers. Note on with velocity 0 stays a note on, as both encoders
 * leave it.
 *
 * When a connection closes for any reason, the notes it left sounding are
 * released (note off, velocity 64) and its held sustain pedals lifted
 * (controller 64, value 0), so a vanished browser tab cannot leave notes
 * hanging in MuseScore.
 */
#define _GNU_SOURCE

#include <errno.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#include "seqd.h"

#define FEEDER_RATE_PER_SECOND 1000
#define NS_PER_SECOND 1000000000LL
/* Token bucket in nanoseconds of credit: a message costs 1 ms, the bucket holds 1 s. */
#define FEEDER_COST_NS (NS_PER_SECOND / FEEDER_RATE_PER_SECOND)
#define FEEDER_BUCKET_NS NS_PER_SECOND
/* Packets handled per wake-up, so one feeder cannot starve the others. */
#define FEEDER_PACKETS_PER_WAKE 64
/* Bytes kept from a packet; longer packets are refused by their length. */
#define FEEDER_PACKET_BUF 16

#define MIDI_CHANNELS 16
#define CC_SUSTAIN 64
#define RELEASE_VELOCITY 64

struct seqd_feeder {
	int fd;
	unsigned int id;
	pid_t pid;
	long long credit_ns;
	long long last_ns;
	unsigned long long messages; /* accepted */
	uint64_t held[MIDI_CHANNELS][2]; /* sounding notes, one bit per note number */
	uint16_t sustain;                /* channels whose sustain pedal is down */
	char reason[256];                /* why the connection is to be closed */
};

static long long now_ns(void)
{
	struct timespec ts;

	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (long long)ts.tv_sec * NS_PER_SECOND + ts.tv_nsec;
}

struct seqd_feeder *seqd_feeder_new(int fd, pid_t pid, unsigned int id)
{
	struct seqd_feeder *f = calloc(1, sizeof *f);

	if (f == NULL)
		return NULL;
	f->fd = fd;
	f->id = id;
	f->pid = pid;
	f->credit_ns = FEEDER_BUCKET_NS;
	f->last_ns = now_ns();
	seqd_log("feeder %u (pid %d) connected", id, (int)pid);
	return f;
}

int seqd_feeder_fd(const struct seqd_feeder *feeder)
{
	return feeder->fd;
}

/* ------------------------------------------------------------------ */
/* encoding                                                            */

/* Bytes a channel voice message takes, status included. */
static size_t message_length(unsigned char status)
{
	switch (status & 0xf0) {
	case 0xc0: /* program change */
	case 0xd0: /* channel pressure */
		return 2;
	default:
		return 3;
	}
}

static const char *message_name(unsigned char status)
{
	switch (status & 0xf0) {
	case 0x80: return "note off";
	case 0x90: return "note on";
	case 0xa0: return "polyphonic key pressure";
	case 0xb0: return "control change";
	case 0xc0: return "program change";
	case 0xd0: return "channel pressure";
	default: return "pitch bend";
	}
}

/*
 * The encoders' status_event table and its encode functions:
 * note_event, one_param_ctrl_event, pitchbend_ctrl_event and
 * two_param_ctrl_event.
 */
static void dispatch_message(const unsigned char *m)
{
	struct snd_seq_event ev;
	const unsigned char channel = m[0] & 0x0f;

	memset(&ev, 0, sizeof ev);
	ev.flags = SNDRV_SEQ_EVENT_LENGTH_FIXED;
	switch (m[0] & 0xf0) {
	case 0x80:
	case 0x90:
	case 0xa0:
		ev.type = (m[0] & 0xf0) == 0x80 ? SNDRV_SEQ_EVENT_NOTEOFF
			: (m[0] & 0xf0) == 0x90 ? SNDRV_SEQ_EVENT_NOTEON
			: SNDRV_SEQ_EVENT_KEYPRESS;
		ev.data.note.channel = channel;
		ev.data.note.note = m[1];
		ev.data.note.velocity = m[2];
		break;
	case 0xb0:
		ev.type = SNDRV_SEQ_EVENT_CONTROLLER;
		ev.data.control.channel = channel;
		ev.data.control.param = m[1];
		ev.data.control.value = m[2];
		break;
	case 0xc0:
	case 0xd0:
		ev.type = (m[0] & 0xf0) == 0xc0 ? SNDRV_SEQ_EVENT_PGMCHANGE : SNDRV_SEQ_EVENT_CHANPRESS;
		ev.data.control.channel = channel;
		ev.data.control.value = m[1];
		break;
	default: /* 0xe0 */
		ev.type = SNDRV_SEQ_EVENT_PITCHBEND;
		ev.data.control.channel = channel;
		ev.data.control.value = (int)m[2] * 128 + (int)m[1] - 8192;
		break;
	}
	seqd_browser_midi_dispatch(&ev);
}

/* Remembers what the message leaves sounding, for the release on close. */
static void track(struct seqd_feeder *f, const unsigned char *m)
{
	const unsigned int channel = m[0] & 0x0f;

	switch (m[0] & 0xf0) {
	case 0x80:
	case 0x90: {
		uint64_t *word = &f->held[channel][m[1] / 64];
		const uint64_t bit = (uint64_t)1 << (m[1] % 64);

		if ((m[0] & 0xf0) == 0x90 && m[2] > 0)
			*word |= bit;
		else
			*word &= ~bit;
		break;
	}
	case 0xb0:
		if (m[1] == CC_SUSTAIN) {
			if (m[2] >= 64)
				f->sustain |= (uint16_t)(1u << channel);
			else
				f->sustain &= (uint16_t)~(1u << channel);
		}
		break;
	default:
		break;
	}
}

/* ------------------------------------------------------------------ */
/* receiving                                                           */

static void hex_dump(char *out, size_t size, const unsigned char *bytes, size_t kept, size_t total)
{
	size_t len = 0;

	out[0] = '\0';
	for (size_t i = 0; i < kept && len < size; i++) {
		int n = snprintf(out + len, size - len, i == 0 ? "%02x" : " %02x", bytes[i]);

		if (n < 0)
			return;
		len += (size_t)n;
	}
	if (total > kept && len < size)
		snprintf(out + len, size - len, " ...");
}

/* Sets f->reason; the arguments describe the offending packet. */
static void refuse(struct seqd_feeder *f, const unsigned char *packet, size_t kept, size_t total,
		   const char *fmt, ...) __attribute__((format(printf, 5, 6)));
static void refuse(struct seqd_feeder *f, const unsigned char *packet, size_t kept, size_t total,
		   const char *fmt, ...)
{
	char what[160];
	char bytes[FEEDER_PACKET_BUF * 3 + 8];
	va_list ap;

	va_start(ap, fmt);
	if (vsnprintf(what, sizeof what, fmt, ap) < 0)
		what[0] = '\0';
	va_end(ap);
	hex_dump(bytes, sizeof bytes, packet, kept, total);
	if (snprintf(f->reason, sizeof f->reason, "%s (packet: %s)", what, bytes) < 0)
		f->reason[0] = '\0';
}

/* Returns false after setting f->reason when the packet is not acceptable. */
static bool validate(struct seqd_feeder *f, const unsigned char *p, size_t total)
{
	const size_t kept = total < FEEDER_PACKET_BUF ? total : FEEDER_PACKET_BUF;
	size_t need;

	if (total > 3) {
		refuse(f, p, kept, total,
		       "packet of %zu bytes: a packet holds one MIDI channel message of 2 or 3 bytes", total);
		return false;
	}
	if (p[0] < 0x80) {
		refuse(f, p, kept, total,
		       "byte 0 is 0x%02x, which is not a status byte (running status is not accepted)", p[0]);
		return false;
	}
	if (p[0] >= 0xf0) {
		refuse(f, p, kept, total,
		       "status 0x%02x is a system message; only channel voice messages (status 0x80-0xef) are accepted",
		       p[0]);
		return false;
	}
	need = message_length(p[0]);
	if (total != need) {
		refuse(f, p, kept, total, "%s (status 0x%02x) needs %zu bytes, the packet has %zu",
		       message_name(p[0]), p[0], need, total);
		return false;
	}
	for (size_t i = 1; i < need; i++) {
		if (p[i] >= 0x80) {
			refuse(f, p, kept, total, "data byte %zu is 0x%02x; data bytes must be below 0x80", i, p[i]);
			return false;
		}
	}
	return true;
}

/* Token bucket: false when the message would exceed the rate. */
static bool within_rate(struct seqd_feeder *f)
{
	const long long now = now_ns();
	const long long elapsed = now - f->last_ns;

	f->last_ns = now;
	if (elapsed >= FEEDER_BUCKET_NS - f->credit_ns)
		f->credit_ns = FEEDER_BUCKET_NS;
	else
		f->credit_ns += elapsed;
	if (f->credit_ns < FEEDER_COST_NS)
		return false;
	f->credit_ns -= FEEDER_COST_NS;
	return true;
}

bool seqd_feeder_readable(struct seqd_feeder *f)
{
	for (int i = 0; i < FEEDER_PACKETS_PER_WAKE; i++) {
		unsigned char p[FEEDER_PACKET_BUF];
		ssize_t n = recv(f->fd, p, sizeof p, MSG_DONTWAIT | MSG_TRUNC);

		if (n < 0) {
			if (errno == EINTR) {
				i--;
				continue;
			}
			if (errno == EAGAIN || errno == EWOULDBLOCK)
				return true;
			snprintf(f->reason, sizeof f->reason, "receiving failed: %s", strerror(errno));
			return false;
		}
		if (n == 0) {
			snprintf(f->reason, sizeof f->reason,
				 "closed by the feeder (end of stream, or an empty packet)");
			return false;
		}
		if (!within_rate(f)) {
			snprintf(f->reason, sizeof f->reason,
				 "more than %d messages per second (beyond a burst of %d)", FEEDER_RATE_PER_SECOND,
				 FEEDER_RATE_PER_SECOND);
			return false;
		}
		if (!validate(f, p, (size_t)n))
			return false;
		dispatch_message(p);
		track(f, p);
		f->messages++;
	}
	return true;
}

void seqd_feeder_close(struct seqd_feeder *f, const char *reason)
{
	unsigned int notes = 0;
	unsigned int pedals = 0;

	for (unsigned int channel = 0; channel < MIDI_CHANNELS; channel++) {
		for (unsigned int note = 0; note < 128; note++) {
			if ((f->held[channel][note / 64] & ((uint64_t)1 << (note % 64))) != 0) {
				const unsigned char off[3] = {
					(unsigned char)(0x80 | channel), (unsigned char)note, RELEASE_VELOCITY
				};

				dispatch_message(off);
				notes++;
			}
		}
	}
	for (unsigned int channel = 0; channel < MIDI_CHANNELS; channel++) {
		if ((f->sustain & (1u << channel)) != 0) {
			const unsigned char up[3] = { (unsigned char)(0xb0 | channel), CC_SUSTAIN, 0 };

			dispatch_message(up);
			pedals++;
		}
	}
	close(f->fd);
	seqd_log("feeder %u (pid %d) closed after %llu messages: %s; released %u held notes and the sustain pedal on %u channels",
		 f->id, (int)f->pid, f->messages, reason != NULL ? reason : f->reason, notes, pedals);
	free(f);
}
