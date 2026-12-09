# Third-party notices

The MuseScore Web container image combines software from several projects. Each component remains under
its own license. The GPL-3.0 license of this repository's packaging code ([LICENSE](LICENSE)) does not
relicense any of them. The table below is a map; the license and copyright files themselves are inside
every image, at the paths listed.

| Component | Origin | License | Notices in the image |
| --- | --- | --- | --- |
| MuseScore Studio | Official Linux AppImage from [musescore/MuseScore](https://github.com/musescore/MuseScore) releases, unmodified | GPL-3.0, with a font exception for documents that embed the bundled fonts | `/usr/share/doc/musescore-web/upstream/MuseScore/LICENSE.txt` |
| Third-party code compiled into MuseScore: vendored libraries (FluidSynth, FLAC, LAME, Opus, FreeType, KDDockWidgets, liblouis, Fraunhofer FDK AAC, and others), fonts (Bravura, Leland, Edwin, …), and dependencies the build downloads (HarfBuzz, VST3 SDK, mnxdom, nlohmann/json, …) | MuseScore source tree at the release commit, and the dependencies its build fetches | Various: LGPL, GPL, BSD, MIT, OFL, FDK AAC license and others | `/usr/share/doc/musescore-web/upstream/<project>/…`: every license and notice file from those sources, indexed with checksums in `NOTICES-INDEX.json` |
| MS Basic SoundFont | Bundled in the AppImage | MIT (derived from FluidR3Mono / FluidR3) | `/opt/musescore/share/mscore4portable-*/sound/MS Basic_License.md` |
| Qt 6 libraries and plugins | The Qt Company's prebuilt binaries, bundled by MuseScore in the AppImage (`/opt/musescore/lib`, `/opt/musescore/plugins`, `/opt/musescore/qml`) | LGPL-3.0 (some modules GPL-3.0 or other terms, per Qt's documentation) | Qt source release, see [SOURCE_COMPLIANCE.md](SOURCE_COMPLIANCE.md) |
| System libraries bundled in the AppImage (GnuTLS, libgcrypt, GLib, ICU, Kerberos, libxcb, libxkbcommon, and others) | Ubuntu 22.04 packages copied into the AppImage by MuseScore's build | Various (LGPL, GPL, MIT, BSD, …) | `/opt/musescore/share/doc/<package>/copyright` |
| Fallback libraries in the AppImage (`libjack`, `libOpenGL`, `libsystemd`, `libpipewire-0.3`) | Ubuntu 22.04 packages; PipeWire 1.0.4 built by MuseScore's CI | Various (PipeWire: MIT with LGPL parts) | `/opt/musescore/share/doc/` and the corresponding source release |
| Selkies (streaming server, web client, window manager) | [selkies-project/selkies](https://github.com/selkies-project/selkies), the release the base image ships, built with the patches in `patches/selkies` | MPL-2.0 | `/opt/selkies`, `/usr/share/selkies/web`; what it was built from in `/usr/share/doc/musescore-web/selkies-build-info.json` |
| LinuxServer.io base image scripts, s6-overlay | [linuxserver/docker-baseimage-selkies](https://github.com/linuxserver/docker-baseimage-selkies) | GPL-3.0 (LinuxServer.io); ISC (s6-overlay) | Upstream repositories |
| Debian 13 (trixie) packages, including Xvfb, PulseAudio, CUPS, fonts, and `libasound2-plugins` added by this image | Debian archive, via the base image | Various | `/usr/share/doc/<package>/copyright`; exact package list in each build's inventory |
| Packaging (Dockerfile, scripts, tests, docs) | This repository | GPL-3.0 | `/usr/share/doc/musescore-web/LICENSE` |

Not part of the image: the AppImage self-updater (`appimageupdatetool`), which the build deletes, and the
AppImage runtime stub, which is discarded when the AppImage is extracted.

## Per-build inventory

Each published build attaches `musescore-web-<build>-inventory.tar.gz` to its `source-musescore-X.Y.Z`
release. The archive contains:

- `record.json`: every pinned input (AppImage SHA-256, upstream commit, base image digest, license file hash)
- `sbom.spdx.json`: SPDX SBOM of the image
- `compliance/dpkg.tsv`: every Debian package with its version and source package
- `compliance/appimage-libraries.tsv`: every shared library bundled in the AppImage
- `compliance/appimage-notices.tar.gz`: every license and copyright file found in the AppImage
- `compliance/qt-version`: the Qt version read from the bundled `libQt6Core`

## Trademarks

MuseScore is a trademark of its owner. This project is not affiliated with, endorsed by or sponsored by
MuseScore, Muse Group or LinuxServer.io. The names appear only to identify the software the image
contains. The image uses a neutral icon rather than the MuseScore logo for its browser branding.
