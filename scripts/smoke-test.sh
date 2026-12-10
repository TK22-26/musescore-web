#!/usr/bin/env bash
# Runtime, GUI, browser and export gates for a candidate MuseScore Web image.
#
# usage: smoke-test.sh IMAGE RECORD_JSON PLATFORM OUT_DIR
#
# PLATFORM (linux/amd64 or linux/arm64) selects the record's entry for the
# image under test, which must match the host: every gate runs natively.
#
# The candidate is deployed with the repository's own compose.yaml, exactly as
# users deploy it, with a non-default PUID/PGID. It runs twice:
#   1. with the default instance settings: the spare MuseScore started ahead of
#      the first tab carries the per-session gates (links, window, audio, ...),
#      and a first tab must be given it;
#   2. with MUSESCORE_SPARE_INSTANCES=0, MUSESCORE_MAX_INSTANCES=3 and a short
#      MUSESCORE_DETACHED_GRACE: the browser opens, reloads, duplicates and
#      closes tabs while this script checks what runs behind them.
# Every check is a gate: any failure exits non-zero, so the release workflow
# never promotes the image. Diagnostics (container log, window trees,
# screenshots, results.json) are written to OUT_DIR whether the run passes or
# fails.
#
# Requires: docker with compose v2, sudo, python3, jq, node (tests/browser deps
# installed with `npm ci`), curl, openssl and Google Chrome for the browser check.
set -euo pipefail

if [[ $# -ne 4 ]]; then
    echo "usage: smoke-test.sh IMAGE RECORD_JSON PLATFORM OUT_DIR" >&2
    exit 2
fi

IMAGE="$1"
RECORD="$(realpath "$2")"
PLATFORM="$3"
OUT="$(mkdir -p "$4" && realpath "$4")"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

readonly TEST_UID=1234
readonly TEST_GID=1234
readonly PROJECT=musescore-smoke
readonly PORT=3001
readonly ORIGIN="https://127.0.0.1:${PORT}"
readonly SECOND_PROJECT=musescore-smoke-second
readonly SECOND_PORT=3002
readonly APP_BIN=/opt/musescore/bin/mscore4portable
# what PulseAudio reports as a stream's application.process.binary (the executable's name)
readonly APP_BINARY_NAME=mscore4portable
readonly LINK_HANDLER=/usr/local/bin/musescore-web-open-url
readonly LINK_WINDOW='Open in your browser - MuseScore Web'
readonly TOOL=/tmp/msw-instance-tool.py
readonly STATE=/config/.local/state/musescore-web
# phase 2 settings
readonly TABS_MAX=3
readonly TABS_GRACE_SECONDS=20
# the container compose started for PROJECT; set by start_stack
CONTAINER=""
BROWSER_PID=""

VERSION="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["inputs"]["upstream"]["version"])' "${RECORD}")"
APPIMAGE_ARCH="$(python3 -c '
import json, sys
entries = [p for p in json.load(open(sys.argv[1]))["inputs"]["platforms"] if p["platform"] == sys.argv[2]]
if len(entries) != 1:
    sys.exit(f"the record has no single entry for {sys.argv[2]}")
print(entries[0]["appimage_arch"])
' "${RECORD}" "${PLATFORM}")"
COMMIT="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["inputs"]["upstream"]["commit"])' "${RECORD}")"
[[ "${VERSION}" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "bad version in record: ${VERSION}" >&2; exit 2; }

WORK="$(mktemp -d)"
PASSWORD="$(openssl rand -hex 24)"
USERNAME=smoke
RESULTS="${OUT}/results.jsonl"
: > "${RESULTS}"

log() { printf '[smoke %(%H:%M:%S)T] %s\n' -1 "$*"; }

record() {
    # record NAME STATUS DETAIL
    python3 -c 'import json,sys; print(json.dumps({"check": sys.argv[1], "status": sys.argv[2], "detail": sys.argv[3]}))' \
        "$1" "$2" "$3" >> "${RESULTS}"
}

pass() { record "$1" pass "${2:-}"; log "PASS $1 ${2:-}"; }

# a second attempt (scripts/run-smoke-test.sh) says why the first attempt is not the result
if [[ -n "${SMOKE_EARLIER_ATTEMPT:-}" ]]; then
    pass retry "${SMOKE_EARLIER_ATTEMPT}"
fi

fail() {
    record "$1" fail "${2:-}"
    log "FAIL $1 ${2:-}"
    echo "::error title=Smoke test failed: $1::${2:-}"
    exit 1
}

# a command that fails outside an explicit gate check still names itself in the results
unexpected_error() {
    local line="$1" command="$2"
    trap - ERR
    fail unexpected-error "line ${line}: ${command}"
}
trap 'unexpected_error "${LINENO}" "${BASH_COMMAND}"' ERR

compose() {
    docker compose -p "${PROJECT}" --project-directory "${WORK}" -f "${WORK}/compose.yaml" "$@"
}

second_compose() {
    docker compose -p "${SECOND_PROJECT}" --project-directory "${WORK}/second" -f "${WORK}/second/compose.yaml" "$@"
}

# as the application user, in the container (as_root: as root)
as_app() { docker exec -u abc -e HOME=/config "${CONTAINER}" "$@"; }
as_root() { docker exec "${CONTAINER}" "$@"; }
# in_instance ID CMD... : as the application user with the environment of instance ID's session
in_instance() { local id="$1"; shift; as_app python3 -I "${TOOL}" exec "${id}" "$@"; }
# in_instance_detached ID NAME CMD... : the same in the background. What CMD prints, and what the
# tool prints when the instance has no session to run it in, goes to NAME.log in APP_LOGS, a folder
# of the mounted scores that the diagnostics keep (app-logs/).
readonly APP_LOGS=/scores/smoke/out/logs
in_instance_detached() {
    local id="$1" name="$2"; shift 2
    # shellcheck disable=SC2016 # $1 and $@ are the inner shell's
    docker exec -d -u abc "${CONTAINER}" sh -c 'log="$1"; shift; exec "$@" >> "${log}" 2>&1' sh \
        "${APP_LOGS}/${name}.log" python3 -I "${TOOL}" exec "${id}" "$@"
}
# the MuseScore process of instance ID (fails while there is none)
musescore_pid() { as_app python3 -I "${TOOL}" pids "$1" "${APP_BIN}" | tail -1 | grep -E '^[0-9]+$'; }
musescore_running() { musescore_pid "$1" > /dev/null; }
musescore_window() { in_instance "$1" xdotool search --onlyvisible --name 'MuseScore'; }
# the keys instance ID's X server holds down, keycode:keysym separated by spaces; nothing when none
held_keys() { in_instance "$1" python3 -I "${TOOL}" held-keys | paste -sd' '; }
# the newest log of MuseScore in instance ID (MuseScore names each by its start time); fails when none
musescore_log() {
    # shellcheck disable=SC2016 # the inner shell's
    as_app bash -c 'shopt -s nullglob; logs=("$1"/MuseScore_*.log); ((${#logs[@]})) && printf "%s\n" "${logs[-1]}"' \
        bash "${STATE}/instances/$1/data/MuseScore/MuseScore4/logs"
}
instance_env() {
    # instance_env ID VAR -> the value of VAR in instance ID's MuseScore environment
    local pid
    pid="$(musescore_pid "$1")" || return 1
    as_app python3 -I "${TOOL}" environ "${pid}" | sed -n "s/^$2=//p"
}
# a converter run of MuseScore outside every instance, with data and IPC of its own and no display:
# MuseScore sets QT_QPA_PLATFORM=xcb itself unless MU_QT_QPA_PLATFORM is set (src/app/main.cpp), and
# the GTK theme the container names would open the container-wide DISPLAY, where no X server runs
# (every session has its own), and end the process when it cannot
# shellcheck disable=SC2016  # expanded by bash inside the container
scratch_musescore() {
    as_app bash -c 'dir="$(mktemp -d)" && mkdir -p "${dir}/data" "${dir}/tmp" &&
        exec env -u DISPLAY -u WAYLAND_DISPLAY -u QT_QPA_PLATFORMTHEME \
            TMPDIR="${dir}/tmp" XDG_DATA_HOME="${dir}/data" \
            MU_QT_QPA_PLATFORM=offscreen QT_QPA_PLATFORM=offscreen "$@"' scratch \
        timeout 300 /opt/musescore/AppRun "$@"
}

collect_diagnostics() {
    set +e
    if [[ -n "${BROWSER_PID}" ]]; then
        kill "${BROWSER_PID}" 2> /dev/null
    fi
    if [[ -n "${CONTAINER}" ]]; then
        docker logs "${CONTAINER}" > "${OUT}/container.log" 2>&1
        as_app ps -eo user:12,pid,ppid,pgid,etime,args > "${OUT}/processes.txt" 2>&1
        as_app python3 -I "${TOOL}" survey > "${OUT}/processes-survey.tsv" 2>&1
        as_app python3 -I "${TOOL}" listeners > "${OUT}/tcp-listeners.tsv" 2>&1
        api_get /msw/api/instances > "${OUT}/instances.json" 2>&1
        # every instance's own log (its launcher, seqd, the session and what it starts), ended ones included
        mkdir -p "${OUT}/instance-logs"
        as_app sh -c 'cd /run/musescore-web/instances 2>/dev/null && tar -cf - --ignore-failed-read */instance.log' \
            | tar -C "${OUT}/instance-logs" -xf - 2>&1
        local id
        for id in $(jq -r '.instances[]?.id' "${OUT}/instances.json" 2>/dev/null); do
            in_instance "${id}" xwininfo -root -tree > "${OUT}/x11-windows-${id:0:8}.txt" 2>&1
            in_instance "${id}" pactl list sink-inputs > "${OUT}/pulse-sink-inputs-${id:0:8}.txt" 2>&1
            if in_instance "${id}" xwd -root -silent > "${OUT}/x11-root-${id:0:8}.xwd" 2>/dev/null \
                    && command -v convert > /dev/null; then
                convert "xwd:${OUT}/x11-root-${id:0:8}.xwd" "${OUT}/x11-root-${id:0:8}.png" 2>/dev/null \
                    && rm -f "${OUT}/x11-root-${id:0:8}.xwd"
            fi
        done
    fi
    for guard in unwritable unmounted unsupported; do
        if docker inspect "musescore-${guard}" > /dev/null 2>&1; then
            docker logs "musescore-${guard}" > "${OUT}/${guard}-guard.log" 2>&1
        fi
    done
    sudo find "${WORK}/scores" -maxdepth 3 -printf '%u:%g %m %s %p\n' 2>&1 | tee "${OUT}/scores-listing.txt" > /dev/null
    # what the detached starts printed, and MuseScore's own log of every start, by instance
    if sudo test -d "${WORK}/scores/smoke/out/logs"; then
        sudo cp -r "${WORK}/scores/smoke/out/logs" "${OUT}/app-logs"
    fi
    local log rel
    while IFS= read -r -d '' log; do
        rel="${log#"${WORK}/config/.local/state/musescore-web/"}"
        sudo install -D -m 644 "${log}" "${OUT}/musescore-logs/${rel//\//_}"
    done < <(sudo find "${WORK}/config/.local/state/musescore-web" -name 'MuseScore_*.log' -print0 2>/dev/null)
    sudo chown -R "$(id -u):$(id -g)" "${OUT}"
    sudo find "${WORK}/config/.local/state" -maxdepth 6 -printf '%u:%g %m %s %p\n' 2>&1 \
        | tee "${OUT}/state-listing.txt" > /dev/null
    python3 - "${RESULTS}" "${OUT}/results.json" <<'EOF'
import json, sys
checks = [json.loads(line) for line in open(sys.argv[1]) if line.strip()]
json.dump({"passed": all(c["status"] == "pass" for c in checks) and bool(checks), "checks": checks},
          open(sys.argv[2], "w"), indent=2)
EOF
    set -e
}

# Every core dump during the test goes to tests/core-handler.sh, which the kernel runs on the host:
# a dump outlives the container it came from. The dumps are kept in CORES, which cleanup removes;
# what gdb makes of those of the image's processes goes to crashes/ in the diagnostics.
readonly CORES="${WORK}/cores"
OLD_CORE_PATTERN=""
install_core_handler() {
    local pattern
    mkdir -p "${CORES}"
    install -m 755 "${REPO}/tests/core-handler.sh" "${WORK}/core-handler"
    pattern="|${WORK}/core-handler %P %s %t %E"
    (( ${#pattern} < 128 )) || { echo "core pattern too long for the kernel: ${pattern}" >&2; exit 2; }
    OLD_CORE_PATTERN="$(cat /proc/sys/kernel/core_pattern)"
    printf '%s\n' "${pattern}" | sudo tee /proc/sys/kernel/core_pattern > /dev/null
}
restore_core_pattern() {
    [[ -n "${OLD_CORE_PATTERN}" ]] || return 0
    printf '%s\n' "${OLD_CORE_PATTERN}" | sudo tee /proc/sys/kernel/core_pattern > /dev/null
}
# the dumps, one line each: WHERE EXECUTABLE PID SIGNAL TIME FAULT BUILD_ID KNOWN (tests/crashes.py).
# It reads them in a container of the image, which has every file the image's processes had mapped
# at the same path, as root: a dump is root's alone
core_dumps() {
    docker run --rm --network none --user 0:0 --entrypoint /usr/bin/python3 \
        -v "${CORES}:/cores:ro" -v "${REPO}/tests:/tests:ro" "${IMAGE}" \
        -I /tests/crashes.py /cores /tests/known-crashes.json /
}
crash_backtraces() {
    local dumps
    dumps="$(core_dumps)" || { echo "::warning title=Smoke test crashes::cannot read the core dumps"; return 0; }
    [[ -n "${dumps}" ]] || return 0
    mkdir -p "${OUT}/crashes"
    printf '%s\n' "${dumps}" > "${OUT}/crashes/dumps.tsv"
    echo "::warning title=Smoke test crashes::$(wc -l <<< "${dumps}") process(es) dumped core during the test: see crashes/ in the diagnostics"
    awk -F'\t' '$1 != "host" { print $3 "\t" $2 }' <<< "${dumps}" > "${CORES}/image-dumps.tsv"
    [[ -s "${CORES}/image-dumps.tsv" ]] || return 0
    # gdb reads the dumps of the image's processes in a container of the same image, which has every
    # file the process had mapped at the same path
    # shellcheck disable=SC2016 # expanded by the container's bash
    docker run --rm --entrypoint /bin/bash -v "${CORES}:/cores:ro" -v "${OUT}/crashes:/out" "${IMAGE}" -c '
        set -u
        export DEBIAN_FRONTEND=noninteractive
        if ! { apt-get update -qq && apt-get install -y -qq --no-install-recommends gdb; } > /out/gdb-install.log 2>&1; then
            echo "gdb could not be installed (see gdb-install.log)"
            exit 1
        fi
        while IFS="$(printf "\t")" read -r pid exe; do
            timeout 300 gdb -q -batch -nx -ex "set pagination off" -ex "bt 60" -ex "info sharedlibrary" \
                -ex "thread apply all bt 30" "${exe}" "/cores/core.${pid}" > "/out/backtrace-${pid}.txt" 2>&1
        done < /cores/image-dumps.tsv
    ' > "${OUT}/crashes/gdb.log" 2>&1 || echo "::warning title=Smoke test crashes::no backtraces (see crashes/gdb.log)"
    sudo chown -R "$(id -u):$(id -g)" "${OUT}/crashes"
}

cleanup() {
    local status=$?
    trap - ERR
    collect_diagnostics
    compose down --timeout 60 > /dev/null 2>&1 || true
    if [[ -f "${WORK}/second/compose.yaml" ]]; then
        second_compose down --timeout 60 > /dev/null 2>&1 || true
    fi
    docker rm -f musescore-unwritable musescore-unmounted musescore-unsupported > /dev/null 2>&1 || true
    # after the containers end, so a dump on the way out is read as well
    crash_backtraces
    restore_core_pattern
    sudo rm -rf "${WORK}"
    exit "${status}"
}
trap cleanup EXIT
install_core_handler

wait_for() {
    # wait_for DESCRIPTION TIMEOUT_SECONDS COMMAND...
    local description="$1" timeout="$2"
    shift 2
    local deadline=$((SECONDS + timeout))
    until "$@" > /dev/null 2>&1; do
        if ((SECONDS >= deadline)); then
            return 1
        fi
        sleep 2
    done
    log "${description} after $((timeout - (deadline - SECONDS)))s"
}

http_status() {
    # http_status PATH [curl args...] -> the status code for https://127.0.0.1:PORT/PATH
    local path="$1"
    shift
    curl --silent --insecure --max-time 10 --output /dev/null --write-out '%{http_code}' "$@" \
        "${ORIGIN}${path}" || true
}

websocket_status() {
    # websocket_status PATH ORIGIN -> status of an authenticated WebSocket upgrade of PATH
    curl --silent --insecure --http1.1 --max-time 10 --output /dev/null --write-out '%{http_code}' \
        --user "${USERNAME}:${PASSWORD}" \
        -H 'Connection: Upgrade' -H 'Upgrade: websocket' -H 'Sec-WebSocket-Version: 13' \
        -H "Sec-WebSocket-Key: $(openssl rand -base64 16)" -H "Origin: $2" \
        "${ORIGIN}$1" || true
}

api_get() {
    curl --silent --show-error --insecure --max-time 20 --fail-with-body --user "${USERNAME}:${PASSWORD}" \
        "${ORIGIN}$1"
}

api_call() {
    # api_call METHOD PATH [curl args...] -> "STATUS BODY"
    local method="$1" path="$2"
    shift 2
    curl --silent --insecure --max-time 120 --user "${USERNAME}:${PASSWORD}" -X "${method}" \
        -H "Origin: ${ORIGIN}" --write-out ' %{http_code}' "$@" "${ORIGIN}${path}" || true
}

instance_count() { api_get /msw/api/instances | jq '.instances | length'; }
instance_field() {
    # instance_field ID JQ-FILTER -> the filter applied to GET /msw/api/instances/ID
    api_get "/msw/api/instances/$1" | jq -r "$2"
}
instance_state() { instance_field "$1" .state; }
instance_ended() { [[ "$(instance_state "$1")" == "ENDED" ]]; }
container_stopped() { [[ "$(docker inspect --format '{{.State.Running}}' "$1")" == "false" ]]; }

# Pipelines below read their whole input (grep > /dev/null, not grep -q): grep -q exits at the
# first match, and under pipefail the producer's SIGPIPE would turn that match into a failure.
init_done() { docker logs "${CONTAINER}" 2>&1 | grep '\[ls.io-init\] done\.' > /dev/null; }
https_up() { [[ "$(http_status /)" == "401" ]]; }
manager_up() { api_get /msw/api/instances > /dev/null; }

deployment_env() {
    # deployment_env PORT [VAR=value...]: a deployment's .env with the test login and image, its port,
    # and overrides
    local port="$1"
    shift
    echo "MUSESCORE_IMAGE=${IMAGE}"
    echo "PUID=${TEST_UID}"
    echo "PGID=${TEST_GID}"
    echo "TZ=Etc/UTC"
    echo "MUSESCORE_USER=${USERNAME}"
    echo "MUSESCORE_PASSWORD=${PASSWORD}"
    echo "MUSESCORE_PORT=${port}"
    printf '%s\n' "$@"
}

write_env() {
    # write_env [VAR=value...]: the first deployment's .env, with overrides
    deployment_env "${PORT}" "$@" > "${WORK}/.env"
}

start_stack() {
    compose up -d --no-build --pull never "$@"
    CONTAINER="$(compose ps -q musescore)"
    [[ -n "${CONTAINER}" ]] || fail startup "compose started no musescore container"
    wait_for "init finished" 240 init_done || fail startup "container init did not finish within 240s"
    wait_for "web endpoint answering" 120 https_up || fail startup "HTTPS endpoint did not answer 401 within 120s"
    wait_for "session manager answering" 120 manager_up || fail startup "the session manager did not answer within 120s"
    docker cp "${REPO}/tests/instance_tool.py" "${CONTAINER}:${TOOL}"
    as_root chmod 0644 "${TOOL}"
}

ready_spare() {
    # the id of a READY spare instance other than $1 (if given)
    api_get /msw/api/instances \
        | jq -er --arg not "${1:-}" '[.instances[] | select(.spare and .state == "READY" and .id != $not)][0].id'
}

############################################################################
log "candidate ${IMAGE}, MuseScore ${VERSION} (${PLATFORM}, ${APPIMAGE_ARCH})"
image_platform="$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "${IMAGE}")"
[[ "${image_platform}" == "${PLATFORM}" ]] || fail architecture "image is ${image_platform}, expected ${PLATFORM}"

# ---- static image checks --------------------------------------------------
label() { docker image inspect --format "{{ index .Config.Labels \"$1\" }}" "${IMAGE}"; }
[[ "$(label io.github.musescore-web.upstream.version)" == "${VERSION}" ]] \
    || fail labels "upstream version label is '$(label io.github.musescore-web.upstream.version)'"
for name in org.opencontainers.image.source org.opencontainers.image.revision org.opencontainers.image.version \
            org.opencontainers.image.licenses io.github.musescore-web.source-bundle; do
    [[ -n "$(label "${name}")" ]] || fail labels "label ${name} is empty"
done
# no label inherited from the base image may present this as a LinuxServer.io build
attribution="$(docker image inspect --format '{{json .Config.Labels}}' "${IMAGE}" \
    | docker run --rm -i --entrypoint python3 "${IMAGE}" -c '
import json, re, sys
labels = json.load(sys.stdin)
info = json.load(open("/usr/share/doc/musescore-web/build-info.json"))
source, version = labels["org.opencontainers.image.source"], labels["org.opencontainers.image.version"]
created = info["created"]
expected = {
    "org.opencontainers.image.vendor": source,
    "org.opencontainers.image.authors": source,
    "maintainer": source,
    "org.opencontainers.image.ref.name": version,
    "build_version": f"musescore-web {version}",
    "org.opencontainers.image.created": created,
}
problems = [f"{k}={labels.get(k)!r}, expected {v!r}" for k, v in expected.items() if labels.get(k) != v]
if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", created):
    problems.append(f"build-info created {created!r} is not RFC 3339 UTC")
# only the base reference and the non-affiliation statement may name LinuxServer.io
allowed = {"org.opencontainers.image.base.name", "org.opencontainers.image.description"}
problems += [f"{k}={v!r} names LinuxServer.io" for k, v in labels.items()
             if k not in allowed and "linuxserver" in v.lower()]
print("; ".join(problems))
sys.exit(1 if problems else 0)
' 2>&1)" || fail labels "attribution labels: ${attribution}"
pass labels "OCI, upstream and attribution labels correct; no inherited LinuxServer.io attribution"

notice_count="$(docker run --rm -i --entrypoint python3 "${IMAGE}" - "${VERSION}" "${COMMIT}" \
    < "${REPO}/tests/check_image_notices.py" 2>&1)" \
    || fail notices "${notice_count}"
pass notices "license files, build-info.json and ${notice_count} upstream notice files present and unmodified"

arch_description="$(docker run --rm --entrypoint /usr/bin/file "${IMAGE}" -b "${APP_BIN}")"
case "${APPIMAGE_ARCH}" in
    x86_64) expected_arch="x86-64" ;;
    aarch64) expected_arch="ARM aarch64" ;;
    *) fail architecture "unknown architecture ${APPIMAGE_ARCH}" ;;
esac
[[ "${arch_description}" == *"${expected_arch}"* ]] || fail architecture "${APP_BIN}: ${arch_description}"
pass architecture "${expected_arch}"

# ---- phase 1: deploy with the published compose file and default settings ---
cp "${REPO}/compose.yaml" "${WORK}/compose.yaml"
write_env
mkdir -p "${WORK}/config" "${WORK}/scores/smoke/out/logs"
cp "${REPO}/tests/fixtures/"*.musicxml "${WORK}/scores/smoke/"
sudo chown -R "${TEST_UID}:${TEST_GID}" "${WORK}/config" "${WORK}/scores"

start_stack
wait_for "spare instance ready" 180 ready_spare || fail startup "no spare MuseScore instance was ready within 180s"
SPARE="$(ready_spare)"
[[ "$(instance_count)" == "1" ]] || fail startup "expected exactly the spare instance, the manager lists $(api_get /msw/api/instances)"
wait_for "MuseScore running in the spare" 180 musescore_running "${SPARE}" \
    || fail startup "MuseScore did not start in the spare instance within 180s"
wait_for "MuseScore window mapped in the spare" 180 musescore_window "${SPARE}" \
    || fail startup "no visible MuseScore window in the spare instance within 180s"
# the launcher's output reaches the container log and the instance's log as it is written, each
# line marked with the instance
launcher_line="[msw ${SPARE:0:8}] starting the session for /s/${SPARE}/"
# read in full first: grep -q ends at the first match, and docker logs writing on into the closed
# pipe would fail the pipeline (pipefail)
container_log="$(docker logs "${CONTAINER}" 2>&1)"
grep -qxF "${launcher_line}" <<< "${container_log}" \
    || fail startup "the spare's launcher output is not in the container log (expected the line '${launcher_line}')"
as_app grep -qxF "${launcher_line}" "/run/musescore-web/instances/${SPARE}/instance.log" \
    || fail startup "the spare's launcher output is not in its instance.log (expected the line '${launcher_line}')"
# MuseScore renders with software, as the record the manager writes requires (sessiond/profile.py)
spare_log="$(musescore_log "${SPARE}")" || fail startup "the spare's MuseScore wrote no log"
graphics_api="$(as_app grep -o 'Using graphics api: "[a-z0-9]*"' "${spare_log}")" \
    || fail startup "the spare's MuseScore did not log which graphics API it uses (${spare_log})"
[[ "${graphics_api}" == 'Using graphics api: "software"' ]] \
    || fail startup "the spare's MuseScore does not render with software, its log says: ${graphics_api}"
pass startup "init, HTTPS endpoint, session manager, and one spare instance ${SPARE:0:8} showing MuseScore, rendering with software; its launcher's output in the container log and instance.log"

# ---- network exposure, authentication and request origin --------------------
published="$(docker port "${CONTAINER}")"
[[ "${published}" == "3001/tcp -> 127.0.0.1:${PORT}" ]] || fail exposure "unexpected published ports: ${published}"
[[ "$(docker inspect --format '{{.HostConfig.Privileged}}' "${CONTAINER}")" == "false" ]] || fail exposure "container is privileged"
# every instance listens on a Unix socket behind the proxy: nothing but the proxy is on TCP.
# Docker's embedded DNS server, on the networks Compose creates, listens on 127.0.0.11 in the
# container's network namespace; dockerd holds that socket, so no process in the container does.
listeners="$(as_app python3 -I "${TOOL}" listeners | grep -v -P '^\d+\t127\.0\.0\.11\tunknown$')" || true
[[ "$(cut -f1 <<< "${listeners}" | sort -un | xargs)" == "3001" ]] \
    || fail exposure "TCP listeners in the container (port, address, pid, executable, instance): $(tr '\t\n' ' ;' <<< "${listeners}")"
[[ "$(cut -f2,4 <<< "${listeners}")" == $'0.0.0.0\t/usr/sbin/nginx' ]] \
    || fail exposure "port 3001 is not held by the front proxy on 0.0.0.0: $(tr '\t\n' ' ;' <<< "${listeners}")"
pass exposure "only 127.0.0.1:${PORT} published, not privileged; the container listens on TCP 3001 only"

for path in / /msw/api/instances "/s/${SPARE}/"; do
    [[ "$(http_status "${path}")" == "401" ]] || fail auth "${path} answered without credentials"
    [[ "$(http_status "${path}" --user "${USERNAME}:wrong-${PASSWORD}")" == "401" ]] \
        || fail auth "${path} accepted a wrong password"
    [[ "$(http_status "${path}" --user "${USERNAME}:${PASSWORD}")" == "200" ]] \
        || fail auth "${path} refused the configured password"
done
pass auth "/, the instance API and an instance answer 401 without or with wrong credentials, 200 with the password"

# the base image opens the streaming WebSocket to every origin; ours only to the page's own
foreign="$(websocket_status "/s/${SPARE}/api/websockets" https://attacker.example)"
[[ "${foreign}" == "403" ]] || fail origin "WebSocket upgrade from a foreign origin answered ${foreign}, expected 403"
pass origin "authenticated WebSocket upgrade of an instance from a foreign origin refused (403)"

# a cached login is sent with cross-site requests too: the API must refuse to act on them
for headers in "Origin: https://attacker.example" "Sec-Fetch-Site: cross-site|Origin: ${ORIGIN}" "X-No-Origin: 1"; do
    args=()
    IFS='|' read -ra header_list <<< "${headers}"
    for header in "${header_list[@]}"; do args+=(-H "${header}"); done
    status="$(curl --silent --insecure --max-time 30 --output /dev/null --write-out '%{http_code}' \
        --user "${USERNAME}:${PASSWORD}" -X POST "${args[@]}" "${ORIGIN}/msw/api/instances" || true)"
    [[ "${status}" == "403" ]] || fail csrf "POST /msw/api/instances with '${headers}' answered ${status}, expected 403"
done
[[ "$(instance_count)" == "1" ]] || fail csrf "a refused request started an instance"
pass csrf "the instance API refuses state changes from another origin, cross-site or without an Origin (403)"

# ---- the spare instance's MuseScore ---------------------------------------------
if as_root pgrep -u 0 -f "${APP_BIN}" > /dev/null; then
    fail non-root "MuseScore runs as root"
fi
spare_pid="$(musescore_pid "${SPARE}")"
[[ "$(as_root stat -c %u "/proc/${spare_pid}")" == "${TEST_UID}" ]] || fail non-root "MuseScore does not run as uid ${TEST_UID}"
pass non-root "MuseScore runs as uid ${TEST_UID}"

# HARDEN_DESKTOP must have removed the base image's passwordless sudo
if in_instance "${SPARE}" sudo -n true > /dev/null 2>&1; then
    fail hardening "the session user can still run sudo"
fi
pass hardening "session user cannot escalate with sudo"

# each MuseScore has its own temporary directory, where its IPC lives, and its own data directory.
# The image records the IPC server's name for the close command, after MuseScore's major version.
IPC_SERVER="$(as_root cat /usr/share/musescore-web/musescore-ipc-server)"
[[ "${IPC_SERVER}" == "musescore-app-ipc-${VERSION%%.*}" ]] \
    || fail instance-dirs "the image names MuseScore's IPC server '${IPC_SERVER}', expected musescore-app-ipc-${VERSION%%.*}"
[[ "$(instance_env "${SPARE}" TMPDIR)" == "/run/musescore-web/instances/${SPARE}/tmp" ]] \
    || fail instance-dirs "MuseScore's TMPDIR is '$(instance_env "${SPARE}" TMPDIR)'"
[[ "$(instance_env "${SPARE}" XDG_DATA_HOME)" == "${STATE}/instances/${SPARE}/data" ]] \
    || fail instance-dirs "MuseScore's XDG_DATA_HOME is '$(instance_env "${SPARE}" XDG_DATA_HOME)'"
ipc_socket() { as_app test -S "/run/musescore-web/instances/$1/tmp/${IPC_SERVER}"; }
wait_for "MuseScore IPC socket in the instance's TMPDIR" 60 ipc_socket "${SPARE}" \
    || fail instance-dirs "no MuseScore IPC socket in the instance's TMPDIR"
if as_app test -e "/tmp/${IPC_SERVER}"; then
    fail instance-dirs "a MuseScore IPC socket exists in the shared /tmp"
fi
pass instance-dirs "MuseScore's TMPDIR (with its IPC socket) and XDG_DATA_HOME are the instance's own"

# Qt opens links with an executable xdg-open, else $DEFAULT_BROWSER, else $BROWSER:
# the session's xdg-open must stay disabled and MuseScore must see the handler
as_app python3 -I "${TOOL}" environ "${spare_pid}" > "${OUT}/musescore-environment.txt" \
    || fail links "cannot read MuseScore's environment"
grep -Fx "BROWSER=${LINK_HANDLER}" "${OUT}/musescore-environment.txt" > /dev/null \
    || fail links "MuseScore's environment does not name ${LINK_HANDLER} as BROWSER"
if grep -E '^DEFAULT_BROWSER=' "${OUT}/musescore-environment.txt" > /dev/null; then
    fail links "DEFAULT_BROWSER is set and would take precedence over the handler"
fi
# `which` lists only executables on PATH; HARDEN_DESKTOP leaves xdg-open with mode 0000
if in_instance "${SPARE}" which xdg-open > /dev/null 2>&1; then
    fail links "xdg-open is executable in the session: $(in_instance "${SPARE}" which xdg-open)"
fi

# a sign-in: the handler shows the link, copies it, refuses another attempt's address and
# delivers the right one to the waiting listener (a stand-in for MuseScore's) on loopback
oauth_port=47613
oauth_state="smoke$(openssl rand -hex 8)"
oauth_url="https://musescore.com/oauth/authorize?response_type=code&client_id=smoke&redirect_uri=http%3A%2F%2F127.0.0.1%3A${oauth_port}%2F&state=${oauth_state}"
in_instance_detached "${SPARE}" oauth-listener python3 -I -c '
import http.server, sys
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        with open("/tmp/smoke-oauth-received", "w") as received:
            received.write(self.path)
        self.send_response(301)
        self.send_header("Location", "https://musescore.com/desktop-signin-success")
        self.end_headers()
    def log_message(self, *args):
        pass
http.server.HTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).handle_request()
' "${oauth_port}"
in_instance_detached "${SPARE}" link-handler "${LINK_HANDLER}" "${oauth_url}"
link_window() { in_instance "${SPARE}" xdotool search --onlyvisible --name "${LINK_WINDOW}"; }
wait_for "link window shown" 30 link_window || fail links "the handler showed no window for a sign-in link"
in_instance "${SPARE}" xdotool search --onlyvisible --name "${LINK_WINDOW}" windowactivate --sync
in_instance "${SPARE}" xdotool key --clearmodifiers alt+c
# the dialog handles the key press asynchronously: wait for its clipboard to hold the link
clipboard() { in_instance "${SPARE}" xclip -o -selection clipboard -t UTF8_STRING 2>/dev/null; }
link_copied() { [[ "$(clipboard)" == "${oauth_url}" ]]; }
wait_for "link on the clipboard" 15 link_copied \
    || fail links "Copy link did not put the link on the clipboard: '$(clipboard)'"
in_instance "${SPARE}" xdotool type --delay 5 "http://127.0.0.1:${oauth_port}/?code=smoke-code&state=another-attempt"
in_instance "${SPARE}" xdotool key Return
sleep 3
if as_app test -e /tmp/smoke-oauth-received; then
    fail links "the handler delivered an address from another sign-in attempt"
fi
in_instance "${SPARE}" xdotool key ctrl+a
in_instance "${SPARE}" xdotool type --delay 5 "http://127.0.0.1:${oauth_port}/?code=smoke-code&state=${oauth_state}"
in_instance "${SPARE}" xdotool key Return
delivered() { as_app test -s /tmp/smoke-oauth-received; }
wait_for "sign-in delivered" 30 delivered || fail links "the pasted sign-in address never reached the listener"
received="$(as_app cat /tmp/smoke-oauth-received)"
[[ "${received}" == "/?code=smoke-code&state=${oauth_state}" ]] || fail links "listener received '${received}'"
# evidence for review: the dialog after the sign-in was delivered
link_window_id="$(in_instance "${SPARE}" xdotool search --onlyvisible --name "${LINK_WINDOW}" | head -1)"
if in_instance "${SPARE}" xwd -silent -id "${link_window_id}" > "${OUT}/link-window.xwd" 2>/dev/null \
        && command -v convert > /dev/null; then
    convert "xwd:${OUT}/link-window.xwd" "${OUT}/link-window.png" && rm -f "${OUT}/link-window.xwd"
fi
in_instance "${SPARE}" xdotool key Escape
link_closed() { ! link_window; }
wait_for "link window closed" 15 link_closed || fail links "Escape did not close the link window"
pass links "BROWSER handler in MuseScore's environment, xdg-open disabled; link copied, foreign sign-in refused, matching sign-in delivered to loopback"

reported="$(scratch_musescore --long-version 2>/dev/null)"
[[ "${reported}" == *"${VERSION}"* ]] || fail version "AppRun --long-version reports '${reported}'"
pass version "${reported}"

# shellcheck disable=SC2016  # the loop is expanded by bash inside the container
window_geometry="$(in_instance "${SPARE}" bash -c 'for w in $(xdotool search --onlyvisible --name MuseScore); do xdotool getwindowname "$w"; xdotool getwindowgeometry "$w"; done')"
printf '%s\n' "${window_geometry}" > "${OUT}/musescore-windows.txt"
max_width="$(grep -oE 'Geometry: [0-9]+x[0-9]+' <<< "${window_geometry}" | sed -E 's/Geometry: ([0-9]+)x.*/\1/' | sort -n | tail -1)"
[[ -n "${max_width}" && "${max_width}" -ge 800 ]] || fail app-window "largest MuseScore window is ${max_width:-0}px wide"
# every tab starts a MuseScore, so it must open on its main window alone: no startup dialog
# (first-launch setup, welcome) in front of it. Windows under 100 px are Qt's own helpers.
# shellcheck disable=SC2016  # the loop is expanded by bash inside the container
shown="$(in_instance "${SPARE}" bash -c 'for w in $(xdotool search --onlyvisible --class "^MuseScore4$"); do
    read -r width height < <(xdotool getwindowgeometry "$w" | sed -n "s/.*Geometry: \([0-9]*\)x\([0-9]*\).*/\1 \2/p")
    if [ "${width:-0}" -ge 100 ] && [ "${height:-0}" -ge 100 ]; then xdotool getwindowname "$w"; fi
done')"
[[ "$(grep -c . <<< "${shown}")" -eq 1 ]] \
    || fail app-window "MuseScore shows more than its main window: $(tr '\n' ';' <<< "${shown}")"
pass app-window "$(head -1 <<< "${window_geometry}"), width ${max_width}px, no startup dialog"

# ---- audio path --------------------------------------------------------------
audio_stream() { in_instance "${SPARE}" pactl list sink-inputs | grep -E "application\.process\.binary = \"${APP_BINARY_NAME}\"" > /dev/null; }
wait_for "MuseScore audio stream registered with PulseAudio" 90 audio_stream \
    || fail audio "MuseScore has no PulseAudio playback stream; browser audio cannot work"
pass audio "MuseScore output is connected to its instance's PulseAudio server streamed by Selkies"

# the seeded output buffer must reach PulseAudio: the stream buffers no more than it holds
buffer_frames="$(sudo sed -n 's/^bufferSize=\([0-9][0-9]*\)$/\1/p' "${WORK}/config/.config/MuseScore/MuseScore4.ini")"
[[ "${buffer_frames}" =~ ^[0-9]+$ ]] || fail audio-latency "no seeded io bufferSize in MuseScore4.ini"
in_instance "${SPARE}" pactl list sink-inputs > "${OUT}/pulse-sink-inputs-latency.txt"
latency="$(python3 - "${OUT}/pulse-sink-inputs-latency.txt" "${buffer_frames}" "${APP_BINARY_NAME}" <<'EOF'
import re, sys
text, frames, binary = open(sys.argv[1]).read(), int(sys.argv[2]), sys.argv[3]
for block in text.split("Sink Input #")[1:]:
    if f'application.process.binary = "{binary}"' not in block:
        continue
    rate = int(re.search(r"Sample Specification: \S+ \d+ch (\d+)Hz", block).group(1))
    buffered = int(re.search(r"Buffer Latency: (\d+) usec", block).group(1))
    allowed = frames * 1_000_000 // rate
    print(f"{buffered} {allowed} {rate}")
    sys.exit(0 if buffered <= allowed else 1)
print("no MuseScore stream")
sys.exit(1)
EOF
)" || fail audio-latency "MuseScore's PulseAudio stream buffers more than the seeded ${buffer_frames} frames: ${latency}"
read -r buffered_us allowed_us rate_hz <<< "${latency}"
pass audio-latency "MuseScore stream buffers ${buffered_us} us at ${rate_hz} Hz, within its ${buffer_frames}-frame (${allowed_us} us) output buffer"

# ---- command-line export with the same binary ------------------------------
export_score() {
    # export_score INPUT OUTPUT
    scratch_musescore -o "$2" "$1" > "${OUT}/export-$(basename "$2").log" 2>&1 \
        || fail export "MuseScore could not export $1 to $2 (see export-$(basename "$2").log)"
}
for fixture in simple advanced; do
    for ext in pdf mid musicxml mscz; do
        export_score "/scores/smoke/${fixture}.musicxml" "/scores/smoke/out/${fixture}.${ext}"
    done
done
# reopen the saved native score and export it again (save/reopen round trip)
export_score /scores/smoke/out/advanced.mscz /scores/smoke/out/advanced-reopened.pdf
export_score /scores/smoke/out/advanced.mscz /scores/smoke/out/advanced-reopened.musicxml

S="${WORK}/scores/smoke"
sudo python3 "${REPO}/tests/validate_exports.py" --fixture "${S}/simple.musicxml" \
    --pdf "${S}/out/simple.pdf" --midi "${S}/out/simple.mid" --musicxml "${S}/out/simple.musicxml" \
    --mscz "${S}/out/simple.mscz" | tee "${OUT}/validate-simple.json" > /dev/null \
    || fail export-validation "simple fixture exports are invalid"
sudo python3 "${REPO}/tests/validate_exports.py" --fixture "${S}/advanced.musicxml" \
    --pdf "${S}/out/advanced.pdf" --pdf "${S}/out/advanced-reopened.pdf" --midi "${S}/out/advanced.mid" \
    --musicxml "${S}/out/advanced.musicxml" --mscz "${S}/out/advanced.mscz" | tee "${OUT}/validate-advanced.json" > /dev/null \
    || fail export-validation "advanced fixture exports are invalid"
sudo python3 "${REPO}/tests/validate_exports.py" --fixture "${S}/advanced.musicxml" \
    --musicxml "${S}/out/advanced-reopened.musicxml" | tee "${OUT}/validate-advanced-reopened.json" > /dev/null \
    || fail export-validation "notation lost after saving and reopening the native score"
sudo cp "${S}/out/advanced.pdf" "${OUT}/advanced.pdf"
owner="$(sudo stat -c '%u:%g' "${S}/out/advanced.mscz")"
[[ "${owner}" == "${TEST_UID}:${TEST_GID}" ]] || fail export-validation "exports owned by ${owner}"
pass export "PDF, MIDI, MusicXML and MSCZ exports valid; advanced notation preserved through save and reopen"

# ---- seeded configuration -------------------------------------------
settings="$(sudo cat "${WORK}/config/.config/MuseScore/MuseScore4.ini" 2>/dev/null || true)"
grep -qF 'paths\myScores=/scores' <<< "${settings}" || fail settings "MuseScore4.ini does not default the scores folder to /scores"
grep -qx 'checkForUpdate=false' <<< "${settings}" || fail settings "MuseScore4.ini does not turn off MuseScore's own update check"
grep -qx 'autoSaveInterval=2' <<< "${settings}" || fail settings "MuseScore4.ini does not seed a 2-minute autosave"
grep -qx 'hasCompletedFirstLaunchSetup=true' <<< "${settings}" \
    || fail settings "MuseScore4.ini does not skip the first-launch setup"
grep -qx 'welcomeDialogShowOnStartup=false' <<< "${settings}" \
    || fail settings "MuseScore4.ini does not turn off the welcome dialog"
grep -qx "welcomeDialogLastShownVersion=${VERSION}" <<< "${settings}" \
    || fail settings "MuseScore4.ini does not count the welcome dialog of ${VERSION} as shown"
autostart="$(sudo cat "${WORK}/config/.config/openbox/autostart" 2>/dev/null || true)"
grep -qF '/usr/local/bin/start-musescore' <<< "${autostart}" || fail settings "persisted autostart does not use the stable launcher"
pass settings "seeded settings (scores folder, no in-app update check, output buffer, autosave, no startup dialogs) and stable autostart persisted in /config"

# ---- a new tab is given the spare, and a new spare is started ------------------
MSW_URL="${ORIGIN}/" MSW_USER="${USERNAME}" MSW_PASSWORD="${PASSWORD}" MSW_OUT="${OUT}" \
    MSW_SCENARIO=handover MSW_EXPECT_ID="${SPARE}" \
    node "${REPO}/tests/browser/tabs-check.mjs" > "${OUT}/browser-handover.log" 2>&1 \
    || fail handover "the browser check failed (see browser-handover.log, browser-result-handover.json, browser-handover.png)"
wait_for "replacement spare ready" 180 ready_spare "${SPARE}" \
    || fail handover "no new spare instance was started after the first one was handed to a tab"
NEXT_SPARE="$(ready_spare "${SPARE}")"
pass handover "a new tab got the ready spare ${SPARE:0:8} and rendered it; spare ${NEXT_SPARE:0:8} started for the next tab"

# ---- playback: the streamed sound keeps time with the cursor ---------------------
# The fixture plays one note per bar, one bar per system, one bar per second, for 80
# bars. The browser measures, bar by bar, when it plays the note against when it
# shows the cursor on the new system (tests/browser/av-sync-analysis.mjs has the gates).
AVSYNC_BARS="$(python3 -c '
import sys, xml.etree.ElementTree as ET
print(len(ET.parse(sys.argv[1]).getroot().find("part").findall("measure")))
' "${REPO}/tests/fixtures/avsync.musicxml")"
export_score /scores/smoke/avsync.musicxml /scores/smoke/out/avsync.mscz
as_app /usr/local/bin/musescore-web-instance-close "${SPARE}" 30 > "${OUT}/close-avsync.log" 2>&1 \
    || fail av-sync "MuseScore in ${SPARE:0:8} did not close on request (see close-avsync.log)"
in_instance_detached "${SPARE}" musescore-avsync /usr/local/bin/start-musescore /scores/smoke/out/avsync.mscz
avsync_window() { in_instance "${SPARE}" xdotool search --onlyvisible --name 'avsync'; }
wait_for "timing score open in ${SPARE:0:8}" 120 avsync_window \
    || fail av-sync "MuseScore in ${SPARE:0:8} shows no window for the timing score"
MSW_URL="${ORIGIN}/" MSW_USER="${USERNAME}" MSW_PASSWORD="${PASSWORD}" MSW_OUT="${OUT}" \
    MSW_EXPECT_ID="${SPARE}" MSW_AVSYNC_BARS="${AVSYNC_BARS}" \
    node "${REPO}/tests/browser/av-sync.mjs" > "${OUT}/browser-avsync.log" 2>&1 &
BROWSER_PID=$!
avsync_ready() { [[ -s "${OUT}/avsync-ready.json" ]] || ! kill -0 "${BROWSER_PID}"; }
wait_for "browser measuring" 300 avsync_ready || fail av-sync "the browser was not ready to measure within 300s"
[[ -s "${OUT}/avsync-ready.json" ]] \
    || fail av-sync "the browser check stopped early (see browser-avsync.log, browser-result-avsync.json)"
# the CPU time every process of the test machine uses while it plays, the browser's included
sudo python3 -I "${REPO}/tests/cpu_usage.py" snapshot "${OUT}/cpu-avsync-before.json"
in_instance "${SPARE}" xdotool search --onlyvisible --name 'avsync' windowactivate --sync key --clearmodifiers Escape space
# the second snapshot when the browser has played the last bar, while it still runs
avsync_played() { [[ -s "${OUT}/avsync-played.json" ]] || ! kill -0 "${BROWSER_PID}"; }
wait_for "playback measured" $((AVSYNC_BARS + 240)) avsync_played \
    || fail av-sync "the browser did not finish measuring the ${AVSYNC_BARS} bars within $((AVSYNC_BARS + 240))s"
sudo python3 -I "${REPO}/tests/cpu_usage.py" snapshot "${OUT}/cpu-avsync-after.json"
if [[ -s "${OUT}/avsync-played.json" ]]; then
    echo '{}' > "${OUT}/avsync-measured.json"
fi
browser_status=0
wait "${BROWSER_PID}" || browser_status=$?
BROWSER_PID=""
python3 -I "${REPO}/tests/cpu_usage.py" report "${OUT}/cpu-avsync-before.json" "${OUT}/cpu-avsync-after.json" \
    > "${OUT}/av-sync-cpu.txt" 2>&1
# the report's rows: share, pid, instance (columns 23 to 30), process (from column 33)
log "CPU while playing: $(head -1 "${OUT}/av-sync-cpu.txt"); the busiest: $(sed -n '4,9p' "${OUT}/av-sync-cpu.txt" \
    | awk '{inst = substr($0, 23, 8); sub(/ +$/, "", inst); printf "%s%s%s %s%%", sep, substr($0, 33),
        (inst == "-" ? "" : " [" inst "]"), $1; sep = ", "}')"
(( browser_status == 0 )) \
    || fail av-sync "$(jq -r '.error // "the browser check failed"' "${OUT}/browser-result-avsync.json" 2>/dev/null) (see av-sync.json, browser-avsync-playing.png)"
pass av-sync "$(jq -r '.metrics | "sound after cursor: median \(.deltaMs.median) ms, p10 \(.deltaMs.p10), p90 \(.deltaMs.p90), from \(.deltaMs.min) to \(.deltaMs.max), middle 80 % by third \([.parts[] | "\(.p10) to \(.p90)"] | join(", ")), drift \(.deltaMs.drift) over \(.validBars) bars; lip sync on, holding the sound back \(.lipSync.delayMs.min) to \(.lipSync.delayMs.max) ms and the picture \(.lipSync.holdMs.min) to \(.lipSync.holdMs.max) ms; \(.video.size) at \(.video.frameRate) fps; output device latency \(.audio.outputLatencyMs) ms, not counted"' "${OUT}/av-sync.json")"

# ---- browser MIDI: a keyboard on the user's computer plays into MuseScore ----------
# The browser plays C4, E4, G4 and C5 on a stand-in Web MIDI keyboard (tests/browser/midi-hooks.js)
# into the first bar of an empty score, with MuseScore in note input mode. The notes go through
# the page's bridge, the session manager and the instance's seqd, which MuseScore reads as its ALSA
# sequencer; the saved score must hold exactly those four quarter notes.
INSTANCE_LOG="/run/musescore-web/instances/${SPARE}/instance.log"
export_score /scores/smoke/midi-input.musicxml /scores/smoke/out/midi-input.mscz
as_app /usr/local/bin/musescore-web-instance-close "${SPARE}" 30 > "${OUT}/close-midi.log" 2>&1 \
    || fail midi "MuseScore in ${SPARE:0:8} did not close on request (see close-midi.log)"
# this MuseScore's own output (alsa-lib's and libseqemu's messages go to its stderr) goes to
# app-logs/musescore-midi.log in the diagnostics
in_instance_detached "${SPARE}" musescore-midi /usr/local/bin/start-musescore /scores/smoke/out/midi-input.mscz
midi_window() { in_instance "${SPARE}" xdotool search --onlyvisible --name 'midi-input'; }
wait_for "MIDI input score open in ${SPARE:0:8}" 120 midi_window \
    || fail midi "MuseScore in ${SPARE:0:8} shows no window for the MIDI input score"
midi_probe() {
    # what the MIDI path looks like from inside the instance, for the diagnostics
    local pid
    pid="$(musescore_pid "${SPARE}")"
    {
        echo "== seqd processes"; as_app pgrep -a -f /usr/local/lib/musescore-web/seqemu/seqd
        echo "== the instance's seqemu directory"; as_app ls -la "/run/musescore-web/instances/${SPARE}/seqemu"
        echo "== MuseScore (pid ${pid}): LD_PRELOAD and MSW_SEQEMU_DIR"
        as_app python3 -I "${TOOL}" environ "${pid}" | grep -E '^(LD_PRELOAD|MSW_SEQEMU_DIR|MSW_INSTANCE_DIR)='
        echo "== MuseScore's mapped seqemu and ALSA libraries"
        as_app grep -E 'libseqemu|libasound' "/proc/${pid}/maps" | awk '{ print $6 }' | sort -u
        echo "== MuseScore's MIDI settings"; as_app grep -E '^\[|inputDeviceId|enableInput' /config/.config/MuseScore/MuseScore4.ini
        echo "== MuseScore's output"; as_app cat "${APP_LOGS}/musescore-midi.log"
    } > "${OUT}/midi-probe.txt" 2>&1
}
# MuseScore connects to the first MIDI input device by itself: Browser MIDI, the only one
midi_subscribed() { as_app grep -E '\[seqd\] client [0-9]+ \(.*\) port [0-9]+ .*Browser MIDI' "${INSTANCE_LOG}" > /dev/null; }
if ! wait_for "MuseScore connected to Browser MIDI" 60 midi_subscribed; then
    midi_probe
    fail midi "MuseScore did not connect to seqd's Browser MIDI device (see midi-probe.txt and instance-logs/)"
fi
MSW_URL="${ORIGIN}/" MSW_USER="${USERNAME}" MSW_PASSWORD="${PASSWORD}" MSW_OUT="${OUT}" \
    MSW_EXPECT_ID="${SPARE}" node "${REPO}/tests/browser/midi-check.mjs" > "${OUT}/browser-midi.log" 2>&1 &
BROWSER_PID=$!
midi_ready() { [[ -s "${OUT}/midi-ready.json" ]] || ! kill -0 "${BROWSER_PID}"; }
wait_for "the page's MIDI bridge connected" 300 midi_ready || fail midi "the browser's MIDI bridge did not connect within 300s"
[[ -s "${OUT}/midi-ready.json" ]] \
    || fail midi "$(jq -r '.error // "the browser check stopped early"' "${OUT}/browser-result-midi.json" 2>/dev/null) (see browser-midi.log)"
# nothing selected, then the first element, then note input mode there
in_instance "${SPARE}" xdotool search --onlyvisible --name 'midi-input' windowactivate --sync key --clearmodifiers Escape ctrl+Home n
sleep 1
echo '{}' > "${OUT}/midi-play.json"
browser_status=0
wait "${BROWSER_PID}" || browser_status=$?
BROWSER_PID=""
(( browser_status == 0 )) \
    || fail midi "$(jq -r '.error // "the browser check failed"' "${OUT}/browser-result-midi.json" 2>/dev/null) (see browser-midi.log)"
saved_before="$(as_app stat -c %Y /scores/smoke/out/midi-input.mscz)"
sleep 1
in_instance "${SPARE}" xdotool search --onlyvisible --name 'midi-input' windowactivate --sync key --clearmodifiers Escape ctrl+s
midi_saved() { [[ "$(as_app stat -c %Y /scores/smoke/out/midi-input.mscz)" != "${saved_before}" ]]; }
wait_for "the played score saved" 60 midi_saved || fail midi "MuseScore did not save the score on Ctrl+S"
export_score /scores/smoke/out/midi-input.mscz /scores/smoke/out/midi-input-played.musicxml
played="$(sudo python3 -I -c '
import sys, xml.etree.ElementTree as ET
measure = ET.parse(sys.argv[1]).getroot().find("part").find("measure")
notes = []
for note in measure.findall("note"):
    pitch = note.find("pitch")
    kind = note.findtext("type", "")
    if pitch is None:
        notes.append(f"rest/{kind}")
    else:
        alter = {"-1": "b", "1": "#"}.get(pitch.findtext("alter", "0"), "?")
        notes.append(pitch.findtext("step") + (alter if pitch.find("alter") is not None else "") + pitch.findtext("octave") + "/" + kind)
print(" ".join(notes))
' "${WORK}/scores/smoke/out/midi-input-played.musicxml")"
[[ "${played}" == "C4/quarter E4/quarter G4/quarter C5/quarter" ]] \
    || fail midi "the first bar holds '${played}', expected C4 E4 G4 C5 as quarter notes"
# the page's connection ended with the browser: seqd says how many messages it took
feeder_closed() { as_app grep -E '\[seqd\] feeder [0-9]+ \(pid [0-9]+\) closed after [0-9]+ messages' "${INSTANCE_LOG}" > /dev/null; }
wait_for "seqd's feeder closed" 30 feeder_closed || fail midi "seqd did not log the end of the page's MIDI connection"
taken="$(as_app grep -oE 'closed after [0-9]+ messages' "${INSTANCE_LOG}" | tail -1 | grep -oE '[0-9]+')"
(( taken >= 8 && taken < 200 )) \
    || fail midi "seqd took ${taken} messages for 4 notes: the bridge sent system messages or did not thin pitch bend"
# seqd emulates every sequencer call MuseScore made
if as_app grep -E '\[seqd\] .*(is not implemented by seqd|is not a sequencer ioctl|internal error)' "${INSTANCE_LOG}" > "${OUT}/seqd-unimplemented.log"; then
    fail midi "MuseScore made sequencer calls seqd does not emulate (see seqd-unimplemented.log)"
fi
pass midi "C4 E4 G4 C5 played on a Web MIDI keyboard entered as quarter notes; seqd took ${taken} messages and emulated every call MuseScore made"

# ---- stopping the container closes every instance in time ----------------------
stop_started="${SECONDS}"
compose stop
stop_seconds=$((SECONDS - stop_started))
docker logs "${CONTAINER}" > "${OUT}/container-phase1.log" 2>&1
(( stop_seconds < 45 )) || fail shutdown "stopping the container took ${stop_seconds}s, beyond its 45s grace period"
for id in "${SPARE}" "${NEXT_SPARE}"; do
    grep -E "\[msw ${id:0:8}\] .*-> ENDED" "${OUT}/container-phase1.log" > /dev/null \
        || fail shutdown "the manager did not end instance ${id:0:8} when the container stopped"
done
pass shutdown "the container stopped in ${stop_seconds}s, ending each instance on the way"

# ---- data survives container recreation --------------------------------------
before="$(sudo sha256sum "${S}/out/advanced.mscz" | cut -d' ' -f1)"
compose down --timeout 60
start_stack --force-recreate
after="$(sudo sha256sum "${S}/out/advanced.mscz" | cut -d' ' -f1)"
[[ "${before}" == "${after}" ]] || fail persistence "saved score changed across container recreation"
export_score /scores/smoke/out/advanced.mscz /scores/smoke/out/advanced-after-recreate.pdf
grep -qF 'paths\myScores=/scores' <<< "$(sudo cat "${WORK}/config/.config/MuseScore/MuseScore4.ini")" \
    || fail persistence "MuseScore settings lost across container recreation"
old_page="$(curl --silent --insecure --max-time 20 --user "${USERNAME}:${PASSWORD}" "${ORIGIN}/s/${SPARE}/" || true)"
grep -F "id=\"msw-ended\"" <<< "${old_page}" > /dev/null \
    || fail persistence "the address of an instance from before the restart does not show the ended page"
pass persistence "scores and settings survive container recreation; saved score reopens; old tab addresses show the ended page"

# ---- phase 2: tabs, with no spare, a limit of 3 and a short grace period ----------
compose down --timeout 60
write_env "MUSESCORE_SPARE_INSTANCES=0" "MUSESCORE_MAX_INSTANCES=${TABS_MAX}" \
    "MUSESCORE_DETACHED_GRACE=${TABS_GRACE_SECONDS}s"
start_stack --force-recreate
[[ "$(instance_count)" == "0" ]] || fail tabs "with no spare configured the manager lists $(api_get /msw/api/instances)"

MSW_URL="${ORIGIN}/" MSW_USER="${USERNAME}" MSW_PASSWORD="${PASSWORD}" MSW_OUT="${OUT}" \
    MSW_SCENARIO=tabs MSW_GRACE_SECONDS="${TABS_GRACE_SECONDS}" \
    node "${REPO}/tests/browser/tabs-check.mjs" > "${OUT}/browser-tabs.log" 2>&1 &
BROWSER_PID=$!
browser_ready() { [[ -s "${OUT}/browser-ready.json" ]] || ! kill -0 "${BROWSER_PID}"; }
wait_for "browser tabs open" 900 browser_ready || fail tabs "the browser did not open its tabs within 900s"
[[ -s "${OUT}/browser-ready.json" ]] \
    || fail tabs "the browser check stopped early (see browser-tabs.log, browser-result-tabs.json, browser-*.png)"
A="$(jq -r .a "${OUT}/browser-ready.json")"
B="$(jq -r .b "${OUT}/browser-ready.json")"
C="$(jq -r .c "${OUT}/browser-ready.json")"
log "tabs: A=${A:0:8} B=${B:0:8} C=${C:0:8}"
pass tabs "tabs A and B got instances of their own, a reload kept A's, a duplicate of A got its own, the limit shows the instance list"

# what runs behind each tab: its own MuseScore, display, sound server, runtime and temporary directory
declare -A seen=()
for id in "${A}" "${B}" "${C}"; do
    wait_for "MuseScore running in ${id:0:8}" 120 musescore_running "${id}" \
        || fail tab-isolation "no MuseScore runs in instance ${id:0:8}"
    for var in DISPLAY XDG_RUNTIME_DIR TMPDIR XDG_DATA_HOME; do
        value="$(instance_env "${id}" "${var}")"
        [[ -n "${value}" ]] || fail tab-isolation "instance ${id:0:8}: MuseScore has no ${var}"
        [[ -z "${seen[${var}=${value}]:-}" ]] \
            || fail tab-isolation "instances ${seen[${var}=${value}]:0:8} and ${id:0:8} share ${var}=${value}"
        seen["${var}=${value}"]="${id}"
    done
done
if as_app test -e "/tmp/${IPC_SERVER}"; then
    fail tab-isolation "a MuseScore IPC socket exists in the shared /tmp"
fi
as_root cat /sys/fs/cgroup/memory.current > "${OUT}/memory-current-3-instances.txt" 2>&1 || true
docker stats --no-stream > "${OUT}/docker-stats-3-instances.txt" 2>&1 || true
pass tab-isolation "each tab's MuseScore has its own display, runtime, temporary and data directory; no shared IPC"

# Quit in one tab's MuseScore ends only that MuseScore (with a shared IPC it would quit them all).
# The shortcut goes to the window with the focus, as a keyboard's does: sent to MuseScore's window by
# id, xdotool stops at the window's end, which the press causes, before it releases the keys.
in_instance "${A}" xdotool search --onlyvisible --name 'MuseScore' windowactivate --sync
in_instance "${A}" xdotool key --clearmodifiers ctrl+q
a_quit() { ! musescore_running "${A}"; }
wait_for "MuseScore in A quit" 60 a_quit || fail app-close "Ctrl+Q did not end the MuseScore of instance ${A:0:8}"
# a key the X server still held down would repeat into the next window to take the focus
held="$(held_keys "${A}")" || fail app-close "cannot read the keys the X server of ${A:0:8} holds"
[[ -z "${held}" ]] || fail app-close "after the quit the X server of ${A:0:8} still holds down ${held}"
sleep 10
for id in "${B}" "${C}"; do
    musescore_running "${id}" || fail app-close "quitting MuseScore in ${A:0:8} also ended the one in ${id:0:8}"
done
[[ "$(instance_state "${A}")" != "ENDED" ]] || fail app-close "quitting MuseScore ended its whole instance"
[[ "$(docker inspect --format '{{.State.Running}} {{.RestartCount}}' "${CONTAINER}")" == "true 0" ]] \
    || fail app-close "container stopped or restarted after an application was closed"
as_root grep -qF /usr/local/bin/start-musescore /etc/xdg/openbox/menu.xml \
    || fail app-close "right-click menu has no MuseScore entry to relaunch the application"
pass app-close "quitting MuseScore in one tab leaves the other tabs' MuseScore and its own desktop with the relaunch entry"

# the same score in two tabs: both open it, and the manager tells both tabs
SHARED=/scores/smoke/out/simple.mscz
in_instance_detached "${A}" musescore-shared-a /usr/local/bin/start-musescore "${SHARED}"
as_app /usr/local/bin/musescore-web-instance-close "${C}" 30 > "${OUT}/close-c.log" 2>&1 \
    || fail shared-score "MuseScore in ${C:0:8} did not close on request (see close-c.log)"
in_instance_detached "${C}" musescore-shared-c /usr/local/bin/start-musescore "${SHARED}"
shared_both() { api_get /msw/api/instances | jq -e --arg a "${A}" --arg c "${C}" --arg p "${SHARED}" \
    '[.instances[] | select((.id == $a or .id == $c) and (.shared_scores | index($p) != null))] | length == 2'; }
wait_for "score reported open in A and C" 120 shared_both \
    || fail shared-score "the manager does not report ${SHARED} open in both ${A:0:8} and ${C:0:8}: $(api_get /msw/api/instances)"
score_window() { in_instance "$1" xdotool search --onlyvisible --name 'simple'; }
for id in "${A}" "${C}"; do
    wait_for "score window in ${id:0:8}" 60 score_window "${id}" \
        || fail shared-score "instance ${id:0:8} shows no window for the score it opened"
done
pass shared-score "the same score opens in two tabs, and the manager reports it to both"

# the manager is restarted by s6 and adopts the running instances; no MuseScore restarts
mapfile -t musescore_before < <(for id in "${B}" "${C}"; do musescore_pid "${id}"; done)
as_root pkill -KILL -f '/usr/local/bin/musescore-web-sessiond'
listed_again() { [[ "$(api_get /msw/api/instances | jq -r '[.instances[].id] | sort | join(" ")')" == "$(printf '%s\n' "${A}" "${B}" "${C}" | sort | paste -sd' ')" ]]; }
wait_for "manager restarted with the same instances" 60 listed_again \
    || fail manager-restart "after a crash the manager lists $(api_get /msw/api/instances 2>&1)"
mapfile -t musescore_after < <(for id in "${B}" "${C}"; do musescore_pid "${id}"; done)
[[ "${musescore_before[*]}" == "${musescore_after[*]}" ]] \
    || fail manager-restart "MuseScore processes changed across the manager restart: ${musescore_before[*]} -> ${musescore_after[*]}"
sessions="$(as_app pgrep -c -x selkies || true)"
pass manager-restart "the manager came back after SIGKILL and adopted all 3 instances; MuseScore kept running (${sessions} Selkies processes)"

printf '{"shared_score": "%s"}\n' "${SHARED}" > "${OUT}/browser-release.tmp"
mv "${OUT}/browser-release.tmp" "${OUT}/browser-release"
browser_status=0
wait "${BROWSER_PID}" || browser_status=$?
BROWSER_PID=""
(( browser_status == 0 )) \
    || fail browser "the browser check failed (see browser-tabs.log, browser-result-tabs.json, browser-*.png)"
pass browser "after the manager restart A still renders; A and C warn about the shared score; another device took C over; B ended as idle after its tab closed"

# B's instance is gone: no process of it, no runtime directory
if [[ -n "$(as_app python3 -I "${TOOL}" pids "${B}")" ]]; then
    fail instance-end "processes of ended instance ${B:0:8} are still running"
fi
if as_app test -e "/run/musescore-web/instances/${B}"; then
    fail instance-end "the runtime directory of ended instance ${B:0:8} is still there"
fi
pass instance-end "an ended instance leaves no process and no runtime directory"

# ---- the profile: rescue of unsaved new scores, classification of MuseScore's files ----
# A and C are detached now: they end after the grace period. Their data directories held real
# MuseScore sessions, so every entry MuseScore made must be one the manager knows.
for id in "${A}" "${C}"; do
    wait_for "instance ${id:0:8} ended" $((TABS_GRACE_SECONDS + 120)) instance_ended "${id}" \
        || fail profile "detached instance ${id:0:8} did not end after the grace period"
    unknown="$(instance_field "${id}" '.unknown_entries | join(", ")')"
    [[ -z "${unknown}" ]] || fail profile "MuseScore left entries the manager does not know: ${unknown}"
done

# an unsaved new score (MuseScore autosaves it as new_project.mscz in its data directory)
created="$(api_call POST /msw/api/instances)"
[[ "${created##* }" == "201" ]] || fail profile "POST /msw/api/instances answered ${created}"
R="$(jq -r .id <<< "${created% *}")"
user_app_data="${STATE}/instances/${R}/data/MuseScore/MuseScore4"
wait_for "MuseScore running in ${R:0:8}" 120 musescore_running "${R}" || fail profile "no MuseScore in ${R:0:8}"
# plant the autosave once MuseScore has closed, so that MuseScore itself cannot touch it
as_app /usr/local/bin/musescore-web-instance-close "${R}" 30 > "${OUT}/close-rescue.log" 2>&1 \
    || fail profile "MuseScore in ${R:0:8} did not close on request (see close-rescue.log)"
as_app cp "${SHARED}" "${user_app_data}/new_project.mscz"
deleted="$(api_call DELETE "/msw/api/instances/${R}")"
[[ "${deleted##* }" == "202" ]] || fail profile "DELETE /msw/api/instances/${R} answered ${deleted}"
wait_for "instance ${R:0:8} ended" 90 instance_ended "${R}" || fail profile "a closed instance did not end"
[[ "$(instance_field "${R}" .reason)" == "user-closed" ]] || fail profile "closed instance ended as $(instance_field "${R}" .reason)"
rescued="$(instance_field "${R}" '.rescued[0] // empty')"
[[ "${rescued}" == /scores/Recovered/*"(${R:0:8}).mscz" ]] || fail profile "the unsaved new score was not rescued: '${rescued}'"
host_copy="${WORK}/scores/${rescued#/scores/}"
[[ "$(sudo stat -c '%u:%g' "${host_copy}")" == "${TEST_UID}:${TEST_GID}" ]] || fail profile "rescued file owned by $(sudo stat -c '%u:%g' "${host_copy}")"
sudo cmp -s "${host_copy}" "${WORK}/scores/smoke/out/simple.mscz" || fail profile "the rescued file differs from the autosave"
settings="$(sudo cat "${WORK}/config/.config/MuseScore/MuseScore4.ini")"
grep -qF 'paths\myScores=/scores' <<< "${settings}" || fail profile "the shared MuseScore4.ini lost its seeded keys"
pass profile "MuseScore made only known entries; an unsaved new score was rescued to ${rescued}"

# ---- an unclean stop: leftovers are rescued at the next start ----------------------
created="$(api_call POST /msw/api/instances)"
[[ "${created##* }" == "201" ]] || fail restart-rescue "POST /msw/api/instances answered ${created}"
K="$(jq -r .id <<< "${created% *}")"
wait_for "MuseScore running in ${K:0:8}" 120 musescore_running "${K}" || fail restart-rescue "no MuseScore in ${K:0:8}"
as_app cp "${SHARED}" "${STATE}/instances/${K}/data/MuseScore/MuseScore4/new_project.mscz"
docker kill "${CONTAINER}" > /dev/null
# docker kill returns once the signal is sent: until the container has exited, compose up finds it
# running and leaves it, and a killed container counts as stopped by hand, so its restart policy
# (unless-stopped) does not start it again
docker wait "${CONTAINER}" > /dev/null
compose up -d --no-build --pull never
wait_for "web endpoint answering" 120 https_up || fail restart-rescue "HTTPS endpoint did not come back"
wait_for "session manager answering" 120 manager_up || fail restart-rescue "the session manager did not come back"
docker cp "${REPO}/tests/instance_tool.py" "${CONTAINER}:${TOOL}"
rescued_after_kill() { sudo find "${WORK}/scores/Recovered" -name "*(${K:0:8}).mscz" | grep . ; }
wait_for "leftover of ${K:0:8} rescued" 60 rescued_after_kill \
    || fail restart-rescue "the unsaved new score of an instance killed with the container was not rescued"
pass restart-rescue "after the container was killed, the next start rescued the unsaved new score of ${K:0:8}"

# ---- TLS for MuseScore's online features ---------------------------------------------
# Qt loads OpenSSL at run time (the aarch64 AppImage bundles none), so only Qt itself can
# say whether HTTPS works. MuseScore logs Qt's TLS status at every start (src/app/main.cpp)
# in its data directory: each instance's, archived by the manager when it ends.
mapfile -t ssl_info < <(sudo find "${WORK}/config${STATE#/config}" -path '*/logs/*' -name '*.log' -type f \
    -exec grep -ho 'SSL Info: .*' {} + 2>/dev/null)
printf '%s\n' "${ssl_info[@]}" > "${OUT}/musescore-ssl-info.txt"
(( ${#ssl_info[@]} > 0 )) || fail tls "MuseScore logged no SSL Info line in any instance's logs"
for line in "${ssl_info[@]}"; do
    [[ "${line}" == *"supported: 1,"* && "${line}" == *"active backend: openssl,"* ]] \
        || fail tls "MuseScore reports TLS unavailable: ${line}"
done
runtime="$(sed -n 's/.*, runtime: \([^,]*\), active backend.*/\1/p' <<< "${ssl_info[-1]}")"
[[ -n "${runtime}" ]] || fail tls "could not read the OpenSSL runtime version from: ${ssl_info[-1]}"
pass tls "Qt's OpenSSL backend is active in all ${#ssl_info[@]} MuseScore sessions (runtime ${runtime})"

# ---- misconfiguration fails closed ------------------------------------------------
mkdir -p "${WORK}/unwritable"
sudo chown 0:0 "${WORK}/unwritable"
sudo chmod 0755 "${WORK}/unwritable"
guard_stops() {
    # guard_stops NAME EXPECTED-MESSAGE [docker run args...]
    local name="$1" message="$2"
    shift 2
    docker run -d --name "musescore-${name}" --shm-size 1g -e PUID="${TEST_UID}" -e PGID="${TEST_GID}" \
        -e PASSWORD=unused "$@" "${IMAGE}" > /dev/null
    wait_for "container ${name} stopped" 180 container_stopped "musescore-${name}" || return 1
    docker logs "musescore-${name}" > "${OUT}/${name}-guard.log" 2>&1
    grep -F "${message}" "${OUT}/${name}-guard.log" > /dev/null
}
guard_stops unwritable '/scores is mounted but not writable' -v "${WORK}/unwritable:/scores" \
    || fail scores-guard "a container with an unwritable /scores mount did not stop with the explanatory message"
guard_stops unmounted '/scores is not mounted' \
    || fail scores-guard "a container without a /scores mount did not stop with the explanatory message"
pass scores-guard "missing or unwritable /scores stops the container with an actionable error"
mkdir -p "${WORK}/unsupported-scores"
sudo chown "${TEST_UID}:${TEST_GID}" "${WORK}/unsupported-scores"
guard_stops unsupported 'EXIT_ON_APP_CLOSE=true is not supported' -v "${WORK}/unsupported-scores:/scores" \
    -e EXIT_ON_APP_CLOSE=true \
    || fail settings-guard "a container with EXIT_ON_APP_CLOSE=true did not stop with the explanatory message"
pass settings-guard "a base-image setting that per-tab instances cannot honour stops the container with an actionable error"

# ---- a second deployment beside the first, on the host's network address -------------
# The second deployment is published the way one is on a local network: MUSESCORE_BIND names the
# runner's own network address. It must answer there and only there, and a browser opening that
# address must get a working MuseScore: its pages, served from a network address, pass the
# same-origin checks of the stream and the instance API without MUSESCORE_ORIGIN.
LAN_ADDRESS="$(ip -4 -o route get 192.0.2.1 | grep -oP '\bsrc \K[0-9.]+' || true)"
[[ "${LAN_ADDRESS}" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ && "${LAN_ADDRESS}" != 127.* ]] \
    || fail lan "the runner has no network address to publish the second deployment on (found '${LAN_ADDRESS}')"
readonly LAN_ORIGIN="https://${LAN_ADDRESS}:${SECOND_PORT}"
mkdir -p "${WORK}/second/config" "${WORK}/second/scores" "${OUT}/lan"
cp "${REPO}/compose.yaml" "${WORK}/second/compose.yaml"
deployment_env "${SECOND_PORT}" "MUSESCORE_BIND=${LAN_ADDRESS}" > "${WORK}/second/.env"
sudo chown -R "${TEST_UID}:${TEST_GID}" "${WORK}/second/config" "${WORK}/second/scores"
second_compose up -d --no-build --pull never
second_status() {
    # second_status PATH [curl args...] -> the status code for the second deployment's PATH
    local path="$1"
    shift
    curl --silent --insecure --max-time 20 --output /dev/null --write-out '%{http_code}' "$@" \
        "${LAN_ORIGIN}${path}" || true
}
second_up() { [[ "$(second_status /)" == "401" ]]; }
wait_for "second deployment answering on ${LAN_ADDRESS}" 240 second_up \
    || fail deployments "a second deployment did not come up on ${LAN_ADDRESS}:${SECOND_PORT}"
[[ "$(http_status / --user "${USERNAME}:${PASSWORD}")" == "200" ]] || fail deployments "first deployment unavailable beside the second"
pass deployments "a second deployment from its own directory runs beside the first on port ${SECOND_PORT}"

second_published="$(docker port "$(second_compose ps -q musescore)")"
[[ "${second_published}" == "3001/tcp -> ${LAN_ADDRESS}:${SECOND_PORT}" ]] \
    || fail lan "the second deployment publishes ${second_published}, expected ${LAN_ADDRESS}:${SECOND_PORT} alone"
loopback_status=0
curl --silent --insecure --max-time 10 --output /dev/null "https://127.0.0.1:${SECOND_PORT}/" || loopback_status=$?
(( loopback_status == 7 )) \
    || fail lan "https://127.0.0.1:${SECOND_PORT}/ was not refused (curl exit ${loopback_status}): the deployment is published beyond ${LAN_ADDRESS}"
second_spare() {
    curl --silent --show-error --insecure --max-time 20 --fail-with-body --user "${USERNAME}:${PASSWORD}" \
        "${LAN_ORIGIN}/msw/api/instances" \
        | jq -er '[.instances[] | select(.spare and .state == "READY")][0].id'
}
wait_for "second deployment's spare ready" 240 second_spare || fail lan "the second deployment started no spare instance"
LAN_SPARE="$(second_spare)"
foreign="$(second_status "/s/${LAN_SPARE}/api/websockets" --http1.1 --user "${USERNAME}:${PASSWORD}" \
    -H 'Connection: Upgrade' -H 'Upgrade: websocket' -H 'Sec-WebSocket-Version: 13' \
    -H "Sec-WebSocket-Key: $(openssl rand -base64 16)" -H "Origin: https://127.0.0.1:${SECOND_PORT}")"
[[ "${foreign}" == "403" ]] \
    || fail lan "a WebSocket upgrade from another address of the host answered ${foreign}, expected 403"
MSW_URL="${LAN_ORIGIN}/" MSW_USER="${USERNAME}" MSW_PASSWORD="${PASSWORD}" MSW_OUT="${OUT}/lan" \
    MSW_SCENARIO=handover MSW_EXPECT_ID="${LAN_SPARE}" \
    node "${REPO}/tests/browser/tabs-check.mjs" > "${OUT}/lan/browser-handover.log" 2>&1 \
    || fail lan "a browser opening ${LAN_ORIGIN} did not get a working MuseScore (see lan/browser-handover.log, lan/browser-handover.png)"
second_compose down --timeout 60 > /dev/null
pass lan "published on ${LAN_ADDRESS}:${SECOND_PORT} alone (refused on 127.0.0.1); a browser opening ${LAN_ORIGIN} got the spare and rendered it; a stream request naming another address of the host refused (403)"

# ---- inventory for license compliance -----------------------------------------
mkdir -p "${OUT}/compliance"
docker run --rm --entrypoint /bin/bash "${IMAGE}" -c '
    set -euo pipefail
    out=/tmp/compliance && mkdir -p "${out}"
    test ! -e /opt/musescore/appimageupdatetool.AppDir
    qt="$(grep -aoE "Qt [0-9]+\.[0-9]+\.[0-9]+ \(" /opt/musescore/lib/libQt6Core.so.6 | sed -E "s/Qt ([0-9.]+) \(/\1/" | sort -u)"
    [[ "${qt}" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "expected one Qt version in libQt6Core, found: ${qt:-none}" >&2; exit 1; }
    printf "%s\n" "${qt}" > "${out}/qt-version"
    dpkg-query -W -f "\${Package}\t\${Version}\t\${source:Package}\t\${source:Version}\n" | sort > "${out}/dpkg.tsv"
    cd /opt/musescore
    find lib fallback -maxdepth 2 -type f -name "*.so*" -printf "%P\t%s\n" | sort > "${out}/appimage-libraries.tsv"
    find . -type f \( -path "*/share/doc/*/copyright" -o -name "COPYING*" -o -name "*_License.md" -o -name "LICENSE*" \) \
        -printf "%P\n" | sort > "${out}/appimage-notices.txt"
    test -s "${out}/appimage-notices.txt"
    tar -czf "${out}/appimage-notices.tar.gz" -T "${out}/appimage-notices.txt"
    tar -C "${out}" -cf - .
' | tar -C "${OUT}/compliance" -xf - || fail inventory "could not inventory bundled components (or the self-updater is still present)"
pass inventory "Qt $(cat "${OUT}/compliance/qt-version"), $(wc -l < "${OUT}/compliance/dpkg.tsv") Debian packages, $(wc -l < "${OUT}/compliance/appimage-libraries.tsv") bundled libraries, $(wc -l < "${OUT}/compliance/appimage-notices.txt") bundled notices; self-updater removed"

# ---- crashes: no process of the image dumped core at any point of the test --------
# a crash fails the test even when no gate depended on the process, unless tests/known-crashes.json
# lists it: a diagnosed upstream defect, matched by the file that faulted, its build ID, the address
# and the signal, passes with a warning that links its upstream report. The backtraces are in crashes/
dumps="$(core_dumps)" || fail crashes "the core dumps cannot be read"
image_crashes="$(awk -F'\t' 'NF && $1 != "host" && $8 == "-" { printf "%s%s (pid %s, signal %s, at %s) in %s", sep, $2, $3, $4, $6, $1; sep = "; " }' <<< "${dumps}")"
[[ -z "${image_crashes}" ]] || fail crashes "${image_crashes}"
known_crashes="$(awk -F'\t' 'NF && $1 != "host" && $8 != "-" { printf "%s%s (pid %s, signal %s, at %s) is the known upstream crash %s", sep, $2, $3, $4, $6, $8; sep = "; " }' <<< "${dumps}")"
if [[ -n "${known_crashes}" ]]; then
    echo "::warning title=Known upstream crash::${known_crashes}"
    pass crashes "no other process of the image dumped core: ${known_crashes}"
else
    pass crashes "no process of the image dumped core during the test"
fi

log "all gates passed"
