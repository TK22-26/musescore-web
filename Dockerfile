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
# Stage 2: runtime image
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
# - Co-control: another tab or device of the same login joins the session
#   beside the first instead of taking it over; the first page keeps the
#   display size while it is in use. No view-only or gamepad links are
#   offered, and the sharing section is hidden: only the login opens the
#   session.
# - The streaming WebSocket accepts only the page's own origin: an empty
#   value is Selkies' same-origin default, which the base image opens to any
#   origin ('*'). Compose passes MUSESCORE_ORIGIN here when it is set.
# - Audio in 5 ms Opus frames instead of the 10 ms default, halving the delay
#   each frame adds.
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
  SELKIES_ENABLE_SHARING=true \
  SELKIES_ENABLE_SHARED=false \
  SELKIES_UI_SIDEBAR_SHOW_SHARING=false \
  SELKIES_ALLOWED_ORIGINS="" \
  SELKIES_AUDIO_FRAME_DURATION_MS=5 \
  BROWSER=/usr/local/bin/musescore-web-open-url \
  FILE_MANAGER_PATH=/scores \
  START_DOCKER=false \
  NO_STEAM=true \
  NO_GAMEPAD=true \
  NO_WEBCAM=true \
  S6_BEHAVIOUR_IF_STAGE2_FAILS=2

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

# the link handler must be runnable and importable with the packages above;
# that nothing comes before it in Qt's lookup (xdg-open, DEFAULT_BROWSER) is a
# property of the running session, checked by the release tests
RUN \
  test -x "${BROWSER}" && \
  python3 -I -c 'import sys; sys.path.insert(0, "/usr/local/lib/musescore-web"); import open_url, gi; gi.require_version("Gtk", "3.0"); from gi.repository import Gtk'

EXPOSE 3000 3001
