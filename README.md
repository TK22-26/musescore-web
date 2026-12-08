# MuseScore Web (unofficial)

Run the full, official **MuseScore Studio** desktop application on a server and use it from a web
browser. You don't need a MuseScore account or a paid feature, and nothing is compiled on your host.

This is a community-maintained packaging project. The container runs the official MuseScore Studio Linux
AppImage, unmodified, on the [LinuxServer.io Selkies base image](https://docs.linuxserver.io/images/docker-baseimage-selkies/),
which streams the application window, audio, clipboard, file transfer and printing to the browser.

> **Not affiliated with or endorsed by MuseScore, Muse Group or LinuxServer.io.** "MuseScore" is a
> trademark of its owner and is used here only to say which software the image contains. Report problems
> with this packaging [here](../../issues), not to MuseScore.

## What you get

- The complete MuseScore Studio notation editor: the same engraving engine, playback with the bundled MS
  Basic SoundFont, and PDF, MIDI, MusicXML and native `.mscz` import/export.
- Scores saved to `./scores` on the host, with settings persisted in `./config`.
- New stable MuseScore releases and base-image security updates are picked up automatically. Each one is
  built, tested and published by GitHub Actions. Nothing changes on your server until you pull.

## Quick start (Ubuntu or any Linux with Docker)

Requires Docker Engine with the Compose v2 plugin ([install guide](https://docs.docker.com/engine/install/ubuntu/)).

```bash
mkdir musescore && cd musescore
curl -fsSLO https://raw.githubusercontent.com/TK22-26/musescore-web/main/compose.yaml
curl -fsSL https://raw.githubusercontent.com/TK22-26/musescore-web/main/.env.example -o .env
chmod 600 .env
mkdir -p config scores
# Edit .env: set a long unique MUSESCORE_PASSWORD, and PUID/PGID to the output of `id -u` / `id -g`.
docker compose config --quiet
docker compose pull
docker compose up -d
```

The service listens on the server's loopback interface only. From your computer, open a tunnel:

```bash
ssh -N -L 3001:127.0.0.1:3001 user@your-server
```

Then browse to **https://localhost:3001** and log in with `MUSESCORE_USER` / `MUSESCORE_PASSWORD`. The
certificate is self-signed on first start. [docs/deployment.md](docs/deployment.md#certificate) shows how
to verify its fingerprint or install your own. For permanent remote access use a VPN or an authenticated
reverse proxy; never publish the port to the internet. See [SECURITY.md](SECURITY.md).

## Using it

| Task | How |
| --- | --- |
| Open or save scores | MuseScore's default folder is `/scores`, which is `./scores` on the host |
| Copy files in or out | Use the Selkies sidebar **Files** panel (uploads land in `/scores`, click a file to download it), or copy into `./scores` on the server |
| Hear playback | Turn on **audio** in the Selkies sidebar. Browsers do not start audio without a click |
| Print | MuseScore's print dialog sends a PDF to your browser's print dialog |
| Reopen MuseScore after closing it | Right-click the empty desktop and choose **MuseScore Studio** (or **Relaunch**) |
| Full screen, clipboard, keyboard | Selkies sidebar. Some browser-reserved shortcuts work only in full screen |
| Use it from another tab or device | Open the same address and log in. Every page you open controls the same MuseScore side by side; none takes the session over |
| Enter notes | Computer keyboard (**N**, then the letters **A**–**G**) or MuseScore's on-screen piano (**View → Piano keyboard**). A MIDI keyboard on your computer cannot reach MuseScore (see below) |
| Follow a link MuseScore opens (help, tutorials) | A window shows the link: choose **Copy link** and paste it into your own browser |
| Sign in to MuseScore.com | Start the sign-in in MuseScore, open the link in your browser and sign in. Your browser then shows an error page for `127.0.0.1`: copy that page's address into the MuseScore window and choose **Finish sign-in** |

## Image tags

| Tag | Meaning |
| --- | --- |
| `latest` | Newest stable MuseScore release whose build passed every test. Moved only after the build tags and source were published |
| `X.Y.Z` | Newest tested build of MuseScore X.Y.Z (moves when the base image is updated) |
| `X.Y.Z-build.<run>.<attempt>` | One specific build. Never reused |
| `X.Y.Z-build.<run>.<attempt>-amd64`, `-arm64` | That build's image for one platform, which the build tag lists |
| `@sha256:<digest>` | The exact image. Pin this for fully reproducible deployments and rollback |

Every tag is a multi-platform image for **linux/amd64** and **linux/arm64**: Docker pulls the one that
matches your server. Each platform is built and tested natively, and a release is published only when
both pass every gate.

`release-state.json` in this repository records the inputs and digest of the build that `latest` points to.

## How releases are made

```mermaid
flowchart LR
    A[Every 6 h: discover stable release, AppImage checksum, base-image digest] --> B{Inputs changed?}
    B -- no --> Z[Stop]
    B -- yes --> C[Build a candidate per platform, amd64 and arm64]
    C --> D[Gates on each: GUI, two-page browser stream, auth, origin, links, exports, persistence, audio]
    C --> S[Collect corresponding source]
    D -- fail --> X[Open issue; published image unchanged]
    D -- all pass --> P[Publish source, push platform images, assemble and verify, attest]
    S --> P
    P --> L[Move X.Y.Z, then latest] --> R[Record release-state.json]
```

Details: [docs/updating.md](docs/updating.md) (users) and [docs/maintenance.md](docs/maintenance.md) (maintainers).

## Licenses and source code

- MuseScore Studio is GPL-3.0 software; the image also contains Qt (LGPL-3.0), other bundled libraries and
  Debian packages under their own licenses. See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
- The complete corresponding source for each MuseScore version, including every dependency its build
  downloads, is published as a [`source-musescore-X.Y.Z` release](../../releases). See
  [SOURCE_COMPLIANCE.md](SOURCE_COMPLIANCE.md) for what is included and the open items.
- The packaging code in this repository is licensed under [GPL-3.0](LICENSE). That does not relicense any
  upstream component.

## Known limitations

- **One person per instance.** Everyone with the login controls the same MuseScore and sees the same
  scores; your own extra tabs and devices join it side by side. For several people, run one instance each,
  with its own directory, port and password: [Several people](docs/deployment.md#several-people).
- **Playback is streamed**, so there is a delay between pressing play and hearing it: at least your
  network round trip plus encoding and buffering. It has not been measured end to end. It is fine for
  checking playback and too much for playing along live.
- **No MIDI keyboard input.** Browser streaming does not forward MIDI devices, so a keyboard on your
  computer cannot reach MuseScore. Use the computer keyboard or MuseScore's on-screen piano.
- **Muse Sounds / Muse Hub are not included**, and cannot be: their license does not allow
  redistribution. Whether you can install Muse Sounds yourself inside the container is untested.
- **Online features:** sign-in works through the copy-and-paste step above. The tests cover that step
  against a stand-in for MuseScore's listener, not a real MuseScore.com account. Saving to MuseScore.com is
  untested.
- Audible playback in a real browser is not covered by the automated tests (see
  [what is tested](docs/maintenance.md#what-the-release-gates-prove)).
- Files saved by a newer MuseScore may not open in an older one. Back up `./scores` before upgrading
  across major versions.

## Documentation

- [Deployment](docs/deployment.md): installation, access, certificates and storage
- [Updating and rollback](docs/updating.md)
- [Troubleshooting](docs/troubleshooting.md)
- [Security](SECURITY.md)
- [Maintenance](docs/maintenance.md): how the pipeline works and what the maintainer must do
