/*
 * Control protocol between libseqemu.so and seqd.
 *
 * libseqemu.so is preloaded into a process that uses alsa-lib (MuseScore).
 * When that process opens /dev/snd/seq, the library connects to seqd's
 * control socket and hands back one end of a socket pair as the "device"
 * descriptor; seqd holds the other end and writes kernel-format sequencer
 * events into it. Every ioctl() and write() on the descriptor becomes one
 * request on the control connection and waits for one reply. close() sends
 * CLOSE and waits, so the sequencer client is gone when close() returns, as
 * it is with the kernel device.
 *
 * Both sides include this header; nothing about the protocol is defined
 * anywhere else. All messages are SOCK_SEQPACKET packets:
 *
 *   request: struct seqemu_request, then `length` payload bytes
 *   reply:   struct seqemu_reply,   then `length` payload bytes
 *
 * OPEN    arg = SEQEMU_OPEN_* bits; carries seqd's end of the event socket
 *         as one SCM_RIGHTS descriptor; no payload. Reply: result = client
 *         number, or -1 with error (ENOMEM: no free client number, as the
 *         kernel answers).
 * IOCTL   arg = request number (the kernel's 32-bit cmd); payload = the
 *         _IOC_SIZE(cmd) argument bytes when _IOC_DIR(cmd) has _IOC_WRITE
 *         and the caller's argument pointer was readable. When it was not
 *         (NULL), flags has SEQEMU_IOCTL_ARG_UNREADABLE and there is no
 *         payload, so seqd can answer ENOTTY or EFAULT exactly as the kernel
 *         would. Reply: result and error as ioctl() returns them; on success
 *         and _IOC_READ, exactly _IOC_SIZE(cmd) bytes to copy back.
 * WRITE   arg = byte count passed to write() (saturated at UINT32_MAX); no
 *         payload. Reply: -1 with an error (seqd does not accept events).
 * CLOSE   no arg, no payload. Reply: result 0; seqd then closes the
 *         connection.
 */
#ifndef SEQEMU_PROTO_H
#define SEQEMU_PROTO_H

#include <assert.h>
#include <stdint.h>
#include <sys/ioctl.h>

/* The device path the library takes over; every other path goes to libc. */
#define SEQEMU_DEVICE_PATH "/dev/snd/seq"

/* Environment variable naming seqd's directory (absolute path). */
#define SEQEMU_DIR_ENV "MSW_SEQEMU_DIR"

/* Socket names inside that directory. */
#define SEQEMU_CONTROL_SOCKET_NAME "control.sock"
#define SEQEMU_FEEDER_SOCKET_NAME "feeder.sock"

/*
 * sizeof(struct snd_seq_event), the record read() returns. Each event is one
 * packet on the event socket. libseqemu.c, seqd and the tests static_assert
 * this against the UAPI or alsa-lib definition they compile with.
 */
#define SEQEMU_EVENT_SIZE 28u

#define SEQEMU_PROTO_MAGIC 0x53514d55u /* "SQMU" */
#define SEQEMU_PROTO_VERSION 1u

/*
 * How long the library waits for seqd to accept a request and answer it.
 * seqd answers from a single poll() loop without blocking, so a reply that
 * takes this long means seqd is stuck or gone; the library then fails the
 * call with ENODEV and treats the descriptor as unusable.
 */
#define SEQEMU_REPLY_TIMEOUT_MS 2000

/* Largest ioctl argument the _IOC encoding can describe (14-bit size). */
#define SEQEMU_IOCTL_MAX_SIZE ((1u << _IOC_SIZEBITS) - 1u)

enum seqemu_op {
	SEQEMU_OP_OPEN = 1,
	SEQEMU_OP_IOCTL = 2,
	SEQEMU_OP_WRITE = 3,
	SEQEMU_OP_CLOSE = 4,
};

/*
 * OPEN directions, derived from the open() access mode the way the kernel
 * derives SNDRV_SEQ_LFLG_INPUT/OUTPUT from FMODE_READ/FMODE_WRITE.
 */
#define SEQEMU_OPEN_INPUT 1u
#define SEQEMU_OPEN_OUTPUT 2u

/* IOCTL flag: the argument pointer was NULL, so no payload follows. */
#define SEQEMU_IOCTL_ARG_UNREADABLE 1u

struct seqemu_request {
	uint32_t magic;   /* SEQEMU_PROTO_MAGIC */
	uint32_t version; /* SEQEMU_PROTO_VERSION */
	uint32_t op;      /* enum seqemu_op */
	uint32_t arg;     /* per op, see above */
	uint32_t flags;   /* IOCTL: SEQEMU_IOCTL_ARG_UNREADABLE; otherwise 0 */
	uint32_t length;  /* payload bytes after this header */
};

struct seqemu_reply {
	uint32_t magic;   /* SEQEMU_PROTO_MAGIC */
	uint32_t version; /* SEQEMU_PROTO_VERSION */
	int32_t result;   /* >= 0 on success, -1 on failure */
	int32_t error;    /* errno value when result is -1, otherwise 0 */
	uint32_t length;  /* payload bytes after this header */
};

static_assert(sizeof(struct seqemu_request) == 24, "seqemu_request must have no padding");
static_assert(sizeof(struct seqemu_reply) == 20, "seqemu_reply must have no padding");

#define SEQEMU_REQUEST_MAX (sizeof(struct seqemu_request) + SEQEMU_IOCTL_MAX_SIZE)
#define SEQEMU_REPLY_MAX (sizeof(struct seqemu_reply) + SEQEMU_IOCTL_MAX_SIZE)

/* Argument bytes the kernel copies in before running an ioctl handler. */
static inline uint32_t seqemu_ioctl_in_size(uint32_t cmd)
{
	return (_IOC_DIR(cmd) & _IOC_WRITE) ? (uint32_t)_IOC_SIZE(cmd) : 0u;
}

/* Argument bytes the kernel copies back after a handler succeeds. */
static inline uint32_t seqemu_ioctl_out_size(uint32_t cmd)
{
	return (_IOC_DIR(cmd) & _IOC_READ) ? (uint32_t)_IOC_SIZE(cmd) : 0u;
}

#endif /* SEQEMU_PROTO_H */
