/*
 * seqd: a userspace /dev/snd/seq for one process tree.
 *
 *   seqd <directory>
 *
 * Creates <directory>/control.sock (libseqemu.so connects here when a
 * preloaded process opens /dev/snd/seq) and <directory>/feeder.sock (MIDI
 * 1.0 messages that the Browser MIDI client sends to its subscribers), then
 * serves both from one poll() loop until SIGTERM or SIGINT.
 *
 * Exit status: 0 after SIGTERM/SIGINT, 1 when setup fails or the loop
 * cannot continue, 2 for a usage error. Every message is one line on stderr
 * starting with "[seqd] ". See README.md.
 */
#define _GNU_SOURCE

#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/resource.h>
#include <sys/signalfd.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>

#include "seqd.h"

/* Control connections (one per open device, plus ones not yet opened). */
#define SEQD_MAX_CONNECTIONS 256
#define SEQD_MAX_FEEDERS 32
/* Requests handled per connection per wake-up, so no connection starves others. */
#define SEQD_REQUESTS_PER_WAKE 16
#define SEQD_LISTEN_BACKLOG 16

/*
 * SO_SNDBUF of seqd's end of each event socket. The kernel doubles the
 * value, and the doubled 384 KiB is charged per queued packet with the
 * packet's true size (data plus socket buffer overhead, well under 2 KiB for
 * a 28-byte event), so a client that does not read holds at least as many
 * events as the kernel's per-client FIFO (SNDRV_SEQ_DEFAULT_CLIENT_EVENTS,
 * 200) before events for it are dropped. Setting it needs
 * net.core.wmem_max >= this value; the default is 212992.
 */
#define SEQD_EVENT_SNDBUF 196608

/* Descriptors the loop can need at once, with room for stdio, listeners and the lock. */
#define SEQD_FD_BUDGET (16 + 2 * SEQD_MAX_CONNECTIONS + SEQD_MAX_FEEDERS)

#define SEQD_DYNAMIC_CLIENT_COUNT (SEQD_MAX_CLIENTS - SEQD_DYNAMIC_CLIENTS_BEGIN)

struct seqd_counters seqd_counters;

struct conn {
	int fd;
	pid_t pid;
	struct seqd_client *client; /* after OPEN */
	bool dead;
};

static const char *directory;
static struct sockaddr_un control_addr;
static struct sockaddr_un feeder_addr;
static int control_listener = -1;
static int feeder_listener = -1;
static int signal_fd = -1;
static int lock_fd = -1;

static struct conn *conns[SEQD_MAX_CONNECTIONS];
static int nconns;
static struct seqd_feeder *feeders[SEQD_MAX_FEEDERS];
static int nfeeders;
static unsigned int next_feeder_id = 1;

static unsigned char request_buf[SEQEMU_REQUEST_MAX];
static unsigned char ioctl_out[SEQEMU_IOCTL_MAX_SIZE];

/* ------------------------------------------------------------------ */
/* logging                                                             */

static void vlog(const char *fmt, va_list ap)
{
	static const char prefix[] = "[seqd] ";
	const size_t plen = sizeof prefix - 1;
	char line[1024];
	const size_t room = sizeof line - plen - 1; /* keeps one byte for '\n' */
	int saved_errno = errno;
	size_t len = plen;
	int n;

	memcpy(line, prefix, plen);
	n = vsnprintf(line + plen, room, fmt, ap);
	if (n > 0)
		len += (size_t)n < room ? (size_t)n : room - 1;
	line[len++] = '\n';
	for (size_t off = 0; off < len;) {
		ssize_t w = write(STDERR_FILENO, line + off, len - off);

		if (w < 0) {
			if (errno == EINTR)
				continue;
			break;
		}
		off += (size_t)w;
	}
	errno = saved_errno;
}

void seqd_log(const char *fmt, ...)
{
	va_list ap;

	va_start(ap, fmt);
	vlog(fmt, ap);
	va_end(ap);
}

static void die(const char *fmt, ...) __attribute__((format(printf, 1, 2), noreturn));
static void die(const char *fmt, ...)
{
	va_list ap;

	va_start(ap, fmt);
	vlog(fmt, ap);
	va_end(ap);
	exit(1);
}

/* ------------------------------------------------------------------ */
/* setup                                                               */

static void socket_address(struct sockaddr_un *addr, const char *name)
{
	int n;

	memset(addr, 0, sizeof *addr);
	addr->sun_family = AF_UNIX;
	n = snprintf(addr->sun_path, sizeof addr->sun_path, "%s/%s", directory, name);
	if (n < 0 || (size_t)n >= sizeof addr->sun_path)
		die("the socket path %s/%s is longer than the %zu bytes a socket address holds; use a shorter directory",
		    directory, name, sizeof addr->sun_path - 1);
}

static void check_directory(void)
{
	struct stat st;

	if (directory[0] != '/')
		die("the directory \"%s\" is not an absolute path", directory);
	if (stat(directory, &st) != 0)
		die("cannot use the directory %s: %s", directory, strerror(errno));
	if (!S_ISDIR(st.st_mode))
		die("%s is not a directory", directory);
	if (st.st_uid != geteuid())
		die("%s belongs to uid %u, but seqd runs as uid %u; the directory must belong to seqd's user",
		    directory, (unsigned int)st.st_uid, (unsigned int)geteuid());
	if ((st.st_mode & (S_IWGRP | S_IWOTH)) != 0)
		die("%s is writable by its group or by others (mode %04o); only seqd's user may write to it",
		    directory, (unsigned int)(st.st_mode & 07777));
	socket_address(&control_addr, SEQEMU_CONTROL_SOCKET_NAME);
	socket_address(&feeder_addr, SEQEMU_FEEDER_SOCKET_NAME);
}

static void ensure_fd_limit(void)
{
	struct rlimit rl;

	if (getrlimit(RLIMIT_NOFILE, &rl) != 0)
		die("getrlimit(RLIMIT_NOFILE) failed: %s", strerror(errno));
	if (rl.rlim_cur != RLIM_INFINITY && rl.rlim_cur < SEQD_FD_BUDGET) {
		if (rl.rlim_max != RLIM_INFINITY && rl.rlim_max < SEQD_FD_BUDGET)
			die("the open-file limit is %llu (hard %llu); seqd needs %d descriptors",
			    (unsigned long long)rl.rlim_cur, (unsigned long long)rl.rlim_max, SEQD_FD_BUDGET);
		rl.rlim_cur = SEQD_FD_BUDGET;
		if (setrlimit(RLIMIT_NOFILE, &rl) != 0)
			die("cannot raise the open-file limit to %d: %s", SEQD_FD_BUDGET, strerror(errno));
	}
}

static void setup_signals(void)
{
	sigset_t mask;

	if (signal(SIGPIPE, SIG_IGN) == SIG_ERR)
		die("cannot ignore SIGPIPE: %s", strerror(errno));
	sigemptyset(&mask);
	sigaddset(&mask, SIGTERM);
	sigaddset(&mask, SIGINT);
	if (sigprocmask(SIG_BLOCK, &mask, NULL) != 0)
		die("cannot block SIGTERM and SIGINT: %s", strerror(errno));
	signal_fd = signalfd(-1, &mask, SFD_CLOEXEC | SFD_NONBLOCK);
	if (signal_fd < 0)
		die("signalfd() failed: %s", strerror(errno));
}

static void path_in_directory(char *buf, size_t size, const char *name)
{
	int n = snprintf(buf, size, "%s/%s", directory, name);

	if (n < 0 || (size_t)n >= size)
		die("the path %s/%s is too long", directory, name);
}

/* One seqd per directory: a second one would take over the sockets. */
static void take_lock(void)
{
	char path[PATH_MAX];

	path_in_directory(path, sizeof path, "seqd.lock");
	lock_fd = open(path, O_RDWR | O_CREAT | O_CLOEXEC | O_NOFOLLOW, 0600);
	if (lock_fd < 0)
		die("cannot open the lock file %s: %s", path, strerror(errno));
	if (flock(lock_fd, LOCK_EX | LOCK_NB) != 0) {
		if (errno == EWOULDBLOCK)
			die("another seqd is already running in %s (it holds %s)", directory, path);
		die("cannot lock %s: %s", path, strerror(errno));
	}
}

/*
 * <directory>/generation counts the times seqd started in this directory.
 * The Browser MIDI client number follows it, so a restarted seqd shows
 * programs a different device than the one their old descriptors pointed to
 * (MuseScore names devices by client and port number and reconnects when
 * the connected one disappears from its list).
 */
static unsigned long long advance_generation(void)
{
	char path[PATH_MAX];
	char tmp[PATH_MAX];
	char text[64];
	unsigned long long generation = 0;
	int fd;

	path_in_directory(path, sizeof path, "generation");
	path_in_directory(tmp, sizeof tmp, "generation.tmp");
	fd = open(path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
	if (fd >= 0) {
		ssize_t n = read(fd, text, sizeof text - 1);
		char *end;

		close(fd);
		if (n < 0)
			die("cannot read %s: %s", path, strerror(errno));
		if ((size_t)n == sizeof text - 1)
			die("%s is longer than any generation number; delete it to start counting again", path);
		text[n] = '\0';
		if (n == 0 || text[0] < '0' || text[0] > '9')
			die("%s does not hold a decimal number; delete it to start counting again", path);
		errno = 0;
		generation = strtoull(text, &end, 10);
		if (errno != 0 || (*end != '\0' && strcmp(end, "\n") != 0) || generation == ULLONG_MAX)
			die("%s does not hold a decimal number; delete it to start counting again", path);
	} else if (errno != ENOENT) {
		die("cannot open %s: %s", path, strerror(errno));
	}

	fd = open(tmp, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC | O_NOFOLLOW, 0600);
	if (fd < 0)
		die("cannot create %s: %s", tmp, strerror(errno));
	{
		int len = snprintf(text, sizeof text, "%llu\n", generation + 1);

		if (len < 0 || write(fd, text, (size_t)len) != (ssize_t)len || fsync(fd) != 0)
			die("cannot write %s: %s", tmp, strerror(errno));
	}
	if (close(fd) != 0)
		die("cannot write %s: %s", tmp, strerror(errno));
	if (rename(tmp, path) != 0)
		die("cannot rename %s to %s: %s", tmp, path, strerror(errno));
	return generation;
}

/* Returns 0, or -1 with a reason in why. */
static int set_event_sndbuf(int fd, char *why, size_t whylen)
{
	int size = SEQD_EVENT_SNDBUF;
	int got = 0;
	socklen_t len = sizeof got;

	if (setsockopt(fd, SOL_SOCKET, SO_SNDBUF, &size, sizeof size) != 0) {
		snprintf(why, whylen, "setting SO_SNDBUF failed: %s", strerror(errno));
		return -1;
	}
	if (getsockopt(fd, SOL_SOCKET, SO_SNDBUF, &got, &len) != 0) {
		snprintf(why, whylen, "reading SO_SNDBUF failed: %s", strerror(errno));
		return -1;
	}
	if (got != 2 * SEQD_EVENT_SNDBUF) {
		snprintf(why, whylen,
			 "the event socket send buffer is %d bytes instead of %d; net.core.wmem_max must be at least %d",
			 got, 2 * SEQD_EVENT_SNDBUF, SEQD_EVENT_SNDBUF);
		return -1;
	}
	return 0;
}

/* Every client's event queue depends on it, so check it once before serving. */
static void probe_event_socket_buffer(void)
{
	char why[256];
	int sv[2];

	if (socketpair(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0, sv) != 0)
		die("cannot create a socket pair: %s", strerror(errno));
	if (set_event_sndbuf(sv[1], why, sizeof why) != 0)
		die("%s", why);
	close(sv[0]);
	close(sv[1]);
}

/* A socket left by a seqd that died; the lock proves none is running. */
static void remove_stale_socket(const char *path)
{
	struct stat st;

	if (lstat(path, &st) != 0) {
		if (errno == ENOENT)
			return;
		die("cannot inspect %s: %s", path, strerror(errno));
	}
	if (!S_ISSOCK(st.st_mode))
		die("%s exists and is not a socket; seqd does not remove it", path);
	if (unlink(path) != 0)
		die("cannot remove the stale socket %s: %s", path, strerror(errno));
}

static int listen_at(const struct sockaddr_un *addr)
{
	mode_t old_umask;
	int fd;

	remove_stale_socket(addr->sun_path);
	fd = socket(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
	if (fd < 0)
		die("cannot create a socket: %s", strerror(errno));
	old_umask = umask(0177);
	if (bind(fd, (const struct sockaddr *)addr, sizeof *addr) != 0)
		die("cannot bind %s: %s", addr->sun_path, strerror(errno));
	umask(old_umask);
	if (chmod(addr->sun_path, 0600) != 0)
		die("cannot set the mode of %s: %s", addr->sun_path, strerror(errno));
	if (listen(fd, SEQD_LISTEN_BACKLOG) != 0)
		die("cannot listen on %s: %s", addr->sun_path, strerror(errno));
	return fd;
}

/* ------------------------------------------------------------------ */
/* connections                                                         */

/* The peer's pid, or -1 after logging when the peer is not seqd's user. */
static pid_t peer_pid(int fd, const char *what)
{
	struct ucred cred;
	socklen_t len = sizeof cred;

	if (getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &cred, &len) != 0) {
		seqd_log("refused a %s connection: SO_PEERCRED failed: %s", what, strerror(errno));
		return -1;
	}
	if (cred.uid != geteuid()) {
		seqd_log("refused a %s connection from pid %d: it runs as uid %u, seqd as uid %u", what,
			 (int)cred.pid, (unsigned int)cred.uid, (unsigned int)geteuid());
		return -1;
	}
	return cred.pid;
}

/* Returns the accepted descriptor, or -1 when there is none to take. */
static int accept_one(int listener, const char *what)
{
	for (;;) {
		int fd = accept4(listener, NULL, NULL, SOCK_CLOEXEC | SOCK_NONBLOCK);

		if (fd >= 0)
			return fd;
		if (errno == EINTR || errno == ECONNABORTED)
			continue;
		if (errno == EAGAIN || errno == EWOULDBLOCK)
			return -1;
		die("accept() on the %s socket failed: %s", what, strerror(errno));
	}
}

static void accept_controls(void)
{
	int fd;

	while ((fd = accept_one(control_listener, "control")) >= 0) {
		struct conn *c;
		pid_t pid = peer_pid(fd, "control");

		if (pid < 0) {
			close(fd);
			continue;
		}
		if (nconns == SEQD_MAX_CONNECTIONS) {
			seqd_log("refused a control connection from pid %d: %d are open", (int)pid,
				 SEQD_MAX_CONNECTIONS);
			close(fd);
			continue;
		}
		c = calloc(1, sizeof *c);
		if (c == NULL)
			die("out of memory");
		c->fd = fd;
		c->pid = pid;
		conns[nconns++] = c;
	}
}

static void accept_feeders(void)
{
	int fd;

	while ((fd = accept_one(feeder_listener, "feeder")) >= 0) {
		struct seqd_feeder *f;
		pid_t pid = peer_pid(fd, "feeder");

		if (pid < 0) {
			close(fd);
			continue;
		}
		if (nfeeders == SEQD_MAX_FEEDERS) {
			seqd_log("refused a feeder connection from pid %d: %d feeders are connected", (int)pid,
				 SEQD_MAX_FEEDERS);
			close(fd);
			continue;
		}
		f = seqd_feeder_new(fd, pid, next_feeder_id++);
		if (f == NULL)
			die("out of memory");
		feeders[nfeeders++] = f;
	}
}

/* Destroys the connection's client (if any) and closes it; reason NULL is silent. */
static void conn_close(struct conn *c, const char *reason)
{
	if (reason != NULL) {
		if (c->client != NULL)
			seqd_log("closing the control connection of client %d (%s, pid %d): %s",
				 seqd_client_number(c->client), seqd_client_name(c->client), (int)c->pid, reason);
		else
			seqd_log("closing a control connection from pid %d: %s", (int)c->pid, reason);
	}
	if (c->client != NULL) {
		seqd_client_close(c->client);
		c->client = NULL;
	}
	close(c->fd);
	c->fd = -1;
	c->dead = true;
}

static void conn_reply(struct conn *c, int32_t result, int32_t error, const void *payload, uint32_t length)
{
	struct seqemu_reply reply = {
		.magic = SEQEMU_PROTO_MAGIC,
		.version = SEQEMU_PROTO_VERSION,
		.result = result,
		.error = error,
		.length = length,
	};
	struct iovec iov[2] = {
		{ .iov_base = &reply, .iov_len = sizeof reply },
		{ .iov_base = (void *)payload, .iov_len = length },
	};
	struct msghdr msg = { .msg_iov = iov, .msg_iovlen = length > 0 ? 2 : 1 };
	ssize_t n;
	char why[160];

	do
		n = sendmsg(c->fd, &msg, MSG_DONTWAIT | MSG_NOSIGNAL);
	while (n < 0 && errno == EINTR);
	if (n == (ssize_t)(sizeof reply + length))
		return;
	/* the library sends one request and waits, so its socket always has room */
	if (n < 0)
		snprintf(why, sizeof why, "sending a reply failed: %s", strerror(errno));
	else
		snprintf(why, sizeof why, "the reply was sent short (%zd of %zu bytes)", n,
			 sizeof reply + (size_t)length);
	conn_close(c, why);
}

static void conn_fail(struct conn *c, int32_t error)
{
	conn_reply(c, -1, error, NULL, 0);
}

/* Takes the descriptor passed with OPEN; closes every descriptor on error. */
static int received_fd(struct msghdr *msg, const char **problem)
{
	int fd = -1;
	int count = 0;

	for (struct cmsghdr *cm = CMSG_FIRSTHDR(msg); cm != NULL; cm = CMSG_NXTHDR(msg, cm)) {
		size_t n;

		if (cm->cmsg_level != SOL_SOCKET || cm->cmsg_type != SCM_RIGHTS) {
			*problem = "the request carried ancillary data other than a descriptor";
			continue;
		}
		n = (cm->cmsg_len - CMSG_LEN(0)) / sizeof(int);
		for (size_t i = 0; i < n; i++) {
			int got;

			memcpy(&got, CMSG_DATA(cm) + i * sizeof(int), sizeof got);
			if (count++ == 0)
				fd = got;
			else
				close(got);
		}
	}
	if (count > 1) {
		*problem = "the request carried more than one descriptor";
		close(fd);
		return -1;
	}
	if (*problem != NULL && fd >= 0) {
		close(fd);
		return -1;
	}
	return fd;
}

static bool is_seqpacket_unix_socket(int fd)
{
	int type = 0;
	int domain = 0;
	socklen_t len = sizeof type;

	if (getsockopt(fd, SOL_SOCKET, SO_TYPE, &type, &len) != 0 || type != SOCK_SEQPACKET)
		return false;
	len = sizeof domain;
	return getsockopt(fd, SOL_SOCKET, SO_DOMAIN, &domain, &len) == 0 && domain == AF_UNIX;
}

static void handle_open(struct conn *c, const struct seqemu_request *req, int fd)
{
	char why[256];
	int error = 0;

	if (c->client != NULL || fd < 0 || req->length != 0 || req->flags != 0 || req->arg == 0 ||
	    (req->arg & ~(SEQEMU_OPEN_INPUT | SEQEMU_OPEN_OUTPUT)) != 0) {
		if (fd >= 0)
			close(fd);
		conn_close(c, c->client != NULL ? "OPEN on a connection that already has a client"
						: "malformed OPEN request");
		return;
	}
	if (!is_seqpacket_unix_socket(fd)) {
		close(fd);
		conn_close(c, "the descriptor passed with OPEN is not a SOCK_SEQPACKET Unix socket");
		return;
	}
	if (set_event_sndbuf(fd, why, sizeof why) != 0) {
		close(fd);
		conn_close(c, why);
		return;
	}
	c->client = seqd_client_open(req->arg, c->pid, fd, &error);
	if (c->client == NULL) {
		close(fd);
		conn_fail(c, error);
		return;
	}
	conn_reply(c, seqd_client_number(c->client), 0, NULL, 0);
}

static void handle_ioctl(struct conn *c, const struct seqemu_request *req, const unsigned char *payload)
{
	const uint32_t in_size = seqemu_ioctl_in_size(req->arg);
	const bool unreadable = (req->flags & SEQEMU_IOCTL_ARG_UNREADABLE) != 0;
	struct seqd_ioctl_outcome outcome;

	if ((req->flags & ~SEQEMU_IOCTL_ARG_UNREADABLE) != 0 ||
	    (unreadable ? (in_size == 0 || req->length != 0) : req->length != in_size)) {
		conn_close(c, "malformed IOCTL request");
		return;
	}
	seqd_client_ioctl(c->client, req->arg, unreadable, payload, req->length, ioctl_out, &outcome);
	conn_reply(c, outcome.result, outcome.error, ioctl_out, outcome.out_len);
}

/* Handles one received request. */
static void handle_request(struct conn *c, size_t size, int fd)
{
	struct seqemu_request req;
	const unsigned char *payload = request_buf + sizeof req;

	if (size < sizeof req) {
		if (fd >= 0)
			close(fd);
		conn_close(c, "a request is shorter than its header");
		return;
	}
	memcpy(&req, request_buf, sizeof req);
	if (req.magic != SEQEMU_PROTO_MAGIC || req.version != SEQEMU_PROTO_VERSION) {
		char why[160];

		if (fd >= 0)
			close(fd);
		snprintf(why, sizeof why,
			 "the request has magic 0x%08x and protocol version %u; seqd speaks version %u (libseqemu.so and seqd come from different builds)",
			 req.magic, req.version, SEQEMU_PROTO_VERSION);
		conn_close(c, why);
		return;
	}
	if ((size_t)req.length != size - sizeof req) {
		if (fd >= 0)
			close(fd);
		conn_close(c, "a request's length does not match its size");
		return;
	}
	if (req.op == SEQEMU_OP_OPEN) {
		handle_open(c, &req, fd);
		return;
	}
	if (fd >= 0) {
		close(fd);
		conn_close(c, "a request other than OPEN carried a descriptor");
		return;
	}
	if (c->client == NULL) {
		conn_close(c, "a request arrived before OPEN");
		return;
	}
	switch (req.op) {
	case SEQEMU_OP_IOCTL:
		handle_ioctl(c, &req, payload);
		return;
	case SEQEMU_OP_WRITE:
		if (req.length != 0 || req.flags != 0) {
			conn_close(c, "malformed WRITE request");
			return;
		}
		conn_fail(c, seqd_client_write(c->client, req.arg));
		return;
	case SEQEMU_OP_CLOSE:
		if (req.length != 0 || req.flags != 0 || req.arg != 0) {
			conn_close(c, "malformed CLOSE request");
			return;
		}
		/* destroy the client before answering, so it is gone when close() returns */
		seqd_client_close(c->client);
		c->client = NULL;
		conn_reply(c, 0, 0, NULL, 0);
		if (!c->dead)
			conn_close(c, NULL);
		return;
	default:
		break;
	}
	{
		char why[64];

		snprintf(why, sizeof why, "unknown request %u", req.op);
		conn_close(c, why);
	}
}

static void conn_readable(struct conn *c)
{
	for (int i = 0; i < SEQD_REQUESTS_PER_WAKE && !c->dead; i++) {
		union {
			char buf[CMSG_SPACE(sizeof(int))];
			struct cmsghdr align;
		} control;
		struct iovec iov = { .iov_base = request_buf, .iov_len = sizeof request_buf };
		struct msghdr msg = {
			.msg_iov = &iov,
			.msg_iovlen = 1,
			.msg_control = control.buf,
			.msg_controllen = sizeof control.buf,
		};
		const char *problem = NULL;
		ssize_t n = recvmsg(c->fd, &msg, MSG_DONTWAIT | MSG_CMSG_CLOEXEC);
		int fd;

		if (n < 0) {
			char why[128];

			if (errno == EINTR) {
				i--;
				continue;
			}
			if (errno == EAGAIN || errno == EWOULDBLOCK)
				return;
			snprintf(why, sizeof why, "receiving a request failed: %s", strerror(errno));
			conn_close(c, why);
			return;
		}
		fd = received_fd(&msg, &problem);
		if (n == 0) {
			/* the process closed the connection or exited: like the device's last close */
			if (fd >= 0)
				close(fd);
			conn_close(c, NULL);
			return;
		}
		if ((msg.msg_flags & MSG_CTRUNC) != 0)
			problem = "the request's descriptors were truncated";
		else if ((msg.msg_flags & MSG_TRUNC) != 0)
			problem = "the request is larger than any valid request";
		if (problem != NULL) {
			if (fd >= 0)
				close(fd);
			conn_close(c, problem);
			return;
		}
		handle_request(c, (size_t)n, fd);
	}
}

/* ------------------------------------------------------------------ */
/* main loop                                                           */

enum watch_kind { WATCH_SIGNAL, WATCH_CONTROL_LISTENER, WATCH_FEEDER_LISTENER, WATCH_CONN, WATCH_EVENTS, WATCH_FEEDER };

struct watch {
	enum watch_kind kind;
	int index;
};

#define SEQD_MAX_WATCHES (3 + 2 * SEQD_MAX_CONNECTIONS + SEQD_MAX_FEEDERS)

static void compact(void)
{
	int n = 0;

	for (int i = 0; i < nconns; i++) {
		if (conns[i]->dead)
			free(conns[i]);
		else
			conns[n++] = conns[i];
	}
	nconns = n;
	n = 0;
	for (int i = 0; i < nfeeders; i++)
		if (feeders[i] != NULL)
			feeders[n++] = feeders[i];
	nfeeders = n;
}

static const char *signal_name(int signo)
{
	return signo == SIGTERM ? "SIGTERM" : signo == SIGINT ? "SIGINT" : "a signal";
}

/* Serves until SIGTERM or SIGINT; returns the signal. */
static int run(void)
{
	static struct pollfd fds[SEQD_MAX_WATCHES];
	static struct watch watches[SEQD_MAX_WATCHES];

	for (;;) {
		int n = 0;
		int ready;

		fds[n] = (struct pollfd){ .fd = signal_fd, .events = POLLIN };
		watches[n++] = (struct watch){ WATCH_SIGNAL, 0 };
		fds[n] = (struct pollfd){ .fd = control_listener, .events = POLLIN };
		watches[n++] = (struct watch){ WATCH_CONTROL_LISTENER, 0 };
		fds[n] = (struct pollfd){ .fd = feeder_listener, .events = POLLIN };
		watches[n++] = (struct watch){ WATCH_FEEDER_LISTENER, 0 };
		for (int i = 0; i < nconns; i++) {
			int data_fd;

			fds[n] = (struct pollfd){ .fd = conns[i]->fd, .events = POLLIN };
			watches[n++] = (struct watch){ WATCH_CONN, i };
			if (conns[i]->client == NULL)
				continue;
			data_fd = seqd_client_poll_fd(conns[i]->client);
			if (data_fd < 0)
				continue;
			fds[n] = (struct pollfd){ .fd = data_fd, .events = POLLIN };
			watches[n++] = (struct watch){ WATCH_EVENTS, i };
		}
		for (int i = 0; i < nfeeders; i++) {
			fds[n] = (struct pollfd){ .fd = seqd_feeder_fd(feeders[i]), .events = POLLIN };
			watches[n++] = (struct watch){ WATCH_FEEDER, i };
		}

		ready = poll(fds, (nfds_t)n, -1);
		if (ready < 0) {
			if (errno == EINTR)
				continue;
			die("poll() failed: %s", strerror(errno));
		}

		for (int k = 0; k < n && ready > 0; k++) {
			const struct watch *w = &watches[k];
			const short revents = fds[k].revents;

			if (revents == 0)
				continue;
			ready--;
			switch (w->kind) {
			case WATCH_SIGNAL: {
				struct signalfd_siginfo si;
				ssize_t got = read(signal_fd, &si, sizeof si);

				if (got == (ssize_t)sizeof si)
					return (int)si.ssi_signo;
				if (got < 0 && (errno == EAGAIN || errno == EINTR))
					break;
				die("reading the signal descriptor failed: %s",
				    got < 0 ? strerror(errno) : "short read");
			}
			case WATCH_CONTROL_LISTENER:
				accept_controls();
				break;
			case WATCH_FEEDER_LISTENER:
				accept_feeders();
				break;
			case WATCH_CONN:
				if (!conns[w->index]->dead)
					conn_readable(conns[w->index]);
				break;
			case WATCH_EVENTS: {
				struct conn *c = conns[w->index];

				/* the client may have been closed earlier in this round */
				if (!c->dead && c->client != NULL && seqd_client_poll_fd(c->client) == fds[k].fd)
					seqd_client_event_socket_ready(c->client, revents);
				break;
			}
			case WATCH_FEEDER:
				if (feeders[w->index] != NULL && !seqd_feeder_readable(feeders[w->index])) {
					seqd_feeder_close(feeders[w->index], NULL);
					feeders[w->index] = NULL;
				}
				break;
			}
		}
		compact();
	}
}

int main(int argc, char **argv)
{
	unsigned long long generation;
	int signo;

	if (argc != 2 || argv[1][0] == '\0') {
		seqd_log("usage: seqd <directory>   (an absolute path; seqd creates %s and %s in it)",
			 SEQEMU_CONTROL_SOCKET_NAME, SEQEMU_FEEDER_SOCKET_NAME);
		return 2;
	}
	directory = argv[1];

	check_directory();
	ensure_fd_limit();
	setup_signals();
	take_lock();
	generation = advance_generation();
	probe_event_socket_buffer();
	if (!seqd_kernel_init(SEQD_DYNAMIC_CLIENTS_BEGIN + (int)(generation % SEQD_DYNAMIC_CLIENT_COUNT)))
		die("cannot set up the emulated sequencer");
	control_listener = listen_at(&control_addr);
	feeder_listener = listen_at(&feeder_addr);
	seqd_log("ready in %s: Browser MIDI is client %d (generation %llu)", directory,
		 seqd_browser_midi_client(), generation);

	signo = run();

	for (int i = 0; i < nfeeders; i++) {
		seqd_feeder_close(feeders[i], "seqd is shutting down");
		feeders[i] = NULL;
	}
	for (int i = 0; i < nconns; i++)
		if (!conns[i]->dead)
			conn_close(conns[i], NULL);
	compact();
	close(control_listener);
	close(feeder_listener);
	if (unlink(control_addr.sun_path) != 0 || unlink(feeder_addr.sun_path) != 0)
		die("cannot remove the sockets in %s: %s", directory, strerror(errno));
	seqd_log("exiting on %s: unimplemented sequencer ioctls: %llu, unknown ioctls: %llu, refused writes: %llu, dropped events: %llu",
		 signal_name(signo), seqd_counters.unimplemented_ioctls, seqd_counters.unknown_ioctls,
		 seqd_counters.refused_writes, seqd_counters.dropped_events);
	return 0;
}
