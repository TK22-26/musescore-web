#!/usr/bin/env bash
# Exercise deploy/musescore-web-check-update against a stub docker CLI, so the
# script that runs on users' servers is tested without Docker or a registry.
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SCRIPT="${REPO}/deploy/musescore-web-check-update"
WORK="$(mktemp -d)"
trap 'rm -rf "${WORK}"' EXIT
mkdir -p "${WORK}/bin" "${WORK}/project"
touch "${WORK}/project/compose.yaml"

cat > "${WORK}/bin/docker" <<'EOF'
#!/usr/bin/env bash
case "$*" in
  *"config --images"*) printf '%s\n' "${STUB_IMAGES}" ;;
  *"ps --quiet musescore"*) echo c0ffee ;;
  "inspect --format {{.Image}} c0ffee") echo sha256:imageid ;;
  "image inspect"*) printf '%b' "${STUB_REPO_DIGESTS}" ;;
  "buildx imagetools inspect --format {{json .Manifest}} "*) printf '{"digest":"%s"}\n' "${STUB_PUBLISHED}" ;;
  "buildx imagetools inspect --format {{json .Image}} "*@sha256:*)
    [[ "${*: -1}" == *"@${STUB_PUBLISHED}" ]] || { echo "label read from $*, not the resolved digest" >&2; exit 98; }
    printf '%s\n' "${STUB_IMAGE_CONFIG}" ;;
  *) echo "unexpected docker $*" >&2; exit 99 ;;
esac
EOF
chmod +x "${WORK}/bin/docker"
export PATH="${WORK}/bin:${PATH}" MUSESCORE_DIR="${WORK}/project"

A="sha256:$(printf 'a%.0s' {1..64})"
B="sha256:$(printf 'b%.0s' {1..64})"
R=ghcr.io/tk22-26/musescore-web
CFG='{"config":{"Labels":{"io.github.musescore-web.upstream.version":"4.7.9"}}}'
failures=0

expect() {
    # expect NAME EXIT_STATUS OUTPUT_SUBSTRING VAR=VALUE...
    local name="$1" want="$2" message="$3" out got
    shift 3
    out="$(env STUB_IMAGES= STUB_REPO_DIGESTS= STUB_PUBLISHED= STUB_IMAGE_CONFIG= "$@" bash "${SCRIPT}" 2>&1)"
    got=$?
    if [[ "${got}" == "${want}" && "${out}" == *"${message}"* ]]; then
        echo "ok   ${name} (exit ${got})"
    else
        echo "FAIL ${name}: wanted exit ${want} with '${message}', got exit ${got}: ${out}"
        failures=1
    fi
}

expect up-to-date 0 "is up to date (${R}:latest = ${A})" \
    STUB_IMAGES="${R}:latest" STUB_REPO_DIGESTS="${R}@${A}\n" STUB_PUBLISHED="${A}"
expect update-available 10 "is now ${B} (MuseScore 4.7.9); running ${A}" \
    STUB_IMAGES="${R}:latest" STUB_REPO_DIGESTS="${R}@${A}\n" STUB_PUBLISHED="${B}" STUB_IMAGE_CONFIG="${CFG}"
expect update-available-multi-platform 10 "is now ${B} (MuseScore 4.7.9); running ${A}" \
    STUB_IMAGES="${R}:latest" STUB_REPO_DIGESTS="${R}@${A}\n" STUB_PUBLISHED="${B}" \
    STUB_IMAGE_CONFIG="{\"linux/amd64\":${CFG},\"linux/arm64\":${CFG}}"
expect platforms-disagree 1 "published platforms disagree" \
    STUB_IMAGES="${R}:latest" STUB_REPO_DIGESTS="${R}@${A}\n" STUB_PUBLISHED="${B}" \
    STUB_IMAGE_CONFIG="{\"linux/amd64\":${CFG},\"linux/arm64\":${CFG/4.7.9/4.7.8}}"
expect platform-label-missing 1 "no io.github.musescore-web.upstream.version label (linux/arm64)" \
    STUB_IMAGES="${R}:latest" STUB_REPO_DIGESTS="${R}@${A}\n" STUB_PUBLISHED="${B}" \
    STUB_IMAGE_CONFIG="{\"linux/amd64\":${CFG},\"linux/arm64\":{\"config\":{}}}"
expect update-version-label-missing 1 "has no io.github.musescore-web.upstream.version label" \
    STUB_IMAGES="${R}:latest" STUB_REPO_DIGESTS="${R}@${A}\n" STUB_PUBLISHED="${B}" \
    STUB_IMAGE_CONFIG='{"config":{"Labels":{}}}'
expect digest-from-other-repository-ignored 0 "is up to date (${R}:latest = ${A})" \
    STUB_IMAGES="${R}:latest" STUB_REPO_DIGESTS="example.org/mirror/musescore-web@${B}\n${R}@${A}\n" \
    STUB_PUBLISHED="${A}"
expect same-digest-listed-twice 0 "is up to date (${R}:latest = ${A})" \
    STUB_IMAGES="${R}:latest" STUB_REPO_DIGESTS="${R}@${A}\n${R}@${A}\n" STUB_PUBLISHED="${A}"
expect two-digests-from-repository 1 "has several digests from ${R}" \
    STUB_IMAGES="${R}:latest" STUB_REPO_DIGESTS="${R}@${A}\n${R}@${B}\n" STUB_PUBLISHED="${A}"
expect no-digest-from-repository 1 "has no digest from ${R}" \
    STUB_IMAGES="${R}:latest" STUB_REPO_DIGESTS="example.org/x@${A}\n" STUB_PUBLISHED="${A}"
expect registry-with-port 0 "is up to date (registry.local:5000/mw:4.7.8 = ${A})" \
    STUB_IMAGES="registry.local:5000/mw:4.7.8" STUB_REPO_DIGESTS="registry.local:5000/mw@${A}\n" STUB_PUBLISHED="${A}"
expect untagged-registry-with-port 0 "is up to date (registry.local:5000/mw = ${A})" \
    STUB_IMAGES="registry.local:5000/mw" STUB_REPO_DIGESTS="registry.local:5000/mw@${A}\n" STUB_PUBLISHED="${A}"
expect pinned-by-digest 0 "is pinned to ${R}@${A}" STUB_IMAGES="${R}@${A}"
expect two-images-configured 1 "expected exactly one image" STUB_IMAGES="${R}:latest"$'\n'"other/img:1"
expect no-compose-file 1 "no compose.yaml in ${WORK}/missing" MUSESCORE_DIR="${WORK}/missing"

exit "${failures}"
