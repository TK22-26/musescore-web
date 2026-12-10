# seqemu: a userspace ALSA sequencer for MuseScore

MuseScore Studio runs in an unprivileged container. The container has no
`/dev/snd`, but MuseScore still has to receive MIDI from the browser. On
Linux, MuseScore takes MIDI input only through the ALSA sequencer
(`src/framework/midi/internal/platform/lin/alsamidiinport.cpp`). seqemu gives
MuseScore a `/dev/snd/seq` with exactly one input device on it, **Browser
MIDI**, and lets the web side feed that device one MIDI message at a time.

seqemu has three parts:

- **`libseqemu.so`** is loaded with `LD_PRELOAD`. When the process opens
  exactly `/dev/snd/seq`, it gets a socket connected to seqd instead of the
  kernel device. The library contains no sequencer logic. It forwards every
  `ioctl()` and `write()` on that descriptor to seqd, and reads whole events
  from the socket. Above alsa-lib, it keeps a closed input handle safe for
  MuseScore's input thread, which reads its handle after closing it (see
  [Closed input handles](#closed-input-handles)).
- **`seqd <directory>`** runs once per MuseScore instance. It emulates the
  kernel sequencer for MuseScore: clients, ports, subscriptions, the System
  client (Timer and Announce ports), and the permanent Browser MIDI client.
- **The feeder socket** (`<directory>/feeder.sock`) is where the web side
  writes MIDI. Each message becomes an event from Browser MIDI to its
  subscribers.

```
browser ──MIDI──> feeder ──feeder.sock──> seqd ──event socket──> libseqemu.so ──read()──> alsa-lib ──> MuseScore
                                            ^                                                 |
                                            └──────────── control.sock (ioctl, close) ────────┘
```

The reference versions are linux `v6.12`, alsa-lib `v1.2.14`, alsa-utils
`v1.2.14` and MuseScore `v4.7.8`. Every `file:line` citation below is at that
tag. Citations to this directory are written `src/seqemu/<file>:<line>`.

## Building and testing

These steps run on Debian trixie (the build stage):

```sh
apt-get install -y --no-install-recommends gcc make libc6-dev libasound2-dev alsa-utils
make -C src/seqemu          # build/seqd and build/libseqemu.so
make -C src/seqemu test     # also builds build/seqemu-test, then runs tests/seqemu/run-tests.sh
```

- `linux-libc-dev` (the kernel UAPI headers) comes with `libc6-dev`, and
  `binutils` (`nm`) comes with `gcc`.
- The compile flags are fixed at `-std=c11 -Wall -Wextra -Werror -O2`. You
  can add flags with `EXTRA_CFLAGS=...` and `LDFLAGS=...`.
- `O=<dir>` changes the output directory.
- `CC` defaults to `gcc`.

`run-tests.sh` prints one line per phase. If a check fails, it prints
`run-tests: FAIL in <phase>: ...`, then that phase's seqd and client logs,
and exits 1.

The phases are:

| Phase | What it checks |
|---|---|
| exports | `libseqemu.so` exports every symbol it interposes. |
| cli | seqd's usage error and each of its setup errors. |
| absent | Without seqd, opening the device fails cleanly. |
| musescore | MuseScore's exact input sequence. |
| ioctls | ENOTTY handling and its counters, and the file-layer behaviour. |
| announce | The System announcements. |
| feeder | Every rejection reason the feeder can give. |
| rate | The rate cap. |
| capacity | Queue overflow. |
| blocking | Blocking reads, and poll() waking up when an event arrives. |
| closed-handles | MuseScore's input thread reading a handle it closed: the client ends, later reads get `EBADFD`, a read in progress completes first, and handles that never receive are freed. |
| alsa-utils | `aconnect -l` and `aseqdump -p "Browser MIDI"`, both compared byte for byte. |
| replug | A seqd restart gives Browser MIDI a new client number. |
| shutdown | Held notes are released when seqd shuts down. |

## Interface

### Environment of the MuseScore process

| Variable | Value |
|---|---|
| `LD_PRELOAD` | The absolute path of `libseqemu.so`. |
| `MSW_SEQEMU_DIR` | The absolute path of the directory seqd was started with. |

**Which opens are intercepted.** Only the exact path `/dev/snd/seq` is
intercepted. It is caught through `open`, `open64`, `openat`, `openat64` and
the four `_FORTIFY_SOURCE` entry points `__open_2`, `__open64_2`,
`__openat_2` and `__openat64_2` (`src/seqemu/libseqemu.c:951-1050`). Every
other path goes straight to the C library. alsa-lib opens the device with
`open()` and adds `O_CLOEXEC` itself (alsa-lib `include/local.h:336-341`).

**Accepted open flags.** `O_RDONLY`, `O_WRONLY` or `O_RDWR`, plus
`O_NONBLOCK`, `O_CLOEXEC`, `O_NOCTTY` and `O_LARGEFILE`. Any other flag fails
with `EINVAL`, and the library prints the flags it refused.

**Without seqd.** If `MSW_SEQEMU_DIR` is unset, empty, or not absolute, or
nothing is listening on `control.sock`, opening the device fails with
`ENODEV`. The library prints one line on stderr:

```
libseqemu: <reason>; opening /dev/snd/seq fails with ENODEV (repeated only when the reason changes)
```

`snd_seq_open()` therefore returns `-ENODEV`, and MuseScore lists no MIDI
input devices. The line repeats only when the reason changes, so polling
does not flood the log. Once seqd answers again, the library prints
`libseqemu: seqd at <dir>/control.sock answers again`.

**Calls on an open device:**

| Call | Behaviour |
|---|---|
| `read()` | Returns whole 28-byte events. `count < 28` returns 0, as in the kernel. `O_NONBLOCK` gives `EAGAIN`. |
| `poll()` / `select()` | Work directly on the socket. |
| `ioctl()` | Returns whatever seqd answers. `FIONBIO`, `FIOCLEX` and `FIONCLEX` act on the descriptor locally, as the VFS does. |
| `write()` | Is forwarded to seqd, which refuses it (see [Limits](#known-limits)). |
| `close()` | Destroys the client before it returns, as in the kernel. |
| `fcntl(F_GETFL)` | Reports the access mode the device was opened with. |
| `dup()`, `dup2()`, `dup3()`, `fcntl(F_DUPFD*)` | Fail with `ENOTSUP` and a message. |

All library messages start with `libseqemu: ` and go to stderr.

### Closed input handles

MuseScore reads MIDI input on a thread that calls `snd_seq_event_input()`
every 2 ms through the handle pointer it keeps (`alsamidiinport.cpp:267-347`).
`AlsaMidiInPort::disconnect()` closes the handle before `stop()` ends that
thread (`alsamidiinport.cpp:195-212`;
[MuseScore issue 35998](https://github.com/musescore/MuseScore/issues/35998)).
alsa-lib frees the handle and its input buffer in `snd_seq_close()`, so a
read in between writes into freed memory. MuseScore is always connected to
Browser MIDI, so this can happen at every quit.

The library therefore also interposes five alsa-lib functions
(`src/seqemu/libseqemu_guard.c`). It finds alsa-lib's own versions at run
time and does not link alsa-lib.

| Call | Behaviour |
|---|---|
| `snd_seq_open()`, `snd_seq_open_lconf()` | A handle opened for input is tracked. Handles opened only for output are not. |
| `snd_seq_connect_from()`, `snd_seq_event_input()` | Mark the tracked handle as *receiving*. MuseScore subscribes before it starts its input thread. On a closed handle, both answer `-EBADFD` without entering alsa-lib, and `snd_seq_event_input()` sets the event pointer to `NULL`. |
| `snd_seq_close()` | On a receiving handle, it closes the handle's descriptor, so seqd destroys the client. While a `snd_seq_event_input()` on the handle is in progress, the descriptor is closed when that call returns instead. The handle's memory is kept until the process exits: 500 input events of 32 bytes, plus the handle. A second `snd_seq_close()` answers `-EBADFD`. Other handles are closed by alsa-lib as usual. |

MuseScore keeps one handle when it quits, and one each time its MIDI input
device changes. It opens a handle every 5 s to list the devices, but never
subscribes or reads with it, so alsa-lib frees that handle at once.

The first call on a closed handle prints one line:

```
libseqemu: snd_seq_event_input() on sequencer client <n> after its snd_seq_close(); answered EBADFD, as is every later call on it (...)
```

### `seqd <directory>`

The directory must meet all of these conditions:

- it is an absolute path to an existing directory;
- it is owned by seqd's effective user;
- it is not writable by group or others.

seqd creates the following entries in it:

| Entry | Purpose |
|---|---|
| `control.sock` | Mode 0600. The libseqemu protocol (`seqemu_proto.h`). It is private to this build. A library and a daemon from different builds refuse each other with a message. |
| `feeder.sock` | Mode 0600. The feeder protocol, described below. |
| `seqd.lock` | `flock()`ed, so a second seqd in the same directory exits 1. |
| `generation` | A decimal count of the starts. Browser MIDI is client `128 + generation % 64`, so each restart gives MuseScore a new device id (see [Restarts](#restarts)). |

The directory also has these requirements:

- **Same user.** Both sockets accept only peers running as seqd's uid
  (`SO_PEERCRED`).
- **Open-file limit.** seqd needs 560 descriptors. It raises its soft limit,
  or exits 1 if the hard limit is lower.
- **`net.core.wmem_max` of at least 196608.** The Linux default is 212992.
  Each client's event socket gets `SO_SNDBUF` 196608. That holds about 438
  events, where the kernel's FIFO holds 200 (`include/sound/seq_kernel.h:34`).
  seqd checks this at startup and exits 1, naming the sysctl, if the setting
  is too low.

The **exit codes** are:

| Code | Meaning |
|---|---|
| 0 | Clean shutdown after `SIGTERM` or `SIGINT`. seqd releases notes held through open feeders, destroys all clients, and removes both sockets. |
| 1 | A setup or fatal error. One `[seqd] ...` line says what is wrong. |
| 2 | Usage error (wrong arguments). |

### Feeder protocol

A feeder connects a `SOCK_SEQPACKET` socket to `<directory>/feeder.sock`.

**What a packet may contain.** Each packet holds exactly one MIDI 1.0
channel voice message:

- one status byte from `0x80` to `0xEF`, followed by exactly the data bytes
  that status takes;
- every data byte is below `0x80`;
- note off (`8n`), note on (`9n`), polyphonic pressure (`An`), control change
  (`Bn`) and pitch bend (`En`) take 3 bytes;
- program change (`Cn`) and channel pressure (`Dn`) take 2 bytes.

**What closes the connection.** Anything else closes the connection: running
status, system messages (`F0`-`FF`), several messages in one packet, a
packet over 3 bytes, and an empty packet. seqd logs the reason and the
packet's bytes. A feeder can therefore end cleanly either by closing the
socket or by sending an empty packet.

**Rate limit.** A feeder may send 1000 messages per second, with a burst of
1000 (a token bucket). A feeder that goes faster is disconnected. Up to 32
feeders can be connected at once, and their events interleave.

**What each message becomes.** Each message becomes the event that alsa-lib's
MIDI encoder makes for it (alsa-lib `src/seq/seq_midi_event.c:88`, `:466`,
`:474`). The event is sent directly (no queue) from Browser MIDI port 0 to
every subscriber. These encoder rules apply:

- A note on with velocity 0 stays a note on.
- Pitch bend is `msb*128 + lsb - 8192`.

**Release on close.** When a feeder connection closes for any reason,
including seqd's own shutdown, seqd sends releases on behalf of that feeder:

- a note off with velocity 64 for every note the feeder left sounding;
- controller 64 with value 0 for every channel where it left the sustain
  pedal down.

So a browser tab that disappears cannot leave notes hanging.

### Log lines

seqd writes one line per event to stderr, prefixed `[seqd] `. These are the
lines an operator will want:

```
[seqd] ready in <dir>: Browser MIDI is client <n> (generation <g>)
[seqd] feeder <id> (pid <p>) connected
[seqd] feeder <id> (pid <p>) closed after <m> messages: <reason>; released <k> held notes and the sustain pedal on <c> channels
[seqd] client <n> (<name>) port <p> subscribed to Browser MIDI
[seqd] client <n> (<name>) port <p> unsubscribed from Browser MIDI
[seqd] client <n> (<name>) port <p> was deleted, ending its connection from Browser MIDI
[seqd] client <n> (<name>) is not reading events: its queue is full, so events for it are dropped until it reads
[seqd] client <n> (<name>) is reading events again; <d> events were dropped while its queue was full
[seqd] client <n> (<name>): SNDRV_SEQ_IOCTL_<X> (0x<cmd>) is not implemented by seqd; answered ENOTTY (unimplemented sequencer ioctls so far: <u>)
[seqd] client <n> (<name>): ioctl 0x<cmd> is not a sequencer ioctl; answered ENOTTY as the kernel does (unknown ioctls so far: <u>)
[seqd] client <n> (<name>): write() of <b> bytes refused with ENOSYS: seqd does not accept events from clients (refused writes so far: <w>)
[seqd] exiting on SIGTERM: unimplemented sequencer ioctls: <u>, unknown ioctls: <k>, refused writes: <w>, dropped events: <d>
```

The exit line's four counters should all be 0 in production. A non-zero
count means MuseScore did something this emulation does not cover. The line
that names the request shows what it was.

## Ioctls

seqd implements the 11 requests that alsa-lib issues for:

- MuseScore 4.7.8 (`alsamidiinport.cpp` and `alsamidioutport.cpp` are its only
  sequencer code; the bundled fluidsynth is built without `fluid_alsa.c`);
- `aconnect -l`;
- `aseqdump -p`.

Each request behaves as in linux v6.12's `sound/core/seq/seq_clientmgr.c`.
The numbers below are static-asserted in `src/seqemu/seqd_kernel.c:54-64`.

| Request | Number | Who issues it (evidence) | seqd | Kernel |
|---|---|---|---|---|
| `PVERSION` | `0x80045300` | every open: alsa-lib `seq_hw.c:543` | `seqd_kernel.c:825` | `seq_clientmgr.c:1144` |
| `CLIENT_ID` | `0x80045301` | every open: `seq_hw.c:604` → `:79` | `seqd_kernel.c:832` | `seq_clientmgr.c:1158` |
| `RUNNING_MODE` | `0xc0105303` | every open: `seq_hw.c:612-624` | `seqd_kernel.c:843` | `seq_clientmgr.c:1185` |
| `GET_CLIENT_INFO` | `0xc0bc5310` | `snd_seq_set_client_name` (`seqmid.c:231`), called by MuseScore `alsamidiinport.cpp:168`, aseqdump `aseqdump.c:80` and aconnect `aconnect.c:388` | `seqd_kernel.c:862` | `seq_clientmgr.c:1247` |
| `SET_CLIENT_INFO` | `0x40bc5311` | the same callers, through `seqmid.c:234` | `seqd_kernel.c:879` | `seq_clientmgr.c:1266` |
| `CREATE_PORT` | `0xc0a85320` | `snd_seq_create_simple_port` (`seqmid.c:86`), called by `alsamidiinport.cpp:170` and `aseqdump.c:117` | `seqd_kernel.c:897`, `:648` | `seq_clientmgr.c:1300`, `seq_ports.c:114`, `:325` |
| `SUBSCRIBE_PORT` | `0x40505330` | `snd_seq_connect_from` (`seqmid.c:130`), called by `alsamidiinport.cpp:177` and `aseqdump.c:130` | `seqd_kernel.c:948`, `:450` | `seq_clientmgr.c:1479`, `seq_ports.c:574` |
| `UNSUBSCRIBE_PORT` | `0x40505331` | `snd_seq_disconnect_to` (`seqmid.c:211`), called by `alsamidiinport.cpp:201` | `seqd_kernel.c:968`, `:478` | `seq_clientmgr.c:1525`, `seq_ports.c:618` |
| `QUERY_SUBS` | `0xc058534f` | `aconnect -l` subscriber lists, `aconnect.c:116` | `seqd_kernel.c:989` | `seq_clientmgr.c:1980` |
| `QUERY_NEXT_CLIENT` | `0xc0bc5351` | device enumeration `alsamidiinport.cpp:102`, `aconnect.c:162`, and `snd_seq_parse_address` (`seqmid.c:475`) for `aseqdump -p` (`aseqdump.c:105`) | `seqd_kernel.c:1028` | `seq_clientmgr.c:2045` |
| `QUERY_NEXT_PORT` | `0xc0a85352` | device enumeration `alsamidiinport.cpp:112`, `aconnect.c:169` | `seqd_kernel.c:1050` | `seq_clientmgr.c:2073` |

Notes on individual requests:

- **`PVERSION`** answers 1.0.2 (`src/seqemu/seqd.h:35`). alsa-lib sends
  `USER_PVERSION` only to a kernel that reports at least 1.0.3
  (`seq_hw.c:553-556`), so no client ever enters the UMP code path. At 1.0.2,
  alsa-lib still reads `card` and `pid` from client info (`seq_hw.c:117`,
  `:448`), so `aconnect -l` shows `pid=`.
- **`RUNNING_MODE`**: alsa-lib ignores the result, but without it every open
  would count as an unimplemented request.
- **`CREATE_PORT`** is kernel-faithful: `set_port_info` stores direction,
  UMP group and IS_MIDI1, and fills in the default direction
  (`seq_ports.c:351-365`). A second UMP endpoint port gets `EBUSY`
  (`seq_clientmgr.c:1312`). Each new port is announced as `PORT_START`.
- **`SUBSCRIBE_PORT`** applies the kernel's permission checks
  (`seq_clientmgr.c:1427`) and broadcasts `PORT_SUBSCRIBED` on System:1.
- **`UNSUBSCRIBE_PORT`**: MuseScore's call names the reverse connection, from
  its own port to Browser MIDI. Browser MIDI is not writable, so the kernel
  answers `EPERM`, and so does seqd. MuseScore's real connection ends when
  `snd_seq_close` deletes its port.
- **`QUERY_SUBS`**: aseqdump and MuseScore never call it.
- **`QUERY_NEXT_CLIENT`** and **`QUERY_NEXT_PORT`**: MuseScore lists a port as
  an input device when its capabilities include `READ|SUBS_READ` and its type
  includes `SOFTWARE` or `HARDWARE` (`alsamidiinport.cpp:78-80`, `:115`).
  Browser MIDI is created to match. As outputs, MuseScore lists ports with
  `WRITE|SUBS_WRITE` (`alsamidioutport.cpp:78`). No port in the emulation
  qualifies, so MuseScore never opens an output connection.

All other requests in the kernel's table (`seq_clientmgr.c:2235-2268`), and
the two UMP requests, are answered with `ENOTTY`. Each one is logged by name
and counted as unimplemented. That covers:

- `USER_PVERSION`, `SYSTEM_INFO`, `GET_CLIENT_UMP_INFO`, `SET_CLIENT_UMP_INFO`;
- `DELETE_PORT`, `GET_PORT_INFO`, `SET_PORT_INFO`, `GET_SUBSCRIPTION`;
- every queue request, `GET_CLIENT_POOL`, `SET_CLIENT_POOL`, `REMOVE_EVENTS`.

Requests outside the table get `ENOTTY` as well, as the kernel answers them,
and are counted as unknown. seqd checks requests in the same order as the
kernel's `snd_seq_ioctl()` (`seq_clientmgr.c:2271`): unknown, then
unimplemented, then an unreadable argument (`EFAULT`), then the handler.

## Kernel UAPI mapping

seqd compiles against the kernel's `<sound/asequencer.h>` (Debian's
`linux-libc-dev`) and uses its structures directly. The library and the test
static-assert the event size as well. Both x86_64 and aarch64 are LP64, and
both use the asm-generic `_IOC` encoding, so the sizes and request numbers
below hold on both.

| UAPI (`include/uapi/sound/asequencer.h`) | Checked size or offset | Assert |
|---|---|---|
| `struct snd_seq_event` (`:271`) | 28; `time` @4, `source` @12, `dest` @14, `data` @16 | `seqd_kernel.c:39-43`, `libseqemu.c:54`, `seqemu_test.c:37` |
| `struct snd_seq_addr` (`:142`) | 2 | `seqd_kernel.c:44` |
| `struct snd_seq_running_info` (`:324`) | 16 | `seqd_kernel.c:45` |
| `struct snd_seq_client_info` (`:353`) | 188; `reserved` @140 | `seqd_kernel.c:46-47` |
| `struct snd_seq_port_info` (`:472`) | 168; `kernel` @96, `time_queue` @108 | `seqd_kernel.c:48-50` |
| `struct snd_seq_port_subscribe` (`:570`) | 80 | `seqd_kernel.c:51` |
| `struct snd_seq_query_subs` (`:584`) | 88; `flags` @20 | `seqd_kernel.c:52-53` |
| request numbers (`:612-649`) | the 11 values above | `seqd_kernel.c:54-64` |
| `SNDRV_SEQ_VERSION` (`:13`) | same major and minor as seqd's 1.0.2 | `seqd_kernel.c:66` |

The table below maps each kernel object to its counterpart in seqd. Where a
row names a kernel function, seqd implements a function of the same name with
the same behaviour.

| Kernel (v6.12) | seqd |
|---|---|
| `struct snd_seq_client` (`seq_clientmgr.h`) | `struct seqd_client`, `seqd_kernel.c:89` |
| `struct snd_seq_client_port` (`seq_ports.h`) | `struct seqd_port`, `seqd_kernel.c:72` |
| per-port subscriber lists (`seq_ports.h`) | one ordered list of `struct seqd_subscription`, `seqd_kernel.c:121` |
| client input FIFO (`seq_fifo.c`) | a per-client `SOCK_SEQPACKET` socket pair, one event per packet; `enqueue_event`, `seqd_kernel.c:193` |
| `snd_seq_open` (`seq_clientmgr.c:324`) | `seqd_client_open`, `seqd_kernel.c:731`: the lowest free client number from 128 |
| `snd_seq_release` (`seq_clientmgr.c:382`) | `seqd_client_close`, `seqd_kernel.c:763`: `PORT_EXIT` for each port, then `CLIENT_EXIT` |
| `snd_seq_read` (`seq_clientmgr.c:417`) | `device_read`, `libseqemu.c:719` |
| `snd_seq_write` (`seq_clientmgr.c:992`) | refused with `ENOSYS`: `seqd_client_write`, `seqd_kernel.c:1190` |
| `snd_seq_kernel_client_dispatch` (`seq_clientmgr.c:2475`) | `kernel_dispatch` and `seqd_browser_midi_dispatch`, `seqd_kernel.c:1273` |
| System client (`seq_system.c:108-150`) | `seqd_kernel_init`, `seqd_kernel.c:1224` |
| `get_client_info` (`seq_clientmgr.c:1219`) | `seqd_kernel.c:695` |
| `snd_seq_get_port_info` (`seq_ports.c:371`) | `seqd_kernel.c:597` |
| `clear_subscriber_list` (`seq_ports.c:212`) | `seqd_kernel.c:502` |

Notes on the table:

- **System client.** Timer (0:0) has caps `WRITE|READ|SUBS_READ`, so its
  direction is bidirectional. Announce (0:1) has caps `READ|SUBS_READ`.
- **`snd_seq_kernel_client_dispatch`.** Events are dispatched directly:
  queue `SNDRV_SEQ_QUEUE_DIRECT`, time zero.
- **`get_client_info`.** `card` is -1. `pid` is the opener's pid, or -1 for
  System.

## Known limits

These limits are deliberate. Each one is either reported when it happens, or
lies outside what MuseScore does.

- **Clients cannot send events.** `write()` fails with `ENOSYS`, and the
  refusal is logged and counted. MuseScore's MIDI output never connects (see
  `QUERY_NEXT_PORT` above).
- **No queues, timers, tempo or UMP/MIDI 2.0.** Delivery is direct. The Timer
  port exists only because it is part of the System client's listing.
- **Overflow is reported differently.** The client's queue is its event
  socket, and seqd finds the queue full when its own send fails. When that
  happens, seqd drops the new event, logs the drop and counts it. The events
  already queued stay readable.

  The kernel behaves differently: it empties the whole FIFO and fails that
  client's next `read()` with `ENOSPC` (`seq_clientmgr.c:443-447`). seqd
  cannot report the overflow on the event socket itself, because the queue
  is full and the reader reads it in order.

  MuseScore ignores the result of `snd_seq_event_input()`
  (`alsamidiinport.cpp:275`). So the only difference it sees is which events
  are lost: under the kernel, everything queued; under seqd, only the events
  that did not fit.
- **Duplicated descriptors are refused.** `dup()`, `dup2()`, `dup3()` and
  `F_DUPFD` fail with `ENOTSUP`. alsa-lib does not duplicate the device.
- **A child process cannot make requests on an inherited descriptor.** After
  `fork()`, the child can read events from an inherited descriptor, but its
  requests fail with `ENOTSUP` and a message. Only the process that opened
  the device can make them.
- **A descriptor closed behind the library's back is noticed late.** If a
  descriptor is closed without `close()` (`close_range`, `closefrom`, a raw
  syscall), the library notices on its next use of that descriptor number,
  or seqd notices when the process exits.
- **A silent seqd breaks the descriptor.** If seqd has not answered within 2
  seconds, or has gone away, every further request on that descriptor fails
  with `ENODEV`, and the library says why once. The descriptor never reports
  end of file. This matters because alsa-lib's `snd_seq_event_input()` would
  return a stale event after a 0-byte read.
- **Capacity:**
  - 64 dynamic client numbers (128-191);
  - 254 ports per client;
  - 256 control connections and 32 feeders per seqd;
  - 64 open sequencer descriptors per process.

  Reaching a limit fails with the kernel's error, and seqd logs it.

### Restarts

If seqd restarts, the open descriptors stop answering: requests fail with
`ENODEV`, and no events arrive. The new seqd gives Browser MIDI the next
client number. The sequence is then:

1. MuseScore's device id is `index:client:port` (`miditypes.h:141`).
   MuseScore polls the device list, sees the old id disappear, and
   disconnects (`alsamidiinport.cpp:50-62`).
2. `checkConnection` (`notationscene/internal/midiinputoutputcontroller.cpp`)
   then connects to the first available device, which is the new Browser
   MIDI.

If the number stayed the same, the old, broken connection would look
current to MuseScore.

## Re-verifying on an upgrade

Repeat these checks when MuseScore, alsa-lib or the kernel headers change:

1. **MuseScore.** Diff `src/framework/midi/internal/platform/lin/` against
   v4.7.8. Look for new `snd_seq_*` calls, and check the device filter in
   `availableDevices()`. If `AlsaMidiInPort::disconnect()` now calls `stop()`
   before `snd_seq_close()` (issue 35998 fixed), remove
   `libseqemu_guard.c` and its tests. Grep the whole tree for `snd_seq_` to find new
   sequencer users, such as fluidsynth's ALSA driver being added to
   `fluidsynth.cmake`.
2. **alsa-lib.** Diff `src/seq/seq_hw.c` (`snd_seq_hw_open`) and
   `src/seq/seqmid.c` against v1.2.14. Check whether `snd_seq_hw_open` issues
   a new request, and whether a version gate (1.0.2/1.0.3) moved. Diff
   `snd_seq_close()` and `snd_seq_event_input()` in `src/seq/seq.c` too:
   `libseqemu_guard.c` relies on the handle's descriptor being its only
   connection, and on reads going through `snd_seq_event_input()`.
3. **Kernel headers.** Build: every static assert in
   `src/seqemu/seqd_kernel.c:39-66` must still hold. A new
   `SNDRV_SEQ_VERSION` major or minor fails the build on purpose.
4. **Tests.** Run `make -C src/seqemu test`.
5. **Production.** Run MuseScore against seqd and check the exit line. All
   four counters must be 0. Any unimplemented or unknown request that is
   logged is new behaviour that needs a handler, or a reason why the kernel's
   answer is not needed.
