# Security

## Deployment model

MuseScore Web is a **remote desktop for one application, shared by everyone who has its login**. Each
browser tab gets its own MuseScore, but all of them run as the same user and share `/scores` and
MuseScore's preferences: anyone who can log in can open, change and delete every score, and can reconnect
to any running MuseScore from the instance list. Tabs keep people's work apart, not their access; they are
not a security boundary. For people who must not see each other's scores, run separate deployments
([deployment guide](docs/deployment.md#separate-deployments)).

The defaults are chosen so that a fresh deployment is not reachable from the network:

| Default | Why |
| --- | --- |
| Port published on `127.0.0.1:3001` only | Reach it through an SSH tunnel, a VPN, or an authenticated reverse proxy on the same host. `MUSESCORE_BIND` publishes it on the server's address on a local network instead, and there only; verified by the release tests |
| `PASSWORD` is required by `compose.yaml` | Basic authentication is always on, in the front proxy, for every page, the instance list and every MuseScore. It is defence in depth, not an internet-grade login |
| One port, TLS in the front proxy | nginx terminates HTTPS on port 3001 and is the only TCP listener. Each MuseScore's Selkies session listens on a Unix socket that only the proxy and the session manager use. Verified by the release tests |
| The instance API acts only for its own pages | Browsers send a cached login with requests from other sites, so the session manager refuses to start or stop a MuseScore unless the request comes from the page's own origin (or `MUSESCORE_ORIGIN`). Verified by the release tests |
| `HARDEN_DESKTOP=true` | Removes the base image's passwordless `sudo`, terminal emulators and `xdg-open`/`exo-open`, disables the sidebar command channel and hides the Desktop-mode switch. The release tests verify that `sudo` is unusable |
| No sharing links | The view-only and player sharing links are turned off and their sidebar section hidden (`SELKIES_ENABLE_SHARING=false`, `NO_GAMEPAD`); the container refuses to start with sharing turned on. Only the login opens a MuseScore. Set `SELKIES_AUDIT_WEBHOOK_URL` to be told of every connection |
| Streaming WebSocket limited to the page's own origin | The base image allows any origin (`*`); this image allows only the session's own address, or `MUSESCORE_ORIGIN` when set. Verified by the release tests |
| MIDI from the page reaches only its own MuseScore | A page's MIDI WebSocket passes the same login and the same origin check as the instance API, and only while its instance runs. It carries MIDI channel messages only, at most 1000 a second, to that instance's userspace sequencer (seqd), whose sockets are in a `0700` directory and take connections only from the application user. MuseScore loads the sequencer's library (`LD_PRELOAD`); no other process does, and nothing gets `/dev/snd` |
| Links open nowhere by themselves | There is no browser in the image and `xdg-open` stays disabled. Links MuseScore opens are shown in a window for you to copy. Its sign-in step only delivers an address that answers the sign-in in progress (same loopback port and `state`) |
| No Docker socket, `privileged`, host networking, extra capabilities or devices | `tests/check_compose.py` enforces this for `compose.yaml` in CI |
| MuseScore runs as the unprivileged `abc` user (your `PUID`/`PGID`) | Verified by the release tests |
| No Docker-in-Docker, Steam, gamepad or webcam shims | `START_DOCKER=false`, `NO_STEAM`, `NO_GAMEPAD`, `NO_WEBCAM` |

Do **not** publish port 3001 to the internet. On a local network, name the server's address there in
`MUSESCORE_BIND`, not `0.0.0.0`: `0.0.0.0` publishes on every interface, a public one included, and
Docker forwards published ports before host firewalls such as ufw or firewalld see the traffic
([Docker and ufw](https://docs.docker.com/engine/network/packet-filtering-firewalls/#docker-and-ufw)).
Everyone on that network who has the password can use every score. For remote access beyond an SSH
tunnel, use WireGuard/Tailscale or a reverse proxy with real authentication (OIDC, client certificates). If the proxy
rewrites the `Host` header, set `MUSESCORE_ORIGIN` to the address users open. See the
[Selkies security guide](https://docs.linuxserver.io/selkies/user-guide/security/) and
[reverse-proxy guide](https://docs.linuxserver.io/selkies/user-guide/reverse-proxy/).

The password is an environment variable, so anyone who can run `docker inspect` on the host can read
it. Treat Docker access on the host as equivalent to access to the scores. The image can also read the
password from a file (`SELKIES_BASIC_AUTH_PASSWORD_FILE`, e.g. a Docker secret). At start it stores only a
SHA-512 crypt hash of the password for the proxy, in `/run`, readable by the application user alone.

Each MuseScore itself listens on up to two ports inside the container: the one-off sign-in callback
(on a random port while a sign-in is in progress) and, while an extension uses it, its extension
WebSocket. Both bind every interface of the container. Only port 3001 is published, so they cannot be
reached from the host network, but other containers on the same Docker network can reach them. Compose
gives each deployment its own network: do not attach other containers to it.

## Supply chain

- Every input is pinned: the MuseScore AppImage by SHA-256 (cross-checked between upstream's
  `checksums.txt` and GitHub's asset digest), MuseScore's license file by SHA-256, the base image by digest,
  and GitHub Actions by full commit SHA (updated through Dependabot pull requests).
- Images are pushed only after every test passes. Promotion re-verifies that the registry image's layers
  are exactly the tested ones, and tags are moved by digest.
- Each published image has build-provenance attestations, for the multi-platform image and for each
  platform's image, and each platform's image has its SPDX SBOM attestation. Verify them with:

  ```bash
  gh attestation verify oci://ghcr.io/tk22-26/musescore-web@sha256:<digest> --owner TK22-26
  # a platform's own digest, for its SBOM:
  docker buildx imagetools inspect ghcr.io/tk22-26/musescore-web@sha256:<digest>
  gh attestation verify oci://ghcr.io/tk22-26/musescore-web@sha256:<platform-digest> --owner TK22-26 \
    --predicate-type https://spdx.dev/Document/v2.3
  ```

## Vulnerability reporting and triage

Every candidate image is scanned with Grype (from its SBOM). The counts by severity, and whether a fix
exists, are in the workflow run summary. Findings are **reported, not suppressed, and do not block
publication**: most come from the Debian base image or from libraries bundled inside the upstream
AppImage, which this project cannot patch on its own.

Triage policy for the maintainer:

1. **Fixed in Debian or the LinuxServer base:** the scheduled run picks up the new base digest and rebuilds
   automatically. No action is needed beyond confirming the run succeeded.
2. **In a library bundled inside the MuseScore AppImage:** report it upstream to MuseScore. The image is
   rebuilt when they release.
3. **Critical and remotely exploitable through the web session**, for example in Selkies itself: open an
   issue, consider pausing the release workflow, and tell users to restrict access until a fixed base is
   available.

No image is promised to be free of known vulnerabilities.

## Reporting a vulnerability in this packaging

Use GitHub's private vulnerability reporting for this repository (**Security → Report a vulnerability**).
Vulnerabilities in MuseScore Studio itself go to the
[MuseScore project](https://github.com/musescore/MuseScore/security). Vulnerabilities in Selkies or the
base image go to [LinuxServer.io](https://github.com/linuxserver/docker-baseimage-selkies).
