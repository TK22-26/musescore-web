#!/bin/sh
# The smoke test's kernel.core_pattern helper: "|<copy of this file> %P %s %t %E".
# The kernel runs it as root in the host's namespaces for every process that dumps core, inside a
# container or not, with the dump on standard input and the process still present, so its /proc
# entry can be read. It keeps the dump as cores/core.PID beside its own copy, and what is known
# about it in cores/core.PID.info, written when the dump is complete. Arguments: the process's PID
# in the host's namespace, the signal, the time of the dump (seconds since the epoch) and the
# executable's path with each / as ! (in the process's own mount namespace).
set -u
dir="$(dirname "$0")/cores"
pid="$1"
cgroup="$(head -1 "/proc/${pid}/cgroup" 2> /dev/null)"
umask 077  # the dump holds the process's memory
cat > "${dir}/core.${pid}"
umask 022
{
    printf 'pid=%s\n' "${pid}"
    printf 'signal=%s\n' "$2"
    printf 'time=%s\n' "$3"
    printf 'executable=%s\n' "$(printf '%s' "$4" | tr '!' '/')"
    printf 'cgroup=%s\n' "${cgroup}"
} > "${dir}/core.${pid}.info.tmp"
mv "${dir}/core.${pid}.info.tmp" "${dir}/core.${pid}.info"
