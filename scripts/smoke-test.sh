#!/usr/bin/env bash
# Runtime, GUI, browser and export gates for a candidate MuseScore Web image.
#
# usage: smoke-test.sh IMAGE RECORD_JSON PLATFORM OUT_DIR
#
# PLATFORM (linux/amd64 or linux/arm64) selects the record's entry for the
# image under test, which must match the host: every gate runs natively.
#
# The candidate is deployed with the repository's own compose.yaml, exactly as
# users deploy it, with a non-default PUID/PGID. Every check is a gate: any
# failure exits non-zero, so the release workflow never promotes the image.
# Diagnostics (container log, window tree, screenshots, results.json) are
# written to OUT_DIR whether the run passes or fails.
#
# Requires: docker with compose v2, sudo, python3, node (tests/browser deps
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
readonly SECOND_PROJECT=musescore-smoke-second
readonly SECOND_PORT=3002
readonly APP_BIN=/opt/musescore/bin/mscore4portable
# the MuseScore process itself: its command line starts with the binary (the kernel's
# process name is not used, MuseScore may rename its main thread)
readonly APP_PATTERN="^${APP_BIN}( |\$)"
readonly LINK_HANDLER=/usr/local/bin/musescore-web-open-url
readonly LINK_WINDOW='Open in your browser - MuseScore Web'
# the container compose started for PROJECT; set by start_stack
CONTAINER=""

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

# run a command in the container as the application user with the session environment
# (as_app_detached starts it in the background)
app_exec() {
    docker exec -u abc \
        -e HOME=/config \
        -e DISPLAY=:1 \
        -e XAUTHORITY=/config/.XDG/Xauthority \
        -e XDG_RUNTIME_DIR=/config/.XDG \
        "$@"
}
as_app() { app_exec "${CONTAINER}" "$@"; }
as_app_detached() { app_exec -d "${CONTAINER}" "$@"; }

collect_diagnostics() {
    set +e
    docker logs "${CONTAINER}" > "${OUT}/container.log" 2>&1
    for guard in unwritable unmounted; do
        if docker inspect "musescore-${guard}" > /dev/null 2>&1; then
            docker logs "musescore-${guard}" > "${OUT}/${guard}-scores.log" 2>&1
        fi
    done
    as_app xwininfo -root -tree > "${OUT}/x11-windows.txt" 2>&1
    as_app ps -eo user:12,pid,ppid,etime,args > "${OUT}/processes.txt" 2>&1
    as_app pactl list sink-inputs > "${OUT}/pulse-sink-inputs.txt" 2>&1
    if as_app xwd -root -silent > "${OUT}/x11-root.xwd" 2>/dev/null && command -v convert > /dev/null; then
        convert "xwd:${OUT}/x11-root.xwd" "${OUT}/x11-root.png" 2>/dev/null && rm -f "${OUT}/x11-root.xwd"
    fi
    sudo find "${WORK}/scores" -maxdepth 3 -printf '%u:%g %m %s %p\n' 2>&1 | tee "${OUT}/scores-listing.txt" > /dev/null
    python3 - "${RESULTS}" "${OUT}/results.json" <<'EOF'
import json, sys
checks = [json.loads(line) for line in open(sys.argv[1]) if line.strip()]
json.dump({"passed": all(c["status"] == "pass" for c in checks) and bool(checks), "checks": checks},
          open(sys.argv[2], "w"), indent=2)
EOF
    set -e
}

cleanup() {
    local status=$?
    trap - ERR
    collect_diagnostics
    compose down --timeout 30 > /dev/null 2>&1 || true
    if [[ -f "${WORK}/second/compose.yaml" ]]; then
        second_compose down --timeout 30 > /dev/null 2>&1 || true
    fi
    docker rm -f musescore-unwritable musescore-unmounted > /dev/null 2>&1 || true
    sudo rm -rf "${WORK}"
    exit "${status}"
}
trap cleanup EXIT

wait_for() {
    # wait_for DESCRIPTION TIMEOUT_SECONDS COMMAND...
    local description="$1" timeout="$2"
    shift 2
    local deadline=$((SECONDS + timeout))
    until "$@" > /dev/null 2>&1; do
        if ((SECONDS >= deadline)); then
            return 1
        fi
        sleep 3
    done
    log "${description} after $((timeout - (deadline - SECONDS)))s"
}

http_status() {
    # http_status [curl args...] -> prints the status code for https://127.0.0.1:PORT/
    curl --silent --insecure --max-time 10 --output /dev/null --write-out '%{http_code}' "$@" \
        "https://127.0.0.1:${PORT}/" || true
}

websocket_status() {
    # websocket_status ORIGIN -> status of an authenticated upgrade of the streaming WebSocket
    curl --silent --insecure --http1.1 --max-time 10 --output /dev/null --write-out '%{http_code}' \
        --user "${USERNAME}:${PASSWORD}" \
        -H 'Connection: Upgrade' -H 'Upgrade: websocket' -H 'Sec-WebSocket-Version: 13' \
        -H "Sec-WebSocket-Key: $(openssl rand -base64 16)" -H "Origin: $1" \
        "https://127.0.0.1:${PORT}/api/websockets" || true
}

# Pipelines below read their whole input (grep > /dev/null, not grep -q): grep -q exits at the
# first match, and under pipefail the producer's SIGPIPE would turn that match into a failure.
init_done() { docker logs "${CONTAINER}" 2>&1 | grep '\[ls.io-init\] done\.' > /dev/null; }
https_up() { [[ "$(http_status)" == "401" ]]; }
app_pid() { docker exec "${CONTAINER}" pgrep -n -u "${TEST_UID}" -f "${APP_PATTERN}"; }
app_running() { app_pid; }
app_window() { as_app xdotool search --onlyvisible --name 'MuseScore'; }

start_stack() {
    compose up -d --no-build --pull never "$@"
    CONTAINER="$(compose ps -q musescore)"
    [[ -n "${CONTAINER}" ]] || fail startup "compose started no musescore container"
    wait_for "init finished" 240 init_done || fail init "container init did not finish within 240s"
    wait_for "web endpoint answering" 120 https_up || fail https-endpoint "HTTPS endpoint did not answer 401 within 120s"
    wait_for "MuseScore process running" 180 app_running || fail app-process "MuseScore did not start within 180s"
    wait_for "MuseScore window mapped" 180 app_window || fail app-window "no visible MuseScore window within 180s"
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

# ---- deploy with the published compose file ---------------------------------
cp "${REPO}/compose.yaml" "${WORK}/compose.yaml"
cat > "${WORK}/.env" <<EOF
MUSESCORE_IMAGE=${IMAGE}
PUID=${TEST_UID}
PGID=${TEST_GID}
TZ=Etc/UTC
MUSESCORE_USER=${USERNAME}
MUSESCORE_PASSWORD=${PASSWORD}
MUSESCORE_PORT=${PORT}
EOF
mkdir -p "${WORK}/config" "${WORK}/scores/smoke/out"
cp "${REPO}/tests/fixtures/"*.musicxml "${WORK}/scores/smoke/"
sudo chown -R "${TEST_UID}:${TEST_GID}" "${WORK}/config" "${WORK}/scores"

start_stack
pass startup "init, HTTPS endpoint, MuseScore process and window are up"

# ---- network exposure and authentication -----------------------------------
published="$(docker port "${CONTAINER}")"
[[ "${published}" == "3001/tcp -> 127.0.0.1:${PORT}" ]] || fail exposure "unexpected published ports: ${published}"
[[ "$(docker inspect --format '{{.HostConfig.Privileged}}' "${CONTAINER}")" == "false" ]] || fail exposure "container is privileged"
pass exposure "only 127.0.0.1:${PORT} published, not privileged"

# the base image opens the streaming WebSocket to every origin; ours only to the page's own
foreign="$(websocket_status https://attacker.example)"
[[ "${foreign}" == "403" ]] || fail origin "WebSocket upgrade from a foreign origin answered ${foreign}, expected 403"
pass origin "authenticated WebSocket upgrade from a foreign origin refused (403)"

[[ "$(http_status)" == "401" ]] || fail auth "unauthenticated request was not rejected"
[[ "$(http_status --user "${USERNAME}:wrong-${PASSWORD}")" == "401" ]] || fail auth "wrong password was not rejected"
[[ "$(http_status --user "${USERNAME}:${PASSWORD}")" == "200" ]] || fail auth "correct credentials were not accepted"
pass auth "401 without or with wrong credentials, 200 with the configured password"

# ---- application process ----------------------------------------------------
if docker exec "${CONTAINER}" pgrep -u 0 -f "${APP_BIN}" > /dev/null; then
    fail non-root "MuseScore runs as root"
fi
pass non-root "MuseScore runs as uid ${TEST_UID}"

# HARDEN_DESKTOP must have removed the base image's passwordless sudo
if as_app sudo -n true > /dev/null 2>&1; then
    fail hardening "the session user can still run sudo"
fi
pass hardening "session user cannot escalate with sudo"

# Qt opens links with an executable xdg-open, else $DEFAULT_BROWSER, else $BROWSER:
# the session's xdg-open must stay disabled and MuseScore must see the handler
pid="$(app_pid)" || fail links "no MuseScore process to inspect"
# read as the session user: root in the container has no CAP_SYS_PTRACE for another user's process
as_app cat "/proc/${pid}/environ" | tr '\0' '\n' > "${OUT}/musescore-environment.txt" \
    || fail links "cannot read MuseScore's environment"
grep -Fx "BROWSER=${LINK_HANDLER}" "${OUT}/musescore-environment.txt" > /dev/null \
    || fail links "MuseScore's environment does not name ${LINK_HANDLER} as BROWSER"
if grep -E '^DEFAULT_BROWSER=' "${OUT}/musescore-environment.txt" > /dev/null; then
    fail links "DEFAULT_BROWSER is set and would take precedence over the handler"
fi
# `which` lists only executables on PATH; HARDEN_DESKTOP leaves xdg-open with mode 0000
if as_app which xdg-open > /dev/null 2>&1; then
    fail links "xdg-open is executable in the session: $(as_app which xdg-open)"
fi

# a sign-in: the handler shows the link, copies it, refuses another attempt's address and
# delivers the right one to the waiting listener (a stand-in for MuseScore's) on loopback
oauth_port=47613
oauth_state="smoke$(openssl rand -hex 8)"
oauth_url="https://musescore.com/oauth/authorize?response_type=code&client_id=smoke&redirect_uri=http%3A%2F%2F127.0.0.1%3A${oauth_port}%2F&state=${oauth_state}"
as_app_detached python3 -I -c '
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
as_app_detached "${LINK_HANDLER}" "${oauth_url}"
link_window() { as_app xdotool search --onlyvisible --name "${LINK_WINDOW}"; }
wait_for "link window shown" 30 link_window || fail links "the handler showed no window for a sign-in link"
as_app xdotool search --onlyvisible --name "${LINK_WINDOW}" windowactivate --sync
as_app xdotool key --clearmodifiers alt+c
# the dialog handles the key press asynchronously: wait for its clipboard to hold the link
link_copied() { [[ "$(as_app xclip -o -selection clipboard -t UTF8_STRING 2>/dev/null)" == "${oauth_url}" ]]; }
wait_for "link on the clipboard" 15 link_copied \
    || fail links "Copy link did not put the link on the clipboard: '$(as_app xclip -o -selection clipboard -t UTF8_STRING 2>&1)'"
as_app xdotool type --delay 5 "http://127.0.0.1:${oauth_port}/?code=smoke-code&state=another-attempt"
as_app xdotool key Return
sleep 3
if as_app test -e /tmp/smoke-oauth-received; then
    fail links "the handler delivered an address from another sign-in attempt"
fi
as_app xdotool key ctrl+a
as_app xdotool type --delay 5 "http://127.0.0.1:${oauth_port}/?code=smoke-code&state=${oauth_state}"
as_app xdotool key Return
delivered() { as_app test -s /tmp/smoke-oauth-received; }
wait_for "sign-in delivered" 30 delivered || fail links "the pasted sign-in address never reached the listener"
received="$(as_app cat /tmp/smoke-oauth-received)"
[[ "${received}" == "/?code=smoke-code&state=${oauth_state}" ]] || fail links "listener received '${received}'"
# evidence for review: the dialog after the sign-in was delivered
if as_app xwd -silent -id "$(as_app xdotool search --onlyvisible --name "${LINK_WINDOW}" | head -1)" \
        > "${OUT}/link-window.xwd" 2>/dev/null && command -v convert > /dev/null; then
    convert "xwd:${OUT}/link-window.xwd" "${OUT}/link-window.png" && rm -f "${OUT}/link-window.xwd"
fi
as_app xdotool key Escape
link_closed() { ! link_window; }
wait_for "link window closed" 15 link_closed || fail links "Escape did not close the link window"
pass links "BROWSER handler in MuseScore's environment, xdg-open disabled; link copied, foreign sign-in refused, matching sign-in delivered to loopback"

reported="$(as_app env QT_QPA_PLATFORM=offscreen /opt/musescore/AppRun --long-version 2>/dev/null)"
[[ "${reported}" == *"${VERSION}"* ]] || fail version "AppRun --long-version reports '${reported}'"
pass version "${reported}"

# shellcheck disable=SC2016  # the loop is expanded by bash inside the container
window_geometry="$(as_app bash -c 'for w in $(xdotool search --onlyvisible --name MuseScore); do xdotool getwindowname "$w"; xdotool getwindowgeometry "$w"; done')"
printf '%s\n' "${window_geometry}" > "${OUT}/musescore-windows.txt"
max_width="$(grep -oE 'Geometry: [0-9]+x[0-9]+' <<< "${window_geometry}" | sed -E 's/Geometry: ([0-9]+)x.*/\1/' | sort -n | tail -1)"
[[ -n "${max_width}" && "${max_width}" -ge 800 ]] || fail app-window "largest MuseScore window is ${max_width:-0}px wide"
pass app-window "$(head -1 <<< "${window_geometry}"), width ${max_width}px"

# ---- audio path --------------------------------------------------------------
audio_stream() { as_app pactl list sink-inputs | grep -E 'application\.process\.binary = "mscore4portable"' > /dev/null; }
wait_for "MuseScore audio stream registered with PulseAudio" 90 audio_stream \
    || fail audio "MuseScore has no PulseAudio playback stream; browser audio cannot work"
pass audio "MuseScore output is connected to the session PulseAudio server streamed by Selkies"

# the seeded output buffer must reach PulseAudio: the stream buffers no more than it holds
buffer_frames="$(sudo sed -n 's/^bufferSize=\([0-9][0-9]*\)$/\1/p' "${WORK}/config/.config/MuseScore/MuseScore4.ini")"
[[ "${buffer_frames}" =~ ^[0-9]+$ ]] || fail audio-latency "no seeded io bufferSize in MuseScore4.ini"
as_app pactl list sink-inputs > "${OUT}/pulse-sink-inputs-latency.txt"
latency="$(python3 - "${OUT}/pulse-sink-inputs-latency.txt" "${buffer_frames}" <<'EOF'
import re, sys
text, frames = open(sys.argv[1]).read(), int(sys.argv[2])
for block in text.split("Sink Input #")[1:]:
    if 'application.process.binary = "mscore4portable"' not in block:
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
    as_app timeout 300 env QT_QPA_PLATFORM=offscreen /opt/musescore/AppRun -o "$2" "$1" \
        > "${OUT}/export-$(basename "$2").log" 2>&1 \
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

# ---- browser session ---------------------------------------------------------
MSW_URL="https://127.0.0.1:${PORT}/" MSW_USER="${USERNAME}" MSW_PASSWORD="${PASSWORD}" MSW_OUT="${OUT}" \
    node "${REPO}/tests/browser/stream-check.mjs" > "${OUT}/browser-check.log" 2>&1 \
    || fail browser "browser check failed (see browser-check.log, browser-result.json, browser-*.png)"
pass browser "two authenticated pages rendered the streamed desktop and both control the session"

# ---- persistence of configuration -------------------------------------------
settings="$(sudo cat "${WORK}/config/.config/MuseScore/MuseScore4.ini" 2>/dev/null || true)"
grep -qF 'paths\myScores=/scores' <<< "${settings}" || fail settings "MuseScore4.ini does not default the scores folder to /scores"
grep -qx 'checkForUpdate=false' <<< "${settings}" || fail settings "MuseScore4.ini does not turn off MuseScore's own update check"
autostart="$(sudo cat "${WORK}/config/.config/openbox/autostart" 2>/dev/null || true)"
grep -qF '/usr/local/bin/start-musescore' <<< "${autostart}" || fail settings "persisted autostart does not use the stable launcher"
pass settings "seeded settings (scores folder, no in-app update check, output buffer) and stable autostart persisted in /config"

# ---- closing the application does not crash-loop the container ---------------
docker exec "${CONTAINER}" pkill -u "${TEST_UID}" -f "${APP_BIN}"
wait_for "MuseScore exited" 60 bash -c "! docker exec ${CONTAINER} pgrep -u ${TEST_UID} -f ${APP_BIN}" \
    || fail app-close "MuseScore did not exit after SIGTERM"
sleep 15
[[ "$(docker inspect --format '{{.State.Running}} {{.RestartCount}}' "${CONTAINER}")" == "true 0" ]] \
    || fail app-close "container stopped or restarted after the application was closed"
[[ "$(http_status --user "${USERNAME}:${PASSWORD}")" == "200" ]] || fail app-close "web session unavailable after closing the app"
docker exec "${CONTAINER}" grep -qF /usr/local/bin/start-musescore /etc/xdg/openbox/menu.xml \
    || fail app-close "right-click menu has no MuseScore entry to relaunch the application"
pass app-close "closing MuseScore leaves the session up with a menu entry to relaunch it"

# ---- data survives container recreation --------------------------------------
before="$(sudo sha256sum "${S}/out/advanced.mscz" | cut -d' ' -f1)"
compose down --timeout 30
start_stack --force-recreate
after="$(sudo sha256sum "${S}/out/advanced.mscz" | cut -d' ' -f1)"
[[ "${before}" == "${after}" ]] || fail persistence "saved score changed across container recreation"
export_score /scores/smoke/out/advanced.mscz /scores/smoke/out/advanced-after-recreate.pdf
grep -qF 'paths\myScores=/scores' <<< "$(sudo cat "${WORK}/config/.config/MuseScore/MuseScore4.ini")" \
    || fail persistence "MuseScore settings lost across container recreation"
pass persistence "scores and settings survive container recreation; saved score reopens"

# ---- a misconfigured scores mount fails closed --------------------------------
mkdir -p "${WORK}/unwritable"
sudo chown 0:0 "${WORK}/unwritable"
sudo chmod 0755 "${WORK}/unwritable"
docker run -d --name musescore-unwritable --shm-size 1g -e PUID="${TEST_UID}" -e PGID="${TEST_GID}" \
    -e PASSWORD=unused -v "${WORK}/unwritable:/scores" "${IMAGE}" > /dev/null
stopped() { [[ "$(docker inspect --format '{{.State.Running}}' musescore-unwritable)" == "false" ]]; }
wait_for "container with unwritable /scores stopped" 180 stopped \
    || fail scores-guard "container kept running with an unwritable /scores mount"
docker logs musescore-unwritable > "${OUT}/unwritable-scores.log" 2>&1
grep -F '/scores is mounted but not writable' "${OUT}/unwritable-scores.log" > /dev/null \
    || fail scores-guard "container stopped without the explanatory error message"

docker run -d --name musescore-unmounted --shm-size 1g -e PUID="${TEST_UID}" -e PGID="${TEST_GID}" \
    -e PASSWORD=unused "${IMAGE}" > /dev/null
unmounted_stopped() { [[ "$(docker inspect --format '{{.State.Running}}' musescore-unmounted)" == "false" ]]; }
wait_for "container without /scores stopped" 180 unmounted_stopped \
    || fail scores-guard "container kept running without a /scores mount; scores would be lost on recreation"
docker logs musescore-unmounted > "${OUT}/unmounted-scores.log" 2>&1
grep -F '/scores is not mounted' "${OUT}/unmounted-scores.log" > /dev/null \
    || fail scores-guard "container without /scores stopped without the explanatory error message"
pass scores-guard "missing or unwritable /scores stops the container with an actionable error"

# ---- a second person's instance beside the first ------------------------------------------
mkdir -p "${WORK}/second/config" "${WORK}/second/scores"
cp "${REPO}/compose.yaml" "${WORK}/second/compose.yaml"
sed -e "s/^MUSESCORE_PORT=.*/MUSESCORE_PORT=${SECOND_PORT}/" "${WORK}/.env" > "${WORK}/second/.env"
sudo chown -R "${TEST_UID}:${TEST_GID}" "${WORK}/second/config" "${WORK}/second/scores"
second_compose up -d --no-build --pull never
second_up() {
    [[ "$(curl --silent --insecure --max-time 10 --output /dev/null --write-out '%{http_code}' \
        "https://127.0.0.1:${SECOND_PORT}/" || true)" == "401" ]]
}
wait_for "second instance answering" 240 second_up || fail instances "a second instance did not come up on port ${SECOND_PORT}"
second_published="$(docker port "$(second_compose ps -q musescore)")"
[[ "${second_published}" == "3001/tcp -> 127.0.0.1:${SECOND_PORT}" ]] \
    || fail instances "second instance publishes ${second_published}"
[[ "$(http_status --user "${USERNAME}:${PASSWORD}")" == "200" ]] || fail instances "first instance unavailable beside the second"
second_compose down --timeout 30 > /dev/null
pass instances "a second instance from its own directory runs beside the first on port ${SECOND_PORT}"

# ---- TLS for MuseScore's online features ---------------------------------------------
# Qt loads OpenSSL at run time (the aarch64 AppImage bundles none), so only Qt itself can
# say whether HTTPS works. MuseScore logs Qt's TLS status at every start (src/app/main.cpp),
# and every session of this run (the first container and its recreation) must report it.
mapfile -t ssl_info < <(sudo find "${WORK}/config/.local/share" -path '*/logs/*.log' -type f \
    -exec grep -ho 'SSL Info: .*' {} + 2>/dev/null)
printf '%s\n' "${ssl_info[@]}" > "${OUT}/musescore-ssl-info.txt"
(( ${#ssl_info[@]} > 0 )) || fail tls "MuseScore logged no SSL Info line under /config/.local/share/*/logs"
for line in "${ssl_info[@]}"; do
    [[ "${line}" == *"supported: 1,"* && "${line}" == *"active backend: openssl,"* ]] \
        || fail tls "MuseScore reports TLS unavailable: ${line}"
done
runtime="$(sed -n 's/.*, runtime: \([^,]*\), active backend.*/\1/p' <<< "${ssl_info[-1]}")"
[[ -n "${runtime}" ]] || fail tls "could not read the OpenSSL runtime version from: ${ssl_info[-1]}"
pass tls "Qt's OpenSSL backend is active in all ${#ssl_info[@]} MuseScore sessions (runtime ${runtime})"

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

log "all gates passed"
