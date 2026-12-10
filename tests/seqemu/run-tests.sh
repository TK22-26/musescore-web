#!/bin/bash
# Tests for the userspace ALSA sequencer (src/seqemu): libseqemu.so, seqd
# and the feeder protocol, driven through the real alsa-lib, aconnect and
# aseqdump.
#
#   run-tests.sh <build-directory>
#
# The build directory holds seqd, libseqemu.so and seqemu-test (make -C
# src/seqemu test builds them and runs this). Needs aconnect and aseqdump
# (alsa-utils), nm (binutils) and timeout (coreutils). Every phase starts a
# fresh seqd in its own directory. Exits 0 when every check passed; otherwise
# prints "run-tests: FAIL in <phase>: ..." followed by that phase's logs and
# exits 1.
set -Eeuo pipefail
shopt -s inherit_errexit

if [ $# -ne 1 ]; then
	echo "usage: run-tests.sh <build-directory>" >&2
	exit 2
fi
BUILD=$(cd "$1" && pwd)
LIB=$BUILD/libseqemu.so
SEQD=$BUILD/seqd
TEST=$BUILD/seqemu-test

WORK=$(mktemp -d "${TMPDIR:-/tmp}/seqemu-test.XXXXXX")
PHASE=setup
BACKGROUND=()
SEQD_RUN=0
SEQD_PID=
SEQD_DIR=
SEQD_LOG=
BM=
WAIT_STATUS=
TEST_OUT=
DIR=
NUMBER=

cleanup() {
	local pid
	for pid in "${BACKGROUND[@]}"; do
		kill -KILL "$pid" 2>/dev/null || true
	done
	rm -rf "$WORK"
}
trap cleanup EXIT

fail() {
	local f
	echo "run-tests: FAIL in $PHASE: $*" >&2
	for f in "$WORK/$PHASE".*; do
		[ -e "$f" ] || continue
		echo "----- ${f##*/}" >&2
		cat "$f" >&2
	done
	exit 1
}
trap 'fail "line $LINENO: \"$BASH_COMMAND\" failed"' ERR

say() {
	echo "run-tests: $*"
}

phase() {
	PHASE=$1
	say "$PHASE"
}

for f in "$LIB" "$SEQD" "$TEST"; do
	[ -f "$f" ] || fail "$f is missing; run make -C src/seqemu test"
done
for tool in aconnect aseqdump nm timeout; do
	command -v "$tool" >/dev/null || fail "$tool is not installed"
done

expect_text() {
	grep -qF -- "$2" "$1" || fail "${1##*/} does not contain: $2"
}

expect_line() {
	grep -qxF -- "$2" "$1" || fail "${1##*/} does not contain the line: $2"
}

count_text() {
	grep -cF -- "$2" "$1" || true
}

forget_background() {
	local keep=() pid
	for pid in "${BACKGROUND[@]}"; do
		[ "$pid" = "$1" ] || keep+=("$pid")
	done
	BACKGROUND=("${keep[@]}")
}

# wait_pid <pid> <seconds> <what>: waits for a background child; sets WAIT_STATUS.
wait_pid() {
	local pid=$1 seconds=$2 what=$3 state i
	for ((i = 0; i < seconds * 20; i++)); do
		state=$(sed -n 's/^[0-9]* (.*) \([A-Za-z]\) .*/\1/p' "/proc/$pid/stat" 2>/dev/null || true)
		if [ -z "$state" ] || [ "$state" = Z ]; then
			WAIT_STATUS=0
			wait "$pid" || WAIT_STATUS=$?
			forget_background "$pid"
			return 0
		fi
		sleep 0.05
	done
	fail "$what (pid $pid) did not exit within $seconds s"
}

# wait_file <path> <seconds> <what>
wait_file() {
	local i
	for ((i = 0; i < $2 * 20; i++)); do
		[ -e "$1" ] && return 0
		sleep 0.05
	done
	fail "$3 did not get ready within $2 s"
}

# start_seqd <directory>: starts seqd there and waits until it is ready; sets BM to Browser MIDI's client.
start_seqd() {
	local i
	SEQD_DIR=$1
	SEQD_RUN=$((SEQD_RUN + 1))
	SEQD_LOG=$WORK/$PHASE.seqd-$SEQD_RUN.log
	: >"$SEQD_LOG"
	"$SEQD" "$SEQD_DIR" 2>"$SEQD_LOG" &
	SEQD_PID=$!
	BACKGROUND+=("$SEQD_PID")
	for ((i = 0; i < 100; i++)); do
		BM=$(sed -n "s|^\[seqd\] ready in $SEQD_DIR: Browser MIDI is client \([0-9][0-9]*\) (generation [0-9][0-9]*)\$|\1|p" "$SEQD_LOG")
		[ -n "$BM" ] && return 0
		kill -0 "$SEQD_PID" 2>/dev/null || fail "seqd exited during startup"
		sleep 0.05
	done
	fail "seqd did not report ready within 5 s"
}

# stop_seqd <unimplemented ioctls> <unknown ioctls> <refused writes> <dropped events>
stop_seqd() {
	kill -TERM "$SEQD_PID"
	wait_pid "$SEQD_PID" 10 seqd
	[ "$WAIT_STATUS" -eq 0 ] || fail "seqd exited with status $WAIT_STATUS after SIGTERM"
	[ ! -e "$SEQD_DIR/control.sock" ] || fail "seqd left control.sock behind"
	[ ! -e "$SEQD_DIR/feeder.sock" ] || fail "seqd left feeder.sock behind"
	expect_line "$SEQD_LOG" "[seqd] exiting on SIGTERM: unimplemented sequencer ioctls: $1, unknown ioctls: $2, refused writes: $3, dropped events: $4"
}

# new_dir <name>: creates $WORK/<name> with mode 700 and sets DIR to it.
new_dir() {
	DIR=$WORK/$1
	mkdir -m 700 "$DIR"
}

# run_test <log-name> <seqemu-test arguments...>: runs it against the current seqd; TEST_OUT is its output.
run_test() {
	local name=$1 status=0
	shift
	TEST_OUT=$WORK/$PHASE.$name.log
	LD_PRELOAD=$LIB MSW_SEQEMU_DIR=$SEQD_DIR timeout 120 "$TEST" "$@" >"$TEST_OUT" 2>&1 || status=$?
	[ "$status" -eq 0 ] || fail "seqemu-test $* exited with status $status"
}

# printed_number <prefix>: sets NUMBER to the number seqemu-test printed after <prefix> on a line of its own.
printed_number() {
	NUMBER=$(sed -n "s/^$1\([0-9][0-9]*\)\$/\1/p" "$TEST_OUT")
	[ -n "$NUMBER" ] || fail "${TEST_OUT##*/} has no line '$1<number>'"
}

# ----------------------------------------------------------------------
phase exports
symbols=$(nm -D --defined-only "$LIB" | awk '$2 == "T" { print $3 }')
for s in open open64 openat openat64 __open_2 __open64_2 __openat_2 __openat64_2 \
	ioctl close read write dup dup2 dup3 fcntl fcntl64 \
	snd_seq_open snd_seq_open_lconf snd_seq_connect_from snd_seq_event_input snd_seq_close; do
	grep -qxF "$s" <<<"$symbols" || fail "libseqemu.so does not define $s"
done
for s in say resolve; do
	! grep -qxF "$s" <<<"$symbols" || fail "libseqemu.so exports its internal $s"
done

# ----------------------------------------------------------------------
phase cli
# expect_exit <status> <text in the output> <seqd arguments...>
expect_exit() {
	local want=$1 text=$2 status=0 out=$WORK/$PHASE.out.log
	shift 2
	timeout 10 "$SEQD" "$@" >"$out" 2>&1 || status=$?
	[ "$status" -eq "$want" ] || fail "seqd $* exited with status $status, not $want"
	expect_text "$out" "$text"
}
expect_exit 2 "[seqd] usage: seqd <directory>"
expect_exit 2 "[seqd] usage: seqd <directory>" a b
expect_exit 1 'the directory "relative/dir" is not an absolute path' relative/dir
expect_exit 1 "cannot use the directory $WORK/missing: No such file or directory" "$WORK/missing"
new_dir open
chmod 777 "$DIR"
expect_exit 1 "$DIR is writable by its group or by others (mode 0777)" "$DIR"
new_dir badgen
echo abc >"$DIR/generation"
expect_exit 1 "$DIR/generation does not hold a decimal number" "$DIR"
new_dir twice
start_seqd "$DIR"
expect_exit 1 "another seqd is already running in $SEQD_DIR" "$SEQD_DIR"
stop_seqd 0 0 0 0

# ----------------------------------------------------------------------
phase absent
# absent_case <expected libseqemu line> <env arguments...>
absent_case() {
	local text=$1 status=0 out=$WORK/$PHASE.out.log n
	shift
	env "$@" LD_PRELOAD="$LIB" timeout 30 "$TEST" absent >"$out" 2>&1 || status=$?
	[ "$status" -eq 0 ] || fail "seqemu-test absent exited with status $status"
	n=$(count_text "$out" "libseqemu: $text")
	[ "$n" -eq 1 ] || fail "expected 'libseqemu: $text' once, found it $n times"
}
absent_case "MSW_SEQEMU_DIR is not set, so there is no sequencer daemon (seqd) to connect to; opening /dev/snd/seq fails with ENODEV" -u MSW_SEQEMU_DIR
absent_case "MSW_SEQEMU_DIR is empty, so there is no sequencer daemon (seqd) to connect to" MSW_SEQEMU_DIR=
absent_case 'MSW_SEQEMU_DIR="relative" is not an absolute path' MSW_SEQEMU_DIR=relative
new_dir empty
absent_case "cannot reach seqd at $DIR/control.sock: No such file or directory; opening /dev/snd/seq fails with ENODEV" MSW_SEQEMU_DIR="$DIR"

# ----------------------------------------------------------------------
phase musescore
new_dir musescore
start_seqd "$DIR"
run_test client musescore "$BM" "$SEQD_PID"
stop_seqd 0 0 0 0
expect_text "$SEQD_LOG" "(MuseScore) port 0 subscribed to Browser MIDI"
expect_text "$SEQD_LOG" "(MuseScore) port 0 was deleted, ending its connection from Browser MIDI"
expect_text "$SEQD_LOG" "closed after 15 messages: closed by the feeder (end of stream, or an empty packet); released 1 held notes and the sustain pedal on 1 channels"

# ----------------------------------------------------------------------
phase ioctls
new_dir ioctls
start_seqd "$DIR"
run_test client ioctls
stop_seqd 1 3 1 0
expect_text "$SEQD_LOG" "SNDRV_SEQ_IOCTL_SYSTEM_INFO (0xc0305302) is not implemented by seqd; answered ENOTTY"
expect_text "$SEQD_LOG" "ioctl 0x0000541b is not a sequencer ioctl; answered ENOTTY"
expect_text "$SEQD_LOG" "write() of 28 bytes refused with ENOSYS"
expect_text "$TEST_OUT" "libseqemu: dup() on descriptor"

# ----------------------------------------------------------------------
phase announce
new_dir announce
start_seqd "$DIR"
run_test client announce "$BM"
stop_seqd 0 0 0 0
expect_text "$SEQD_LOG" "port 0 was deleted, ending its connection from Browser MIDI"

# ----------------------------------------------------------------------
phase feeder
new_dir feeder
start_seqd "$DIR"
run_test client feeder "$BM"
stop_seqd 0 0 0 0
for reason in \
	"closed by the feeder (end of stream, or an empty packet)" \
	"note on (status 0x90) needs 3 bytes, the packet has 1 (packet: 90)" \
	"packet of 4 bytes: a packet holds one MIDI channel message of 2 or 3 bytes (packet: 90 3c 64 00)" \
	"byte 0 is 0x3c, which is not a status byte (running status is not accepted) (packet: 3c 64)" \
	"data byte 1 is 0x80; data bytes must be below 0x80 (packet: 90 80 64)" \
	"data byte 2 is 0x80; data bytes must be below 0x80 (packet: 90 3c 80)" \
	"status 0xf8 is a system message; only channel voice messages (status 0x80-0xef) are accepted (packet: f8)" \
	"status 0xf0 is a system message; only channel voice messages (status 0x80-0xef) are accepted (packet: f0 7e f7)" \
	"status 0xf2 is a system message; only channel voice messages (status 0x80-0xef) are accepted (packet: f2 00 00)" \
	"program change (status 0xc0) needs 2 bytes, the packet has 3 (packet: c0 05 06)" \
	"control change (status 0xb0) needs 3 bytes, the packet has 2 (packet: b0 07)" \
	"packet of 17 bytes: a packet holds one MIDI channel message of 2 or 3 bytes (packet: 90 3c 64 90 3c 64 90 3c 64 90 3c 64 90 3c 64 90 ...)"; do
	expect_text "$SEQD_LOG" "closed after 1 messages: $reason; released 1 held notes and the sustain pedal on 0 channels"
done

# ----------------------------------------------------------------------
phase rate
new_dir rate
start_seqd "$DIR"
run_test client rate "$BM"
stop_seqd 0 0 0 0
printed_number "RATE-DELIVERED "
delivered=$NUMBER
expect_text "$SEQD_LOG" "closed after $delivered messages: more than 1000 messages per second (beyond a burst of 1000); released $((delivered % 2)) held notes"
expect_text "$SEQD_LOG" "closed after 1250 messages: closed by the feeder"

# ----------------------------------------------------------------------
phase capacity
new_dir capacity
start_seqd "$DIR"
run_test client capacity "$BM"
printed_number "DROPPED "
dropped=$NUMBER
stop_seqd 0 0 0 "$dropped"
expect_text "$SEQD_LOG" "(stalled) is not reading events: its queue is full, so events for it are dropped until it reads"
expect_text "$SEQD_LOG" "(stalled) is reading events again; $dropped events were dropped while its queue was full"

# ----------------------------------------------------------------------
phase blocking
new_dir blocking
start_seqd "$DIR"
run_test client blocking "$BM"
stop_seqd 0 0 0 0

# ----------------------------------------------------------------------
phase closed-handles
# expect_said_once <text>: the test's output holds exactly one libseqemu line, and it contains <text>
expect_said_once() {
	local n
	n=$(count_text "$TEST_OUT" "libseqemu: ")
	[ "$n" -eq 1 ] || fail "${TEST_OUT##*/} holds $n libseqemu lines, not 1"
	expect_text "$TEST_OUT" "$1"
}
late="after its snd_seq_close(); answered EBADFD, as is every later call on it"
new_dir closed
start_seqd "$DIR"
run_test while-reading close-while-reading "$BM"
expect_said_once "libseqemu: snd_seq_event_input() on sequencer client 129 $late"
run_test during-read close-during-read "$BM"
expect_said_once "libseqemu: snd_seq_event_input() on sequencer client 129 $late"
run_test device-lists device-lists
[ "$(count_text "$TEST_OUT" "libseqemu: ")" -eq 0 ] || fail "device-lists made libseqemu say something"
stop_seqd 0 0 0 0
expect_text "$SEQD_LOG" "(MuseScore) port 0 subscribed to Browser MIDI"
expect_text "$SEQD_LOG" "(blocked) port 0 subscribed to Browser MIDI"

# ----------------------------------------------------------------------
phase alsa-utils
new_dir utils
start_seqd "$DIR"
[ "$BM" -eq 128 ] || fail "Browser MIDI is client $BM in a fresh directory, not 128"
for sock in control.sock feeder.sock; do
	[ "$(stat -c '%a %F' "$SEQD_DIR/$sock")" = "600 socket" ] ||
		fail "$sock is '$(stat -c '%a %F' "$SEQD_DIR/$sock")', not '600 socket'"
done

hold_ready=$WORK/hold.ready
LD_PRELOAD=$LIB MSW_SEQEMU_DIR=$SEQD_DIR "$TEST" hold "$BM" "$hold_ready" >"$WORK/$PHASE.hold.log" 2>&1 &
hold_pid=$!
BACKGROUND+=("$hold_pid")
wait_file "$hold_ready" 10 "the MuseScore-like client"

LD_PRELOAD=$LIB MSW_SEQEMU_DIR=$SEQD_DIR aseqdump -p "Browser MIDI" >"$WORK/$PHASE.aseqdump.out" 2>"$WORK/$PHASE.aseqdump.log" &
dump_pid=$!
BACKGROUND+=("$dump_pid")
run_test wait-readers wait-readers "$BM" 2
run_test find-holder find-client MuseScore
printed_number ""
[ "$NUMBER" -eq 129 ] || fail "the MuseScore-like client is client $NUMBER, not 129"
run_test find-aseqdump find-client aseqdump
printed_number ""
[ "$NUMBER" -eq 130 ] || fail "aseqdump is client $NUMBER, not 130"

# aconnect -l: the formats are aconnect.c's print_port() and list_each_subs()
status=0
LD_PRELOAD=$LIB MSW_SEQEMU_DIR=$SEQD_DIR timeout 30 aconnect -l >"$WORK/$PHASE.aconnect.out" 2>"$WORK/$PHASE.aconnect.log" || status=$?
[ "$status" -eq 0 ] || fail "aconnect -l exited with status $status"
{
	printf "client %d: '%s' [type=%s" 0 System kernel
	printf ']\n'
	printf "  %3d '%-16s'\n" 0 Timer
	printf "  %3d '%-16s'\n" 1 Announce
	printf "client %d: '%s' [type=%s" "$BM" "Browser MIDI" user
	printf ',pid=%d' "$SEQD_PID"
	printf ']\n'
	printf "  %3d '%-16s'\n" 0 "Browser MIDI"
	printf '\t%s: ' "Connecting To"
	printf '%d:%d' 129 0
	printf ', '
	printf '%d:%d' 130 0
	printf '\n'
	printf "client %d: '%s' [type=%s" 129 MuseScore user
	printf ',pid=%d' "$hold_pid"
	printf ']\n'
	printf "  %3d '%-16s'\n" 0 "MuseScore Input Port"
	printf '\t%s: ' "Connected From"
	printf '%d:%d\n' "$BM" 0
	printf "client %d: '%s' [type=%s" 130 aseqdump user
	printf ',pid=%d' "$dump_pid"
	printf ']\n'
	printf "  %3d '%-16s'\n" 0 aseqdump
	printf '\t%s: ' "Connected From"
	printf '%d:%d\n' "$BM" 0
} >"$WORK/$PHASE.aconnect.expected"
diff -u "$WORK/$PHASE.aconnect.expected" "$WORK/$PHASE.aconnect.out" >"$WORK/$PHASE.aconnect.diff" ||
	fail "aconnect -l differs from the expected listing"

# aseqdump: the formats are aseqdump.c's main() and dump_event() in its default raw view
run_test feed feed 90:3c:64 80:3c:40 99:24:01 99:24:00 a3:40:7f b5:07:64 c0:05 d1:30 e2:00:00 e2:00:40 e2:7f:7f
dump_line() {
	local format=$1
	shift
	printf '%3d:%-3d ' "$BM" 0
	# shellcheck disable=SC2059 # the format is aseqdump's
	printf "$format" "$@"
}
{
	printf 'Waiting for data.'
	printf ' Press Ctrl+C to end.\n'
	printf 'Source  %sEvent                  Ch  Data\n' ''
	dump_line 'Note on                %2d, note %d, velocity %s\n' 0 60 100
	dump_line 'Note off               %2d, note %d, velocity %s\n' 0 60 64
	dump_line 'Note on                %2d, note %d, velocity %s\n' 9 36 1
	dump_line 'Note off               %2d, note %d\n' 9 36
	dump_line 'Polyphonic aftertouch  %2d, note %d, value %s\n' 3 64 127
	dump_line 'Control change         %2d, controller %d, value %d\n' 5 7 100
	dump_line 'Program change         %2d, program %d\n' 0 5
	dump_line 'Channel aftertouch     %2d, value %s\n' 1 48
	dump_line 'Pitch bend             %2d, value %s\n' 2 -8192
	dump_line 'Pitch bend             %2d, value %s\n' 2 0
	dump_line 'Pitch bend             %2d, value %s\n' 2 8191
} >"$WORK/$PHASE.aseqdump.expected"
expected_lines=$(wc -l <"$WORK/$PHASE.aseqdump.expected")
for ((i = 0; i < 100; i++)); do
	[ "$(wc -l <"$WORK/$PHASE.aseqdump.out")" -ge "$expected_lines" ] && break
	sleep 0.05
done
kill -TERM "$dump_pid"
wait_pid "$dump_pid" 10 aseqdump
[ "$WAIT_STATUS" -eq 0 ] || fail "aseqdump exited with status $WAIT_STATUS after SIGTERM"
diff -u "$WORK/$PHASE.aseqdump.expected" "$WORK/$PHASE.aseqdump.out" >"$WORK/$PHASE.aseqdump.diff" ||
	fail "aseqdump's output differs from the expected events"

kill -TERM "$hold_pid"
wait_pid "$hold_pid" 10 "the MuseScore-like client"
[ "$WAIT_STATUS" -eq 0 ] || fail "the MuseScore-like client exited with status $WAIT_STATUS"
stop_seqd 0 0 0 0

# ----------------------------------------------------------------------
phase replug
new_dir replug
replug_dir=$DIR
start_seqd "$replug_dir"
[ "$BM" -eq 128 ] || fail "the first start made Browser MIDI client $BM, not 128"
stop_seqd 0 0 0 0
start_seqd "$replug_dir"
[ "$BM" -eq 129 ] || fail "the second start made Browser MIDI client $BM, not 129"
run_test find find-client "Browser MIDI"
printed_number ""
[ "$NUMBER" -eq 129 ] || fail "the sequencer lists Browser MIDI as client $NUMBER, not 129"
stop_seqd 0 0 0 0
[ "$(cat "$replug_dir/generation")" = 2 ] || fail "the generation file holds '$(cat "$replug_dir/generation")', not 2"

# ----------------------------------------------------------------------
phase shutdown
new_dir shutdown
start_seqd "$DIR"
shutdown_ready=$WORK/shutdown.ready
LD_PRELOAD=$LIB MSW_SEQEMU_DIR=$SEQD_DIR "$TEST" release-on-shutdown "$BM" "$shutdown_ready" >"$WORK/$PHASE.client.log" 2>&1 &
client_pid=$!
BACKGROUND+=("$client_pid")
wait_file "$shutdown_ready" 10 "the client holding a note"
stop_seqd 0 0 0 0
expect_text "$SEQD_LOG" "closed after 2 messages: seqd is shutting down; released 1 held notes and the sustain pedal on 1 channels"
wait_pid "$client_pid" 30 "seqemu-test release-on-shutdown"
[ "$WAIT_STATUS" -eq 0 ] || fail "seqemu-test release-on-shutdown exited with status $WAIT_STATUS"
expect_text "$WORK/$PHASE.client.log" "every further request on it fails with ENODEV until it is closed"

PHASE=finished
say "all seqemu tests passed"
