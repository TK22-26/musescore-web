/*
 * libseqemu.so: makes /dev/snd/seq a client of seqd.
 *
 * Preloaded (LD_PRELOAD) into the process that uses alsa-lib. Opening
 * exactly "/dev/snd/seq" connects to seqd's control socket in
 * $MSW_SEQEMU_DIR and returns one end of a SOCK_SEQPACKET socket pair as
 * the device descriptor; seqd holds the other end and writes one kernel
 * read-format struct snd_seq_event per packet into it. Every ioctl() and
 * write() on that descriptor is forwarded to seqd (seqemu_proto.h) and
 * answered exactly as seqd answers. read() returns whole events the way
 * the kernel's snd_seq_read() does, and poll()/select() work on the socket
 * unchanged.
 *
 * This library holds no sequencer logic: it does not know what any ioctl
 * means. It emulates the file layer the kernel's VFS puts in front of the
 * driver (access mode, descriptor flags, read() of whole records) and passes
 * everything else to seqd. Every other path and descriptor goes straight to
 * the C library, found with dlsym(RTLD_NEXT).
 *
 * The descriptor never reports end of file: the library keeps its own
 * reference ("keeper") to seqd's end of the event socket for as long as the
 * device is open. alsa-lib's snd_seq_event_input() returns a stale event
 * when read() returns 0, so a vanished seqd must look like a device that
 * has no events, not like end of file.
 *
 * This file is the layer under alsa-lib. The library's other layer,
 * libseqemu_guard.c, sits above alsa-lib: it keeps a closed input handle
 * safe for MuseScore's MIDI input thread, which reads its handle after
 * closing it.
 */
#define _GNU_SOURCE
/* This file defines open() and friends; the fortify inline wrappers would clash. */
#undef _FORTIFY_SOURCE

#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <pthread.h>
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
#include <sys/types.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

#include <sound/asequencer.h>

#include "libseqemu.h"
#include "seqemu_proto.h"

static_assert(sizeof(struct snd_seq_event) == SEQEMU_EVENT_SIZE,
	      "SEQEMU_EVENT_SIZE must equal the kernel UAPI struct snd_seq_event");

/* Emulated sequencer descriptors one process can hold at the same time. */
#define SEQEMU_MAX_DEVICES 64

#define SAY_PREFIX "libseqemu: "

/* The _FORTIFY_SOURCE entry points; glibc declares them only for fortified builds. */
int __open_2(const char *path, int flags);
int __open64_2(const char *path, int flags);
int __openat_2(int dirfd, const char *path, int flags);
int __openat64_2(int dirfd, const char *path, int flags);

typedef int (*open_fn)(const char *, int, ...);
typedef int (*openat_fn)(int, const char *, int, ...);
typedef int (*open2_fn)(const char *, int);
typedef int (*openat2_fn)(int, const char *, int);
typedef int (*ioctl_fn)(int, unsigned long, ...);
typedef int (*close_fn)(int);
typedef ssize_t (*read_fn)(int, void *, size_t);
typedef ssize_t (*write_fn)(int, const void *, size_t);
typedef int (*dup_fn)(int);
typedef int (*dup2_fn)(int, int);
typedef int (*dup3_fn)(int, int, int);
typedef int (*fcntl_fn)(int, int, ...);

/* The C library's implementations, resolved once in init(). */
static struct {
	open_fn open, open64;
	openat_fn openat, openat64;
	open2_fn open_2, open64_2;
	openat2_fn openat_2, openat64_2;
	ioctl_fn ioctl;
	close_fn close;
	read_fn read;
	write_fn write;
	dup_fn dup;
	dup2_fn dup2;
	dup3_fn dup3;
	fcntl_fn fcntl, fcntl64;
} real;

/*
 * Which open file a descriptor number refers to. A descriptor closed behind
 * the library's back (close_range(), closefrom(), a raw syscall) can be
 * reused for another file; the library acts on its own descriptors only
 * while they still refer to the sockets it created.
 */
struct file_id {
	dev_t dev;
	ino_t ino;
};

struct device {
	/* Serialises control transactions and close() on this device. */
	pthread_mutex_t lock;
	/* The descriptor handed to the caller, or -1. Published last on open. */
	atomic_int fd;
	/* Slot taken (possibly still being set up or torn down). */
	atomic_bool reserved;
	int ctl;      /* control connection to seqd */
	int keeper;   /* our reference to seqd's end of the event socket */
	int accmode;  /* O_RDONLY, O_WRONLY or O_RDWR from open() */
	int client;   /* sequencer client number seqd assigned, for messages */
	struct file_id fd_id;
	struct file_id ctl_id;
	struct file_id keeper_id;
	bool broken;  /* the control connection failed */
	bool inherited;          /* slot copied into a child by fork() */
	bool inherited_reported; /* the child was told once */
	unsigned char *buf;      /* SEQEMU_REPLY_MAX bytes for replies */
};

static struct device devices[SEQEMU_MAX_DEVICES];
static atomic_int devices_open;       /* published descriptors */
static atomic_int devices_high_water; /* slots [0, n) have ever been used */

static pthread_once_t init_once = PTHREAD_ONCE_INIT;

static pthread_mutex_t report_lock = PTHREAD_MUTEX_INITIALIZER;
static char unavailable_reason[384]; /* last "seqd unreachable" reason printed */

/* ------------------------------------------------------------------ */
/* messages                                                            */

static void emit(const char *text, size_t len)
{
	write_fn w = real.write;

	if (w == NULL) {
		/* only when the C library's write() itself could not be resolved */
		dprintf(STDERR_FILENO, "%.*s", (int)len, text);
		return;
	}
	while (len > 0) {
		ssize_t n = w(STDERR_FILENO, text, len);
		if (n < 0) {
			if (errno == EINTR)
				continue;
			return;
		}
		text += n;
		len -= (size_t)n;
	}
}

void say(const char *fmt, ...)
{
	char line[640];
	const size_t prefix = sizeof SAY_PREFIX - 1;
	const size_t room = sizeof line - prefix - 1; /* keeps one byte for '\n' */
	int saved_errno = errno;
	size_t len = prefix;
	va_list ap;
	int n;

	memcpy(line, SAY_PREFIX, prefix);
	va_start(ap, fmt);
	n = vsnprintf(line + prefix, room, fmt, ap);
	va_end(ap);
	if (n > 0)
		len += (size_t)n < room ? (size_t)n : room - 1;
	line[len++] = '\n';
	emit(line, len);
	errno = saved_errno;
}

/* ------------------------------------------------------------------ */
/* setup                                                               */

void *resolve(const char *owner, const char *name)
{
	void *sym;

	dlerror();
	sym = dlsym(RTLD_NEXT, name);
	if (sym == NULL) {
		const char *why = dlerror();
		say("cannot find %s %s(): %s; libseqemu.so cannot work in this process",
		    owner, name, why != NULL ? why : "no such symbol");
		abort();
	}
	return sym;
}

static void atfork_prepare(void)
{
	for (int i = 0; i < SEQEMU_MAX_DEVICES; i++)
		pthread_mutex_lock(&devices[i].lock);
	pthread_mutex_lock(&report_lock);
}

static void atfork_parent(void)
{
	pthread_mutex_unlock(&report_lock);
	for (int i = SEQEMU_MAX_DEVICES - 1; i >= 0; i--)
		pthread_mutex_unlock(&devices[i].lock);
}

/*
 * The child shares the parent's control connections, so it must not send
 * requests on them: replies would go to whichever process reads first.
 * It may read events and close its copies. A slot that a thread of the
 * parent had reserved but not yet locked has no owner in the child.
 */
static void atfork_child(void)
{
	for (int i = 0; i < SEQEMU_MAX_DEVICES; i++) {
		struct device *d = &devices[i];

		if (atomic_load_explicit(&d->fd, memory_order_relaxed) >= 0)
			d->inherited = true;
		else
			atomic_store_explicit(&d->reserved, false, memory_order_relaxed);
	}
	atfork_parent();
}

static void init(void)
{
	real.write = (write_fn)resolve("the C library's", "write");
	real.read = (read_fn)resolve("the C library's", "read");
	real.close = (close_fn)resolve("the C library's", "close");
	real.open = (open_fn)resolve("the C library's", "open");
	real.open64 = (open_fn)resolve("the C library's", "open64");
	real.openat = (openat_fn)resolve("the C library's", "openat");
	real.openat64 = (openat_fn)resolve("the C library's", "openat64");
	real.open_2 = (open2_fn)resolve("the C library's", "__open_2");
	real.open64_2 = (open2_fn)resolve("the C library's", "__open64_2");
	real.openat_2 = (openat2_fn)resolve("the C library's", "__openat_2");
	real.openat64_2 = (openat2_fn)resolve("the C library's", "__openat64_2");
	real.ioctl = (ioctl_fn)resolve("the C library's", "ioctl");
	real.dup = (dup_fn)resolve("the C library's", "dup");
	real.dup2 = (dup2_fn)resolve("the C library's", "dup2");
	real.dup3 = (dup3_fn)resolve("the C library's", "dup3");
	real.fcntl = (fcntl_fn)resolve("the C library's", "fcntl");
	real.fcntl64 = (fcntl_fn)resolve("the C library's", "fcntl64");

	for (int i = 0; i < SEQEMU_MAX_DEVICES; i++) {
		struct device *d = &devices[i];

		if (pthread_mutex_init(&d->lock, NULL) != 0) {
			say("pthread_mutex_init() failed; libseqemu.so cannot work in this process");
			abort();
		}
		atomic_init(&d->fd, -1);
		atomic_init(&d->reserved, false);
		d->ctl = -1;
		d->keeper = -1;
	}
	if (pthread_atfork(atfork_prepare, atfork_parent, atfork_child) != 0) {
		say("pthread_atfork() failed; libseqemu.so cannot work in this process");
		abort();
	}
}

static void ensure_init(void)
{
	if (pthread_once(&init_once, init) != 0)
		abort();
}

/* ------------------------------------------------------------------ */
/* device table                                                        */

static struct device *lookup(int fd)
{
	int n;

	if (fd < 0 || atomic_load_explicit(&devices_open, memory_order_acquire) == 0)
		return NULL;
	n = atomic_load_explicit(&devices_high_water, memory_order_acquire);
	for (int i = 0; i < n; i++)
		if (atomic_load_explicit(&devices[i].fd, memory_order_acquire) == fd)
			return &devices[i];
	return NULL;
}

static bool get_file_id(int fd, struct file_id *id)
{
	struct stat st;

	if (fstat(fd, &st) != 0)
		return false;
	id->dev = st.st_dev;
	id->ino = st.st_ino;
	return true;
}

static bool is_file(int fd, const struct file_id *id)
{
	struct file_id now;

	return get_file_id(fd, &now) && now.dev == id->dev && now.ino == id->ino;
}

static bool same_file(const struct device *d, int fd)
{
	return is_file(fd, &d->fd_id);
}

/* Closes one of the library's own descriptors unless its number now belongs to another file. */
static void close_own(const struct device *d, int own, const struct file_id *id, const char *what)
{
	if (is_file(own, id))
		real.close(own);
	else
		say("the %s of sequencer client %d (descriptor %d) was closed without close(); leaving that descriptor number alone",
		    what, d->client, own);
}

static struct device *reserve_device(void)
{
	for (int i = 0; i < SEQEMU_MAX_DEVICES; i++) {
		bool expected = false;

		if (atomic_compare_exchange_strong(&devices[i].reserved, &expected, true)) {
			int seen = atomic_load(&devices_high_water);

			while (seen < i + 1 &&
			       !atomic_compare_exchange_weak(&devices_high_water, &seen, i + 1))
				continue;
			return &devices[i];
		}
	}
	return NULL;
}

static int request_close(struct device *d, int fd);

/*
 * Releases a published device. Called with d->lock held. With close_fd, the
 * descriptor is still ours: seqd is asked to destroy the client first (so it
 * is gone when close() returns, as with the kernel), then the descriptor is
 * closed and close()'s result returned. Without it, the descriptor number
 * already belongs to another file and is left alone; closing the control
 * connection makes seqd destroy the client.
 */
static int release_locked(struct device *d, int fd, bool close_fd)
{
	int result = 0;
	int saved_errno;

	if (close_fd && !d->inherited && !d->broken)
		request_close(d, fd);
	atomic_store_explicit(&d->fd, -1, memory_order_release);
	atomic_fetch_sub_explicit(&devices_open, 1, memory_order_acq_rel);
	close_own(d, d->ctl, &d->ctl_id, "control connection");
	close_own(d, d->keeper, &d->keeper_id, "event socket reference");
	if (close_fd)
		result = real.close(fd);
	saved_errno = errno;
	d->ctl = -1;
	d->keeper = -1;
	free(d->buf);
	d->buf = NULL;
	d->broken = false;
	d->inherited = false;
	d->inherited_reported = false;
	atomic_store_explicit(&d->reserved, false, memory_order_release);
	errno = saved_errno;
	return result;
}

/*
 * Locks d if it still holds fd and fd still refers to the socket handed
 * out. A descriptor closed behind the library's back (close_range(),
 * closefrom(), a raw syscall) and reused for another file releases the slot.
 */
static bool claim(struct device *d, int fd)
{
	pthread_mutex_lock(&d->lock);
	if (atomic_load_explicit(&d->fd, memory_order_relaxed) != fd) {
		pthread_mutex_unlock(&d->lock);
		return false;
	}
	if (!same_file(d, fd)) {
		say("descriptor %d (sequencer client %d) was closed without close() and now refers to another file; releasing the sequencer client",
		    fd, d->client);
		release_locked(d, fd, false);
		pthread_mutex_unlock(&d->lock);
		return false;
	}
	return true;
}

/* The device behind fd, without keeping it locked; NULL if fd is not one. */
static struct device *owned(int fd)
{
	struct device *d = lookup(fd);

	if (d == NULL)
		return NULL;
	if (same_file(d, fd))
		return d;
	if (claim(d, fd)) {
		pthread_mutex_unlock(&d->lock);
		return d;
	}
	return NULL;
}

/* ------------------------------------------------------------------ */
/* control transactions                                                */

static int64_t now_ms(void)
{
	struct timespec ts;

	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (int64_t)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

static int wait_ready(int fd, short events, int64_t deadline, char *why, size_t whylen)
{
	for (;;) {
		int64_t left = deadline - now_ms();
		struct pollfd p;
		int r;

		if (left <= 0) {
			snprintf(why, whylen, "seqd did not answer within %d ms", SEQEMU_REPLY_TIMEOUT_MS);
			return -1;
		}
		p.fd = fd;
		p.events = events;
		p.revents = 0;
		r = poll(&p, 1, (int)left);
		if (r > 0)
			return 0; /* readiness, hangup or error: the next call reports which */
		if (r < 0 && errno != EINTR) {
			snprintf(why, whylen, "poll() on the control connection failed: %s", strerror(errno));
			return -1;
		}
	}
}

/*
 * Sends one request (with pass_fd as SCM_RIGHTS when >= 0) and receives its
 * reply into buf. Returns 0 with *reply and *payload set, or -1 with a reason
 * in why when the connection failed; the reply's contents are not judged.
 */
static int transact(int ctl, unsigned char *buf, const struct seqemu_request *req,
		    const void *payload, int pass_fd, struct seqemu_reply *reply,
		    const unsigned char **reply_payload, char *why, size_t whylen)
{
	const int64_t deadline = now_ms() + SEQEMU_REPLY_TIMEOUT_MS;
	union {
		char buf[CMSG_SPACE(sizeof(int))];
		struct cmsghdr align;
	} control;
	struct iovec iov[2];
	struct msghdr msg;

	iov[0].iov_base = (void *)req;
	iov[0].iov_len = sizeof *req;
	iov[1].iov_base = (void *)payload;
	iov[1].iov_len = req->length;
	memset(&msg, 0, sizeof msg);
	msg.msg_iov = iov;
	msg.msg_iovlen = req->length > 0 ? 2 : 1;
	if (pass_fd >= 0) {
		struct cmsghdr *cm;

		memset(&control, 0, sizeof control);
		msg.msg_control = control.buf;
		msg.msg_controllen = sizeof control.buf;
		cm = CMSG_FIRSTHDR(&msg);
		cm->cmsg_level = SOL_SOCKET;
		cm->cmsg_type = SCM_RIGHTS;
		cm->cmsg_len = CMSG_LEN(sizeof(int));
		memcpy(CMSG_DATA(cm), &pass_fd, sizeof pass_fd);
	}

	for (;;) {
		ssize_t n = sendmsg(ctl, &msg, MSG_NOSIGNAL | MSG_DONTWAIT);

		if (n >= 0) {
			if ((size_t)n != sizeof *req + req->length) {
				snprintf(why, whylen, "seqd took %zd of %zu request bytes", n,
					 sizeof *req + (size_t)req->length);
				return -1;
			}
			break;
		}
		if (errno == EINTR)
			continue;
		if (errno == EAGAIN || errno == EWOULDBLOCK) {
			if (wait_ready(ctl, POLLOUT, deadline, why, whylen) != 0)
				return -1;
			continue;
		}
		snprintf(why, whylen, "sending a request to seqd failed: %s", strerror(errno));
		return -1;
	}

	for (;;) {
		struct iovec riov;
		struct msghdr rmsg;
		ssize_t n;

		riov.iov_base = buf;
		riov.iov_len = SEQEMU_REPLY_MAX;
		memset(&rmsg, 0, sizeof rmsg);
		rmsg.msg_iov = &riov;
		rmsg.msg_iovlen = 1;
		n = recvmsg(ctl, &rmsg, MSG_DONTWAIT | MSG_CMSG_CLOEXEC);
		if (n < 0) {
			if (errno == EINTR)
				continue;
			if (errno == EAGAIN || errno == EWOULDBLOCK) {
				if (wait_ready(ctl, POLLIN, deadline, why, whylen) != 0)
					return -1;
				continue;
			}
			snprintf(why, whylen, "receiving seqd's reply failed: %s", strerror(errno));
			return -1;
		}
		if (n == 0) {
			snprintf(why, whylen, "seqd closed the control connection");
			return -1;
		}
		if ((rmsg.msg_flags & (MSG_TRUNC | MSG_CTRUNC)) != 0) {
			snprintf(why, whylen, "seqd's reply was truncated or carried descriptors");
			return -1;
		}
		if ((size_t)n < sizeof *reply) {
			snprintf(why, whylen, "seqd's reply has %zd bytes, less than its header", n);
			return -1;
		}
		memcpy(reply, buf, sizeof *reply);
		if (reply->magic != SEQEMU_PROTO_MAGIC || reply->version != SEQEMU_PROTO_VERSION) {
			snprintf(why, whylen,
				 "seqd answered with magic 0x%08x protocol version %u; this libseqemu.so speaks version %u",
				 reply->magic, reply->version, SEQEMU_PROTO_VERSION);
			return -1;
		}
		if ((size_t)reply->length != (size_t)n - sizeof *reply) {
			snprintf(why, whylen, "seqd's reply announces %u payload bytes but carries %zu",
				 reply->length, (size_t)n - sizeof *reply);
			return -1;
		}
		*reply_payload = buf + sizeof *reply;
		return 0;
	}
}

static void mark_broken(struct device *d, int fd, const char *why)
{
	d->broken = true;
	say("descriptor %d (sequencer client %d): %s; every further request on it fails with ENODEV until it is closed",
	    fd, d->client, why);
}

/* Called with d->lock held. On failure marks d broken and sets errno to ENODEV. */
static int device_request(struct device *d, int fd, const struct seqemu_request *req,
			  const void *payload, struct seqemu_reply *reply,
			  const unsigned char **reply_payload)
{
	char why[256];

	if (transact(d->ctl, d->buf, req, payload, -1, reply, reply_payload, why, sizeof why) != 0) {
		mark_broken(d, fd, why);
		errno = ENODEV;
		return -1;
	}
	return 0;
}

static int inconsistent_reply(struct device *d, int fd, const char *op,
			      const struct seqemu_reply *reply)
{
	char why[160];

	snprintf(why, sizeof why, "seqd answered %s with result %d, error %d and %u payload bytes",
		 op, reply->result, reply->error, reply->length);
	mark_broken(d, fd, why);
	errno = ENODEV;
	return -1;
}

/* A failed reply must be exactly -1 with a positive errno and no payload. */
static bool valid_failure(const struct seqemu_reply *reply)
{
	return reply->result == -1 && reply->error > 0 && reply->length == 0;
}

static int device_usable(struct device *d, int fd)
{
	if (d->inherited) {
		if (!d->inherited_reported) {
			say("descriptor %d (sequencer client %d) was inherited through fork(); only the process that opened %s can make requests on it",
			    fd, d->client, SEQEMU_DEVICE_PATH);
			d->inherited_reported = true;
		}
		errno = ENOTSUP;
		return -1;
	}
	if (d->broken) {
		errno = ENODEV;
		return -1;
	}
	return 0;
}

static struct seqemu_request make_request(uint32_t op, uint32_t arg)
{
	struct seqemu_request req;

	req.magic = SEQEMU_PROTO_MAGIC;
	req.version = SEQEMU_PROTO_VERSION;
	req.op = op;
	req.arg = arg;
	req.flags = 0;
	req.length = 0;
	return req;
}

/* ------------------------------------------------------------------ */
/* device operations                                                   */

static int device_ioctl(struct device *d, int fd, uint32_t cmd, void *arg)
{
	const uint32_t in = seqemu_ioctl_in_size(cmd);
	const uint32_t out = seqemu_ioctl_out_size(cmd);
	struct seqemu_request req = make_request(SEQEMU_OP_IOCTL, cmd);
	struct seqemu_reply reply;
	const unsigned char *payload;
	const void *argument = NULL;

	if (device_usable(d, fd) != 0)
		return -1;
	if (in > 0) {
		if (arg == NULL) {
			req.flags = SEQEMU_IOCTL_ARG_UNREADABLE;
		} else {
			req.length = in;
			argument = arg;
		}
	}
	if (device_request(d, fd, &req, argument, &reply, &payload) != 0)
		return -1;
	if (reply.result < 0) {
		if (!valid_failure(&reply))
			return inconsistent_reply(d, fd, "an ioctl", &reply);
		errno = reply.error;
		return -1;
	}
	if (reply.error != 0 || reply.length != out)
		return inconsistent_reply(d, fd, "an ioctl", &reply);
	if (out > 0) {
		if (arg == NULL) {
			errno = EFAULT;
			return -1;
		}
		memcpy(arg, payload, out);
	}
	return reply.result;
}

static ssize_t device_write(struct device *d, int fd, size_t count)
{
	struct seqemu_request req =
		make_request(SEQEMU_OP_WRITE, count > UINT32_MAX ? UINT32_MAX : (uint32_t)count);
	struct seqemu_reply reply;
	const unsigned char *payload;

	/* vfs_write(): a descriptor opened without write access */
	if (d->accmode == O_RDONLY) {
		errno = EBADF;
		return -1;
	}
	if (device_usable(d, fd) != 0)
		return -1;
	if (device_request(d, fd, &req, NULL, &reply, &payload) != 0)
		return -1;
	if (!valid_failure(&reply))
		return inconsistent_reply(d, fd, "a write", &reply);
	errno = reply.error;
	return -1;
}

/* Called with d->lock held, from release_locked(). */
static int request_close(struct device *d, int fd)
{
	struct seqemu_request req = make_request(SEQEMU_OP_CLOSE, 0);
	struct seqemu_reply reply;
	const unsigned char *payload;

	if (device_request(d, fd, &req, NULL, &reply, &payload) != 0)
		return -1;
	if (reply.result != 0 || reply.error != 0 || reply.length != 0)
		return inconsistent_reply(d, fd, "close", &reply);
	return 0;
}

/*
 * snd_seq_read(): EBADF without read access (from vfs_read()), 0 when the
 * buffer cannot hold one event, otherwise as many whole events as are
 * queued and fit, waiting for the first one unless the descriptor is
 * non-blocking.
 */
static ssize_t device_read(struct device *d, int fd, void *buf, size_t count)
{
	size_t done = 0;

	if (d->accmode == O_WRONLY) {
		errno = EBADF;
		return -1;
	}
	while (count - done >= SEQEMU_EVENT_SIZE) {
		ssize_t n = recv(fd, (char *)buf + done, SEQEMU_EVENT_SIZE,
				 MSG_TRUNC | (done > 0 ? MSG_DONTWAIT : 0));

		if (n == (ssize_t)SEQEMU_EVENT_SIZE) {
			done += SEQEMU_EVENT_SIZE;
			continue;
		}
		if (n < 0)
			return done > 0 ? (ssize_t)done : -1;
		if (n == 0)
			say("descriptor %d (sequencer client %d): the event socket reached end of file, which the keeper descriptor should prevent; reporting EIO",
			    fd, d->client);
		else
			say("descriptor %d (sequencer client %d): discarded an event packet of %zd bytes (events are %u bytes); reporting EIO",
			    fd, d->client, n, SEQEMU_EVENT_SIZE);
		if (done > 0)
			return (ssize_t)done;
		errno = EIO;
		return -1;
	}
	return (ssize_t)done;
}

/* ------------------------------------------------------------------ */
/* open                                                                */

static void report_unavailable(const char *reason)
{
	pthread_mutex_lock(&report_lock);
	if (strcmp(reason, unavailable_reason) != 0) {
		size_t len = strnlen(reason, sizeof unavailable_reason - 1);

		say("%s; opening %s fails with ENODEV (repeated only when the reason changes)",
		    reason, SEQEMU_DEVICE_PATH);
		memcpy(unavailable_reason, reason, len);
		unavailable_reason[len] = '\0';
	}
	pthread_mutex_unlock(&report_lock);
}

static void report_available(const char *socket_path)
{
	pthread_mutex_lock(&report_lock);
	if (unavailable_reason[0] != '\0') {
		say("seqd at %s answers again", socket_path);
		unavailable_reason[0] = '\0';
	}
	pthread_mutex_unlock(&report_lock);
}

static int open_unavailable(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static int open_unavailable(const char *fmt, ...)
{
	char reason[384];
	va_list ap;

	va_start(ap, fmt);
	if (vsnprintf(reason, sizeof reason, fmt, ap) < 0)
		reason[0] = '\0';
	va_end(ap);
	report_unavailable(reason);
	errno = ENODEV;
	return -1;
}

static int device_open(int flags)
{
	const int supported = O_ACCMODE | O_NONBLOCK | O_CLOEXEC | O_NOCTTY | O_LARGEFILE;
	const int accmode = flags & O_ACCMODE;
	const char *dir = getenv(SEQEMU_DIR_ENV);
	struct sockaddr_un addr;
	struct seqemu_request req;
	struct seqemu_reply reply;
	const unsigned char *payload;
	struct device *d;
	char reason[384];
	char why[256];
	int ctl = -1;
	int sv[2] = { -1, -1 };
	int err = 0;
	int plen;
	bool unavailable = false;

	if (accmode == O_ACCMODE || (flags & ~supported) != 0) {
		say("open(\"%s\") with flags 0%o refused: only O_RDONLY, O_WRONLY or O_RDWR combined with O_NONBLOCK, O_CLOEXEC, O_NOCTTY and O_LARGEFILE are supported",
		    SEQEMU_DEVICE_PATH, (unsigned int)flags);
		errno = EINVAL;
		return -1;
	}
	if (dir == NULL || dir[0] == '\0')
		return open_unavailable("%s is %s, so there is no sequencer daemon (seqd) to connect to",
					SEQEMU_DIR_ENV, dir == NULL ? "not set" : "empty");
	if (dir[0] != '/')
		return open_unavailable("%s=\"%s\" is not an absolute path", SEQEMU_DIR_ENV, dir);
	memset(&addr, 0, sizeof addr);
	addr.sun_family = AF_UNIX;
	plen = snprintf(addr.sun_path, sizeof addr.sun_path, "%s/%s", dir, SEQEMU_CONTROL_SOCKET_NAME);
	if (plen < 0 || (size_t)plen >= sizeof addr.sun_path)
		return open_unavailable("the control socket path %s/%s is longer than the %zu bytes a socket address holds",
					dir, SEQEMU_CONTROL_SOCKET_NAME, sizeof addr.sun_path - 1);

	d = reserve_device();
	if (d == NULL) {
		say("cannot open %s: %d emulated sequencer descriptors are already open in this process",
		    SEQEMU_DEVICE_PATH, SEQEMU_MAX_DEVICES);
		errno = EMFILE;
		return -1;
	}
	pthread_mutex_lock(&d->lock);

	ctl = socket(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0);
	if (ctl < 0) {
		err = errno;
		snprintf(reason, sizeof reason, "cannot create a socket to reach seqd: %s", strerror(err));
		goto fail;
	}
	if (connect(ctl, (const struct sockaddr *)&addr, sizeof addr) != 0) {
		snprintf(reason, sizeof reason, "cannot reach seqd at %s: %s", addr.sun_path, strerror(errno));
		err = ENODEV;
		unavailable = true;
		goto fail;
	}
	if (socketpair(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0, sv) != 0) {
		err = errno;
		snprintf(reason, sizeof reason, "cannot create the event socket pair: %s", strerror(err));
		goto fail;
	}
	d->buf = malloc(SEQEMU_REPLY_MAX);
	if (d->buf == NULL) {
		err = ENOMEM;
		snprintf(reason, sizeof reason, "out of memory");
		goto fail;
	}

	req = make_request(SEQEMU_OP_OPEN,
			   (accmode != O_WRONLY ? SEQEMU_OPEN_INPUT : 0u) |
			   (accmode != O_RDONLY ? SEQEMU_OPEN_OUTPUT : 0u));
	if (transact(ctl, d->buf, &req, NULL, sv[1], &reply, &payload, why, sizeof why) != 0) {
		snprintf(reason, sizeof reason, "seqd at %s did not complete the open: %s", addr.sun_path, why);
		err = ENODEV;
		unavailable = true;
		goto fail;
	}
	if (reply.result < 0 && valid_failure(&reply)) {
		err = reply.error;
		snprintf(reason, sizeof reason, "seqd at %s refused to create a sequencer client: %s",
			 addr.sun_path, strerror(err));
		goto fail;
	}
	if (reply.result < 0 || reply.error != 0 || reply.length != 0) {
		err = ENODEV;
		snprintf(reason, sizeof reason,
			 "seqd at %s answered the open with result %d, error %d and %u payload bytes",
			 addr.sun_path, reply.result, reply.error, reply.length);
		goto fail;
	}

	/* descriptor flags as open() would have set them on the device */
	if ((flags & O_CLOEXEC) == 0 && real.fcntl(sv[0], F_SETFD, 0) != 0) {
		err = errno;
		snprintf(reason, sizeof reason, "cannot clear FD_CLOEXEC: %s", strerror(err));
		goto fail;
	}
	if ((flags & O_NONBLOCK) != 0) {
		int fl = real.fcntl(sv[0], F_GETFL);

		if (fl < 0 || real.fcntl(sv[0], F_SETFL, fl | O_NONBLOCK) != 0) {
			err = errno;
			snprintf(reason, sizeof reason, "cannot set O_NONBLOCK: %s", strerror(err));
			goto fail;
		}
	}
	if (!get_file_id(sv[0], &d->fd_id) || !get_file_id(sv[1], &d->keeper_id) || !get_file_id(ctl, &d->ctl_id)) {
		err = errno;
		snprintf(reason, sizeof reason, "fstat() of a socket failed: %s", strerror(err));
		goto fail;
	}

	d->ctl = ctl;
	d->keeper = sv[1];
	d->accmode = accmode;
	d->client = reply.result;
	d->broken = false;
	d->inherited = false;
	d->inherited_reported = false;
	atomic_fetch_add_explicit(&devices_open, 1, memory_order_acq_rel);
	atomic_store_explicit(&d->fd, sv[0], memory_order_release);
	pthread_mutex_unlock(&d->lock);
	report_available(addr.sun_path);
	return sv[0];

fail:
	if (ctl >= 0)
		real.close(ctl);
	if (sv[0] >= 0)
		real.close(sv[0]);
	if (sv[1] >= 0)
		real.close(sv[1]);
	free(d->buf);
	d->buf = NULL;
	pthread_mutex_unlock(&d->lock);
	atomic_store_explicit(&d->reserved, false, memory_order_release);
	if (unavailable)
		report_unavailable(reason);
	else
		say("cannot open %s: %s", SEQEMU_DEVICE_PATH, reason);
	errno = err;
	return -1;
}

static bool is_device_path(const char *path)
{
	return path != NULL && strcmp(path, SEQEMU_DEVICE_PATH) == 0;
}

static bool open_needs_mode(int flags)
{
	return (flags & O_CREAT) != 0 || (flags & O_TMPFILE) == O_TMPFILE;
}

/* ------------------------------------------------------------------ */
/* interposed entry points                                             */

int open(const char *path, int flags, ...)
{
	mode_t mode = 0;

	if (open_needs_mode(flags)) {
		va_list ap;

		va_start(ap, flags);
		mode = va_arg(ap, mode_t);
		va_end(ap);
	}
	ensure_init();
	if (is_device_path(path))
		return device_open(flags);
	return real.open(path, flags, mode);
}

int open64(const char *path, int flags, ...)
{
	mode_t mode = 0;

	if (open_needs_mode(flags)) {
		va_list ap;

		va_start(ap, flags);
		mode = va_arg(ap, mode_t);
		va_end(ap);
	}
	ensure_init();
	if (is_device_path(path))
		return device_open(flags);
	return real.open64(path, flags, mode);
}

/* An absolute path ignores dirfd, as openat() does. */
int openat(int dirfd, const char *path, int flags, ...)
{
	mode_t mode = 0;

	if (open_needs_mode(flags)) {
		va_list ap;

		va_start(ap, flags);
		mode = va_arg(ap, mode_t);
		va_end(ap);
	}
	ensure_init();
	if (is_device_path(path))
		return device_open(flags);
	return real.openat(dirfd, path, flags, mode);
}

int openat64(int dirfd, const char *path, int flags, ...)
{
	mode_t mode = 0;

	if (open_needs_mode(flags)) {
		va_list ap;

		va_start(ap, flags);
		mode = va_arg(ap, mode_t);
		va_end(ap);
	}
	ensure_init();
	if (is_device_path(path))
		return device_open(flags);
	return real.openat64(dirfd, path, flags, mode);
}

int __open_2(const char *path, int flags)
{
	ensure_init();
	if (is_device_path(path))
		return device_open(flags);
	return real.open_2(path, flags);
}

int __open64_2(const char *path, int flags)
{
	ensure_init();
	if (is_device_path(path))
		return device_open(flags);
	return real.open64_2(path, flags);
}

int __openat_2(int dirfd, const char *path, int flags)
{
	ensure_init();
	if (is_device_path(path))
		return device_open(flags);
	return real.openat_2(dirfd, path, flags);
}

int __openat64_2(int dirfd, const char *path, int flags)
{
	ensure_init();
	if (is_device_path(path))
		return device_open(flags);
	return real.openat64_2(dirfd, path, flags);
}

int ioctl(int fd, unsigned long request, ...)
{
	const uint32_t cmd = (uint32_t)request; /* the kernel takes an unsigned int */
	struct device *d;
	void *arg;
	va_list ap;
	int result;
	int saved_errno;

	va_start(ap, request);
	arg = va_arg(ap, void *);
	va_end(ap);
	ensure_init();
	/*
	 * do_vfs_ioctl() handles these for every file before the driver sees
	 * the request; on the socket they have the same effect.
	 */
	if (cmd == FIOCLEX || cmd == FIONCLEX || cmd == FIONBIO)
		return real.ioctl(fd, request, arg);
	d = lookup(fd);
	if (d == NULL || !claim(d, fd))
		return real.ioctl(fd, request, arg);
	result = device_ioctl(d, fd, cmd, arg);
	saved_errno = errno;
	pthread_mutex_unlock(&d->lock);
	errno = saved_errno;
	return result;
}

ssize_t read(int fd, void *buf, size_t count)
{
	struct device *d;

	ensure_init();
	d = owned(fd);
	if (d == NULL)
		return real.read(fd, buf, count);
	return device_read(d, fd, buf, count);
}

ssize_t write(int fd, const void *buf, size_t count)
{
	struct device *d;
	ssize_t result;
	int saved_errno;

	ensure_init();
	d = lookup(fd);
	if (d == NULL || !claim(d, fd))
		return real.write(fd, buf, count);
	result = device_write(d, fd, count);
	saved_errno = errno;
	pthread_mutex_unlock(&d->lock);
	errno = saved_errno;
	return result;
}

int close(int fd)
{
	struct device *d;
	int result;
	int saved_errno;

	ensure_init();
	d = lookup(fd);
	if (d == NULL || !claim(d, fd))
		return real.close(fd);
	result = release_locked(d, fd, true);
	saved_errno = errno;
	pthread_mutex_unlock(&d->lock);
	errno = saved_errno;
	return result;
}

static int refuse_dup(const char *call, int fd)
{
	say("%s() on descriptor %d refused: it is an emulated %s, and duplicating it is not supported",
	    call, fd, SEQEMU_DEVICE_PATH);
	errno = ENOTSUP;
	return -1;
}

int dup(int fd)
{
	ensure_init();
	if (owned(fd) != NULL)
		return refuse_dup("dup", fd);
	return real.dup(fd);
}

int dup2(int oldfd, int newfd)
{
	ensure_init();
	if (oldfd != newfd) {
		if (owned(oldfd) != NULL)
			return refuse_dup("dup2", oldfd);
		if (owned(newfd) != NULL)
			return refuse_dup("dup2", newfd);
	}
	return real.dup2(oldfd, newfd);
}

int dup3(int oldfd, int newfd, int flags)
{
	ensure_init();
	if (oldfd != newfd) {
		if (owned(oldfd) != NULL)
			return refuse_dup("dup3", oldfd);
		if (owned(newfd) != NULL)
			return refuse_dup("dup3", newfd);
	}
	return real.dup3(oldfd, newfd, flags);
}

static int device_fcntl(fcntl_fn fn, const char *call, int fd, int cmd, void *arg)
{
	struct device *d = owned(fd);

	if (d != NULL) {
		if (cmd == F_DUPFD || cmd == F_DUPFD_CLOEXEC)
			return refuse_dup(call, fd);
		if (cmd == F_GETFL) {
			/* the socket is O_RDWR; report the access mode the device was opened with */
			int fl = fn(fd, F_GETFL);

			if (fl < 0)
				return fl;
			return (fl & ~O_ACCMODE) | d->accmode;
		}
	}
	return fn(fd, cmd, arg);
}

int fcntl(int fd, int cmd, ...)
{
	va_list ap;
	void *arg;

	va_start(ap, cmd);
	arg = va_arg(ap, void *);
	va_end(ap);
	ensure_init();
	return device_fcntl(real.fcntl, "fcntl", fd, cmd, arg);
}

int fcntl64(int fd, int cmd, ...)
{
	va_list ap;
	void *arg;

	va_start(ap, cmd);
	arg = va_arg(ap, void *);
	va_end(ap);
	ensure_init();
	return device_fcntl(real.fcntl64, "fcntl64", fd, cmd, arg);
}
