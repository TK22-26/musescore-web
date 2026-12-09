# Source compliance

Publishing an image that contains MuseScore Studio redistributes GPL-3.0 and LGPL binaries. This document
records how the corresponding source is provided for every published image, and what remains open. It
is an engineering record, not legal advice.

## What is published, and where

For every image build, the release workflow publishes source **before** it pushes or tags the image. If
source collection or publication fails, the image is not published.

| Release | Contents | Published |
| --- | --- | --- |
| `source-musescore-X.Y.Z` | The bundle below, plus per-build files | Once per MuseScore version; each build verifies it and adds its files |
| `source-qt-A.B.C` | `qt-everywhere-src-A.B.C.tar.xz`, mirrored from download.qt.io and verified against Qt's published SHA-256 and MD5 | Once per Qt version |

The `source-musescore-X.Y.Z` bundle, assembled by [`scripts/collect-source.py`](scripts/collect-source.py):

| File | What it is |
| --- | --- |
| `musescore-studio-X.Y.Z-source.tar.xz` | The upstream tree at the exact commit the release tag points to, with submodules, built reproducibly from git (not GitHub's generated archive) |
| `deps--<name>-<commit>.tar.xz` | Every git dependency the CMake build fetches (FetchContent), at the pinned commit, followed recursively into the dependencies' own build files |
| `deps--<name>-<file>` | Every URL dependency the build fetches, verified against the hash the build declares where it declares one |
| `deps--<name>-<version>.cmake`, `deps--<archive>.7z` | `musescore/muse_deps` recipes and the source archives they select (HarfBuzz, VST3 SDK) |
| `deps--pipewire-<commit>.tar.xz` | PipeWire at the tag the Linux CI builds the bundled fallback `libpipewire-0.3.so.0` from |
| `source-manifest.json` | Every file with its SHA-256, origin, pinned commit or URL, and where in the build it is declared. Also lists the reviewed exclusions with reasons, and the shared Qt reference |
| `SHA256SUMS` | Checksums of all of the above |
| `musescore-web-packaging-<commit>.tar.gz` | This repository at the commit that built the image (Dockerfile and scripts) |
| `musescore-web-<build>-<arch>-inventory.tar.gz` | Input record, SBOM, package list and bundled notices for one build on one platform (`amd64`, `arm64`; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)) |

The same collection run extracts every license, copyright and notice file from those source trees (the
upstream tree, each fetched dependency, the muse_deps archives and PipeWire). The image build takes them
as a build context and installs them under `/usr/share/doc/musescore-web/upstream/`, with
`NOTICES-INDEX.json`. The build refuses notices collected for a different upstream commit, and the
release tests check every indexed file's checksum. This covers the notices that BSD-style, OFL and similar
licenses require to accompany binaries, which the AppImage itself does not carry.

Each image's `io.github.musescore-web.source-bundle` label and its `/usr/share/doc/musescore-web/build-info.json`
point to its source release.

## How completeness is enforced

The collector fails the run, which blocks publication, whenever:

- the upstream tag no longer points at the commit the image was built from;
- a CMake file contains a `FetchContent_Declare`, `ExternalProject_Add` or `file(DOWNLOAD)` that is not
  collected and not in the reviewed exclusion list;
- a download statement in upstream's Linux CI shell scripts (`buildscripts/ci/linux/**/*.sh`) is new or
  changed, or a reviewed one has disappeared;
- a git dependency is not pinned to a tag or commit, or a downloaded file does not match its declared hash;
- the Linux CI no longer installs Qt or builds PipeWire in the reviewed way.

The publish job also fails if the Qt version inside the tested image (read from `libQt6Core`) differs from
the Qt version whose source is referenced, or if an existing source release describes different sources
than a new collection.

Reviewed exclusions are listed with their reasons in `scripts/collect-source.py` (`EXCLUDED`,
`SHELL_FETCHES`) and copied into every `source-manifest.json`. They cover Windows-only and WebAssembly-only
inputs, unit-test frameworks, code-style tools, the AppImage packaging tools (linuxdeploy, appimagetool),
and the AppImage self-updater, which the Dockerfile deletes and so is not distributed. The MS Basic
SoundFont download is recorded as data: it is shipped as-is under its MIT license.

## Open items for owner review

These are not automated, and must be reviewed before relying on the published image as fully compliant:

1. **Ubuntu libraries bundled inside the AppImage.** MuseScore's CI copies about 45 shared libraries from
   its Ubuntu 22.04 build runner into the AppImage, for example GnuTLS, libgcrypt, GLib, libidn2,
   libunistring and libsystemd, several of them LGPL or GPL. The AppImage does not record the exact
   Ubuntu package revisions. Each build's inventory lists every bundled library and ships the Debian
   copyright files, and the matching sources are available from Ubuntu's archive (Launchpad keeps every
   published source revision). This repository does not yet identify the exact revision of each library or
   mirror its source. Options: (a) identify the exact revisions by comparing code sections against the
   published `.deb` files, then mirror those source packages; (b) rely on a written offer under GPL-3.0
   §6(b) / LGPL; (c) ask MuseScore how they meet this obligation for their own AppImage.
2. **Debian packages in the base image.** About 500 Debian 13 packages come from the LinuxServer.io base
   image. Each build records the exact package and source versions (`dpkg.tsv`), and the sources are
   available from the Debian archive and snapshot.debian.org. They are not mirrored here.
3. **Selkies bundle.** The image replaces the base image's Selkies (MPL-2.0) with the same release built
   with the patches in `patches/selkies`. Each image build attaches the patched source tree
   (`selkies-<version>-musescore-web-<patch set>-source.tar.xz`) to the source release, beside the
   packaging archive that holds the patches themselves. The Rust crates and npm packages the build
   fetches are not mirrored; they are the versions Selkies' `Cargo.lock` and `package-lock.json` pin,
   from crates.io and npm. The other programs the bundle carries (X servers, PulseAudio, D-Bus, CUPS)
   are the toolchain image's builds of the releases Selkies' scripts pin, as in the official bundle;
   their sources are not mirrored here either.

4. **Fraunhofer FDK AAC.** MuseScore statically links FDK AAC 2.0.3 (`src/framework/audio/thirdparty/fdk-aac`)
   for AAC audio export; its symbols are present in the shipped binary. The FDK AAC license is a free
   license, but the FSF considers it incompatible with the GPL, and it grants no patent rights. The image
   ships its `NOTICE` (see above), but redistributing the combined binary relies on MuseScore's licensing
   position. Review this before making the image public.

Until these items are resolved, do not describe this project as fully license-compliant.
