# syntax=docker/dockerfile:1
#
# MuseScore Web: unofficial, community-maintained packaging of the official
# MuseScore Studio Linux AppImage on the LinuxServer.io Selkies base image.
# Not affiliated with or endorsed by MuseScore / Muse Group or LinuxServer.io.
#
# Every upstream input is an explicit build argument produced by
# scripts/discover-release.py. Nothing here resolves a moving "latest"
# reference, and every argument is required: an empty value fails the build.

# Base image reference pinned by digest, e.g.
# ghcr.io/linuxserver/baseimage-selkies:debiantrixie@sha256:<digest>
ARG BASE_IMAGE

############################################################################
# Stage 1: download, verify and extract the official AppImage
############################################################################
FROM ${BASE_IMAGE} AS extract

ARG MUSESCORE_ASSET_URL
ARG MUSESCORE_ASSET_SHA256
ARG MUSESCORE_ASSET_SIZE
ARG MUSESCORE_ASSET_ARCH

COPY scripts/verify-asset.sh /tmp/verify-asset.sh

RUN \
  set -eu && \
  : "${MUSESCORE_ASSET_URL:?build argument required}" && \
  : "${MUSESCORE_ASSET_SHA256:?build argument required}" && \
  : "${MUSESCORE_ASSET_SIZE:?build argument required}" && \
  : "${MUSESCORE_ASSET_ARCH:?build argument required}" && \
  case "${MUSESCORE_ASSET_URL}" in \
    https://github.com/musescore/MuseScore/releases/download/*) ;; \
    *) echo "refusing asset URL outside the official release area: ${MUSESCORE_ASSET_URL}" >&2; exit 1 ;; \
  esac && \
  echo "**** download MuseScore AppImage ****" && \
  curl \
    --fail --silent --show-error --location \
    --proto '=https' --proto-redir '=https' --tlsv1.2 \
    --retry 5 --retry-all-errors --retry-delay 5 \
    -o /tmp/MuseScore.AppImage \
    "${MUSESCORE_ASSET_URL}" && \
  echo "**** verify MuseScore AppImage ****" && \
  bash /tmp/verify-asset.sh \
    /tmp/MuseScore.AppImage \
    "${MUSESCORE_ASSET_SHA256}" \
    "${MUSESCORE_ASSET_SIZE}" \
    "${MUSESCORE_ASSET_ARCH}" && \
  echo "**** extract MuseScore AppImage (no FUSE) ****" && \
  cd /tmp && \
  chmod 0755 MuseScore.AppImage && \
  ./MuseScore.AppImage --appimage-extract > /dev/null && \
  mv /tmp/squashfs-root /opt/musescore && \
  echo "**** drop the AppImage self-updater: containers are updated by pulling a new image ****" && \
  test -d /opt/musescore/appimageupdatetool.AppDir && \
  rm -rf /opt/musescore/appimageupdatetool.AppDir && \
  chmod -R u=rwX,go=rX /opt/musescore && \
  test -x /opt/musescore/AppRun && \
  test -x /opt/musescore/bin/mscore4portable && \
  rm -f /tmp/MuseScore.AppImage /tmp/verify-asset.sh

############################################################################
# Stage 2: the userspace ALSA sequencer that brings browser MIDI to MuseScore
# (src/seqemu), built and tested on the base image itself, so libseqemu.so
# needs no newer glibc than the runtime has
############################################################################
FROM ${BASE_IMAGE} AS seqemu

RUN \
  set -eu && \
  apt-get update && \
  DEBIAN_FRONTEND=noninteractive apt-get install --no-install-recommends -y \
    gcc make libc6-dev libasound2-dev alsa-utils && \
  rm -rf /var/lib/apt/lists/*

COPY src/seqemu /build/src/seqemu
COPY tests/seqemu /build/tests/seqemu

# the tests drive the built library and daemon through the real alsa-lib,
# aconnect and aseqdump
RUN make -C /build/src/seqemu O=/out test

############################################################################
# Stage 3: runtime image
############################################################################
FROM ${BASE_IMAGE}

ARG BASE_IMAGE
ARG MUSESCORE_VERSION
ARG MUSESCORE_TAG
ARG MUSESCORE_COMMIT
ARG MUSESCORE_ASSET_NAME
ARG MUSESCORE_ASSET_SHA256
ARG PACKAGING_REPOSITORY
ARG PACKAGING_REVISION
ARG IMAGE_VERSION
ARG IMAGE_CREATED
ARG SOURCE_BUNDLE_URL
ARG BUILD_INFO_JSON

# The base image's attribution labels (vendor, authors, maintainer, created,
# ref.name, build_version) describe the LinuxServer.io base build. Every one is
# overridden so that this image is never presented as a LinuxServer.io build.
LABEL \
  org.opencontainers.image.title="MuseScore Web (unofficial)" \
  org.opencontainers.image.description="Unofficial, community-maintained packaging of MuseScore Studio for use from a web browser. Not affiliated with or endorsed by MuseScore / Muse Group or LinuxServer.io." \
  org.opencontainers.image.version="${IMAGE_VERSION}" \
  org.opencontainers.image.ref.name="${IMAGE_VERSION}" \
  org.opencontainers.image.created="${IMAGE_CREATED}" \
  org.opencontainers.image.revision="${PACKAGING_REVISION}" \
  org.opencontainers.image.vendor="${PACKAGING_REPOSITORY}" \
  org.opencontainers.image.authors="${PACKAGING_REPOSITORY}" \
  maintainer="${PACKAGING_REPOSITORY}" \
  build_version="musescore-web ${IMAGE_VERSION}" \
  org.opencontainers.image.source="${PACKAGING_REPOSITORY}" \
  org.opencontainers.image.url="${PACKAGING_REPOSITORY}" \
  org.opencontainers.image.documentation="${PACKAGING_REPOSITORY}#readme" \
  org.opencontainers.image.licenses="GPL-3.0-only AND LicenseRef-Third-Party-See-THIRD_PARTY_NOTICES" \
  org.opencontainers.image.base.name="${BASE_IMAGE}" \
  io.github.musescore-web.upstream.version="${MUSESCORE_VERSION}" \
  io.github.musescore-web.upstream.tag="${MUSESCORE_TAG}" \
  io.github.musescore-web.upstream.commit="${MUSESCORE_COMMIT}" \
  io.github.musescore-web.upstream.asset="${MUSESCORE_ASSET_NAME}" \
  io.github.musescore-web.upstream.asset-sha256="${MUSESCORE_ASSET_SHA256}" \
  io.github.musescore-web.source-bundle="${SOURCE_BUNDLE_URL}"

# Container defaults. Users can override any of these at runtime.
# - X11 is the tested display stack (PIXELFLUX_WAYLAND=false).
# - HARDEN_DESKTOP removes sudo, terminals and xdg-open from the session;
#   file transfer, the files panel and printing are re-enabled explicitly
#   because they are part of the score import/export workflow.
# - No Docker-in-Docker, Steam shim, gamepad or webcam devices.
# - Every browser tab gets a MuseScore of its own (svc-musescore-sessions):
#   a page opening another tab's MuseScore takes it over, so sharing is off.
#   No view-only or gamepad links are offered, and the sharing section is
#   hidden: only the login opens a session.
# - The MUSESCORE_* values are the defaults of the per-tab instances: at most
#   4 at once (and only while the container has 1536 MiB free when it has a
#   memory limit), one of them started ahead for the next tab, a closed tab's
#   MuseScore kept 30 minutes to reconnect, never-saved new scores rescued to
#   /scores/Recovered. docs/deployment.md describes each one.
# - Streaming WebSockets and the instance API accept only the page's own
#   origin: an empty value is Selkies' same-origin default, which the base
#   image opens to any origin ('*'). Compose passes MUSESCORE_ORIGIN here
#   when it is set.
# - Audio in 5 ms Opus frames instead of the 10 ms default, halving the delay
#   each frame adds.
# - Sound kept in time with the picture (SELKIES_AV_SYNC, a setting of the
#   patched Selkies below): the page holds playback sound back, or the
#   picture (up to 50 ms), so that the sound plays 5 to 25 ms after the
#   cursor reaches it, inside broadcast's limits (ATSC IS-191: at most 15 ms
#   early, 45 ms late), and the score's cursor and what is heard agree.
# - Links MuseScore opens go to musescore-web-open-url ($BROWSER), which shows
#   them for the user's own browser and completes MuseScore sign-in; xdg-open
#   stays disabled by HARDEN_DESKTOP and the image has no web browser.
# - A failing init step stops the container instead of leaving it half up.
ENV \
  TITLE="MuseScore Web (unofficial)" \
  LSIO_FIRST_PARTY=false \
  PIXELFLUX_WAYLAND=false \
  HARDEN_DESKTOP=true \
  SELKIES_FILE_TRANSFERS="upload,download" \
  SELKIES_UI_SIDEBAR_SHOW_FILES=true \
  SELKIES_PRINTING_ENABLED=true \
  SELKIES_ENABLE_SHARING=false \
  SELKIES_ENABLE_SHARED=false \
  SELKIES_UI_SIDEBAR_SHOW_SHARING=false \
  SELKIES_ALLOWED_ORIGINS="" \
  SELKIES_AUDIO_FRAME_DURATION_MS=5 \
  SELKIES_AV_SYNC=true \
  BROWSER=/usr/local/bin/musescore-web-open-url \
  FILE_MANAGER_PATH=/scores \
  START_DOCKER=false \
  NO_STEAM=true \
  NO_GAMEPAD=true \
  NO_WEBCAM=true \
  S6_BEHAVIOUR_IF_STAGE2_FAILS=2 \
  MUSESCORE_MAX_INSTANCES=4 \
  MUSESCORE_INSTANCE_MEMORY_MB=1536 \
  MUSESCORE_SPARE_INSTANCES=1 \
  MUSESCORE_DETACHED_GRACE=30m \
  MUSESCORE_ATTACH_TIMEOUT=2m \
  MUSESCORE_START_TIMEOUT=60s \
  MUSESCORE_STOP_TIMEOUT=10s \
  MUSESCORE_RESCUE_DIR=/scores/Recovered

COPY --from=extract /opt/musescore /opt/musescore

# License and notice files of MuseScore and every component compiled into it
# (vendored libraries, fonts, fetched dependencies), extracted from the exact
# corresponding source by scripts/collect-source.py --notices-out. Supplied as
# a named build context: docker build --build-context upstream-notices=DIR
COPY --from=upstream-notices / /usr/share/doc/musescore-web/upstream/

RUN \
  set -eu && \
  : "${MUSESCORE_VERSION:?build argument required}" && \
  : "${PACKAGING_REPOSITORY:?build argument required}" && \
  : "${BUILD_INFO_JSON:?build argument required}" && \
  : "${MUSESCORE_COMMIT:?build argument required}" && \
  : "${IMAGE_VERSION:?build argument required}" && \
  : "${IMAGE_CREATED:?build argument required}" && \
  echo "**** verify the upstream notices belong to this MuseScore commit ****" && \
  python3 -c 'import json,sys; sys.exit(json.load(open(sys.argv[1]))["upstream"]["commit"] != sys.argv[2])' \
    /usr/share/doc/musescore-web/upstream/NOTICES-INDEX.json "${MUSESCORE_COMMIT}" && \
  test -s /usr/share/doc/musescore-web/upstream/MuseScore/LICENSE.txt && \
  echo "**** install runtime dependencies ****" && \
  apt-get update && \
  DEBIAN_FRONTEND=noninteractive apt-get install --no-install-recommends -y \
    libasound2-plugins \
    nginx \
    openssl \
    python3-gi \
    gir1.2-gtk-3.0 && \
  echo "**** route ALSA output to the session PulseAudio server ****" && \
  printf '%s\n' \
    'pcm.!default { type pulse }' \
    'ctl.!default { type pulse }' \
    > /etc/asound.conf && \
  echo "**** verify MuseScore links and reports the expected version ****" && \
  if LD_LIBRARY_PATH=/opt/musescore/lib ldd /opt/musescore/plugins/platforms/libqxcb.so | grep 'not found'; then \
    echo "Qt xcb platform plugin has unresolved libraries" >&2; exit 1; \
  fi && \
  mkdir -p /tmp/version-check && \
  REPORTED_VERSION="$(HOME=/tmp/version-check QT_QPA_PLATFORM=offscreen /opt/musescore/AppRun --long-version 2>/dev/null)" && \
  echo "AppRun --long-version: ${REPORTED_VERSION}" && \
  case "${REPORTED_VERSION}" in \
    *"${MUSESCORE_VERSION}"*) ;; \
    *) echo "MuseScore reports '${REPORTED_VERSION}', expected ${MUSESCORE_VERSION}" >&2; exit 1 ;; \
  esac && \
  echo "**** scores directory ****" && \
  mkdir -p /scores && \
  chown abc:abc /scores && \
  echo "**** build metadata and notices ****" && \
  mkdir -p /usr/share/doc/musescore-web && \
  printf '%s\n' "${BUILD_INFO_JSON}" > /usr/share/doc/musescore-web/build-info.json && \
  python3 -m json.tool /usr/share/doc/musescore-web/build-info.json > /dev/null && \
  printf '%s\n' \
    '' \
    '  MuseScore Web (unofficial community packaging)' \
    "  MuseScore Studio ${MUSESCORE_VERSION}" \
    "  ${PACKAGING_REPOSITORY}" \
    '  Not affiliated with MuseScore / Muse Group or LinuxServer.io.' \
    '' \
    > /etc/s6-overlay/s6-rc.d/init-adduser/branding && \
  echo "**** cleanup ****" && \
  apt-get autoclean && \
  rm -rf \
    /var/lib/apt/lists/* \
    /var/tmp/* \
    /tmp/*

COPY LICENSE THIRD_PARTY_NOTICES.md SOURCE_COMPLIANCE.md /usr/share/doc/musescore-web/
COPY root/ /

# Browser MIDI: the userspace ALSA sequencer from the seqemu stage, where it passed its tests
COPY --from=seqemu /out/seqd /out/libseqemu.so /usr/local/lib/musescore-web/seqemu/

# The Selkies this image runs: the release the base image ships, with the lip
# sync patches of patches/selkies applied (patches/selkies/README.md), built
# and checked by .github/workflows/selkies.yml and supplied as a named build
# context: docker build --build-context selkies-build=DIR. It replaces the base
# image's bundle, its interposers and its web client. The build stops when the
# base image's server is not the release the patches were made for (by the
# checksum of that release's server for this architecture), or when the bundle
# was built from other patches than these.
RUN \
  --mount=type=bind,source=scripts/selkies-patches.sh,target=/tmp/selkies-patches.sh \
  --mount=type=bind,source=patches/selkies,target=/tmp/selkies-patches \
  --mount=type=bind,from=selkies-build,target=/tmp/selkies-build \
  set -eu && \
  arch="$(uname -m)" && \
  tag="$(sh /tmp/selkies-patches.sh get /tmp/selkies-patches tag)" && \
  commit="$(sh /tmp/selkies-patches.sh get /tmp/selkies-patches commit)" && \
  patches="$(sh /tmp/selkies-patches.sh hash /tmp/selkies-patches)" && \
  release_server="$(sh /tmp/selkies-patches.sh get /tmp/selkies-patches release_server_sha256 "${arch}")" && \
  echo "**** the base image ships Selkies ${tag} ****" && \
  if ! echo "${release_server}  /opt/selkies/bin/selkies" | sha256sum --check --status; then \
    echo "the base image's /opt/selkies/bin/selkies (sha256 $(sha256sum /opt/selkies/bin/selkies | cut -d' ' -f1)) is not the server of Selkies ${tag} for ${arch}:" >&2; \
    echo "rebase patches/selkies onto the release the base image ships and update source.json (patches/selkies/README.md)" >&2; \
    exit 1; \
  fi && \
  echo "**** the bundle was built from these patches ****" && \
  python3 -I -c 'import json, sys; info = json.load(open(sys.argv[1])); expected = dict(zip(("patches_sha256", "tag", "commit", "arch"), sys.argv[2:])); wrong = [f"{key} is {info.get(key)!r}, expected {value!r}" for key, value in expected.items() if info.get(key) != value]; [print(f"selkies-build: {line}", file=sys.stderr) for line in wrong]; sys.exit(1 if wrong else 0)' \
    /tmp/selkies-build/build-info.json "${patches}" "${tag}" "${commit}" "${arch}" && \
  bundle="selkies-${tag}-${arch}-linux-gnu" && \
  bundle_sha256="$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["bundle_sha256"])' /tmp/selkies-build/build-info.json)" && \
  echo "${bundle_sha256}  /tmp/selkies-build/${bundle}.tar.gz" | sha256sum --check --strict && \
  echo "**** install the patched bundle, interposers and web client ****" && \
  rm -rf /opt/selkies && \
  tar -xzf "/tmp/selkies-build/${bundle}.tar.gz" -C /opt --no-same-owner && \
  mv "/opt/${bundle}" /opt/selkies && \
  for interposer in selkies_input_interposer.so selkies_v4l2_interposer.so; do \
    test -f "/usr/lib/${interposer}" || { echo "the base image has no /usr/lib/${interposer} to replace" >&2; exit 1; }; \
    cp "/opt/selkies/lib/selkies/preload/${interposer}" "/usr/lib/${interposer}"; \
  done && \
  rm -rf /usr/share/selkies/web && \
  cp -a /tmp/selkies-build/web /usr/share/selkies/web && \
  chown -R root:root /usr/share/selkies/web && \
  test -f /usr/share/selkies/web/index.html && \
  cp /tmp/selkies-build/build-info.json /usr/share/doc/musescore-web/selkies-build-info.json && \
  version="$(selkies --version | head -n 1)" && \
  echo "${version}" && \
  case "${version}" in \
    "selkies ${tag} "*) ;; \
    *) echo "the installed server reports '${version}', expected selkies ${tag}" >&2; exit 1 ;; \
  esac

# One Selkies session per browser tab (musescore-web-instance, started by the
# session manager) replaces the base image's single desktop and the service
# that stops the container when that desktop's application exits.
# reviewed_launch is the SHA-256 of the base image's svc-selkies/run as
# reviewed: the Selkies command line in musescore-web-instance follows it. When
# a base image update changes it, the build stops here so that the launcher is
# reviewed against the new one instead of drifting from it.
# The web client is the patched Selkies' (above), with the tab guard loaded first: the
# anchor is the first element of the page, before every script of the client.
RUN \
  set -eu && \
  reviewed_launch=3b0b1b7e028cef28271b60747791a7910bb225448f5534567f91e958825af3d3 && \
  if ! echo "${reviewed_launch}  /etc/s6-overlay/s6-rc.d/svc-selkies/run" | sha256sum --check --status; then \
    echo "the base image's svc-selkies/run changed (sha256 $(sha256sum /etc/s6-overlay/s6-rc.d/svc-selkies/run | cut -d' ' -f1)):" >&2; \
    echo "review root/usr/local/bin/musescore-web-instance against it, then update reviewed_launch in the Dockerfile" >&2; \
    exit 1; \
  fi && \
  rm \
    /etc/s6-overlay/s6-rc.d/user/contents.d/svc-selkies \
    /etc/s6-overlay/s6-rc.d/user/contents.d/svc-app-exit && \
  cp -a /usr/share/selkies/web /usr/share/musescore-web/client && \
  cp /usr/share/musescore-web/client-overlay/msw-guard.js /usr/share/musescore-web/client-overlay/midi-bridge.js \
    /usr/share/musescore-web/client/ && \
  anchor='<meta charset="utf-8">' && \
  scripts='<script src="msw-guard.js"></script><script src="midi-bridge.js"></script>' && \
  index=/usr/share/musescore-web/client/index.html && \
  count="$(grep -o -F "${anchor}" "${index}" | wc -l)" && \
  if [ "${count}" -ne 1 ]; then \
    echo "${index}: expected ${anchor} exactly once, found ${count}; place the tab guard by hand" >&2; \
    exit 1; \
  fi && \
  sed -i "s#${anchor}#&${scripts}#" "${index}" && \
  test "$(grep -o -F "${scripts}" "${index}" | wc -l)" -eq 1

# What depends on the MuseScore version installed:
#   - the record that has MuseScore render with software rather than OpenGL,
#     which the session manager writes into every instance's data directory:
#     MuseScore takes it only when it names its own version (sessiond/profile.py);
#   - the name of MuseScore's IPC server, musescore-app-ipc-<major version>
#     (src/framework/multiwindows/internal/multiprocess/ipc/ipc.h), through
#     which musescore-web-instance-close asks an instance's MuseScore to quit;
#   - in the settings a new deployment starts with, the version whose welcome
#     dialog counts as shown. Every tab starts a MuseScore of its own, and
#     MuseScore shows its startup dialogs on every start, forcing the welcome
#     dialog on while this version is older than its own (StartupScenario).
#     With the installed version here, and the dialog off, a tab opens on
#     MuseScore itself; an image with a newer MuseScore shows it again once.
RUN \
  set -eu && \
  major="${MUSESCORE_VERSION%%.*}" && \
  case "${major}" in ''|*[!0-9]*) echo "cannot take a major version from '${MUSESCORE_VERSION}'" >&2; exit 1 ;; esac && \
  printf 'musescore-app-ipc-%s\n' "${major}" > /usr/share/musescore-web/musescore-ipc-server && \
  printf '%s\n' "${MUSESCORE_VERSION}" > /usr/share/musescore-web/musescore-version && \
  settings=/defaults/MuseScore4.ini && \
  test "$(grep -c -x '\[application\]' "${settings}")" -eq 1 && \
  ! grep -q '^welcomeDialogLastShownVersion=' "${settings}" && \
  sed -i "/^\[application\]\$/a welcomeDialogLastShownVersion=${MUSESCORE_VERSION}" "${settings}" && \
  test "$(grep -c -x "welcomeDialogLastShownVersion=${MUSESCORE_VERSION}" "${settings}")" -eq 1

# The programs must run with the packages above, and the proxy configuration
# must load (with a throwaway certificate and login standing in for the ones
# init-musescore-config provides at start). That nothing comes before the link
# handler in Qt's lookup (xdg-open, DEFAULT_BROWSER) is a property of the
# running session, checked by the release tests.
RUN \
  set -eu && \
  for program in "${BROWSER}" musescore-web-sessiond musescore-web-instance musescore-web-instance-close \
      musescore-web-certwatch start-musescore; do \
    command -v "${program}" > /dev/null || { echo "${program} is missing or not executable" >&2; exit 1; }; \
  done && \
  python3 -I -B -c 'import sys; sys.path.insert(0, "/usr/local/lib/musescore-web"); import open_url, close_instance, sessiond.main, gi; gi.require_version("Gtk", "3.0"); from gi.repository import Gtk' && \
  install -d /run/musescore-web/nginx /tmp/nginx-check && \
  openssl req -x509 -nodes -days 1 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -subj /CN=check \
    -keyout /tmp/nginx-check/cert.key -out /tmp/nginx-check/cert.pem 2> /dev/null && \
  printf 'check:%s\n' "$(openssl passwd -6 check)" > /tmp/nginx-check/htpasswd && \
  sed \
    -e 's#/config/ssl/#/tmp/nginx-check/#' \
    -e 's#/run/musescore-web/htpasswd#/tmp/nginx-check/htpasswd#' \
    /etc/musescore-web/nginx.conf > /tmp/nginx-check/nginx.conf && \
  test "$(grep -c '/tmp/nginx-check/' /tmp/nginx-check/nginx.conf)" -eq 3 && \
  nginx -e stderr -t -q -c /tmp/nginx-check/nginx.conf && \
  rm -rf /tmp/nginx-check /run/musescore-web

EXPOSE 3001
