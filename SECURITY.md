# Security

## Deployment model

MuseScore Web is a **single-user remote desktop for one application**. Anyone who can reach and log in to
the web page fully controls the MuseScore session and can read, change and delete every file in
`/scores`. It is not a multi-tenant service and provides no isolation between users.

The defaults are chosen so that a fresh deployment is not reachable from the network:

| Default | Why |
| --- | --- |
| Port published on `127.0.0.1:3001` only | Reach it through an SSH tunnel, a VPN, or an authenticated reverse proxy on the same host |
| `PASSWORD` is required by `compose.yaml` | Basic authentication is always on. It is defence in depth, not an internet-grade login |
| `HARDEN_DESKTOP=true` | Removes the base image's passwordless `sudo`, terminal emulators and `xdg-open`/`exo-open`, disables the sidebar command channel and hides the Desktop-mode switch. The release tests verify that `sudo` is unusable |
| `SELKIES_ENABLE_SHARING=false` | No view-only or player sharing links. A second browser takes the session over instead of joining unseen |
| No Docker socket, `privileged`, host networking, extra capabilities or devices | `tests/check_compose.py` enforces this for `compose.yaml` in CI |
| MuseScore runs as the unprivileged `abc` user (your `PUID`/`PGID`) | Verified by the release tests |
| No Docker-in-Docker, Steam, gamepad or webcam shims | `START_DOCKER=false`, `NO_STEAM`, `NO_GAMEPAD`, `NO_WEBCAM` |

Do **not** publish port 3001 or 3000 to the internet. For remote access beyond an SSH tunnel, use
WireGuard/Tailscale or a reverse proxy with real authentication (OIDC, client certificates), and set
`SELKIES_ALLOWED_ORIGINS` to your own origin. See the
[Selkies security guide](https://docs.linuxserver.io/selkies/user-guide/security/) and
[reverse-proxy guide](https://docs.linuxserver.io/selkies/user-guide/reverse-proxy/).

The password is an environment variable, so anyone who can run `docker inspect` on the host can read
it. Treat Docker access on the host as equivalent to access to the scores. Selkies can also read the
password from a file (`SELKIES_BASIC_AUTH_PASSWORD_FILE`, e.g. a Docker secret); see the
[configuration reference](https://docs.linuxserver.io/selkies/user-guide/configuration/).

## Supply chain

- Every input is pinned: the MuseScore AppImage by SHA-256 (cross-checked between upstream's
  `checksums.txt` and GitHub's asset digest), MuseScore's license file by SHA-256, the base image by digest,
  and GitHub Actions by full commit SHA (updated through Dependabot pull requests).
- Images are pushed only after every test passes. Promotion re-verifies that the registry image's layers
  are exactly the tested ones, and tags are moved by digest.
- Each published image has a build-provenance attestation and an SPDX SBOM attestation. Verify them with:

  ```bash
  gh attestation verify oci://ghcr.io/tk22-26/musescore-web@sha256:<digest> --owner TK22-26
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
