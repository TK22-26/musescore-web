# Maintenance

This page is for whoever maintains the repository. Users only need [updating.md](updating.md).

## Workflows

| Workflow | Trigger | Does |
| --- | --- | --- |
| `release.yml` | Every 6 hours (`17 */6 * * *` UTC), manual dispatch, pushes to `main` that touch packaging inputs | Discover inputs, then build, test, publish and promote if anything changed |
| `ci.yml` | Pull requests, manual dispatch | Static checks, source collection and the full build and test gates. Never publishes; read-only token |
| `build-test.yml`, `source.yml` | Called by the two above | Shared build/test and source-collection jobs, so releases and pull requests run identical gates. `build-test.yml` runs once per platform, on a native runner (`ubuntu-24.04`, `ubuntu-24.04-arm`) |

### Release flow

1. **discover**: `scripts/discover-release.py` resolves the latest *stable* upstream release (tags
   `vX.Y.Z` only; pre-releases and drafts are ignored), the AppImage SHA-256 (from upstream `checksums.txt`,
   cross-checked against GitHub's asset digest), the commit behind the tag, the base-image digest for
   `debiantrixie`, and a hash of this repository's packaging files. It compares the result with
   `release-state.json` and the registry, and builds only if something changed, the registry no longer
   matches the recorded state, or a run was forced.
2. **source**: `scripts/collect-source.py` assembles the corresponding source and the notices
   ([SOURCE_COMPLIANCE.md](../SOURCE_COMPLIANCE.md)).
3. **build-test**: for each platform in `PLATFORMS` (`discover-release.py`), on a runner of that
   architecture, builds the candidate from the exact input record and runs `scripts/smoke-test.sh`. Then
   generates the SBOM, scans it with Grype (report only), and saves the tested image and its layer diff IDs
   as artifacts.
4. **publish**: re-checks that every platform passed every gate, loads each exact tested image, and
   verifies its layers. Publishes the source releases and pushes each platform under its immutable
   `X.Y.Z-build.<run>.<attempt>-<arch>` tag. Then `scripts/promote.py assemble` checks each registry copy
   against the tested layers and architecture and writes the multi-platform index, which lists exactly
   those images, under `X.Y.Z-build.<run>.<attempt>`.
5. **attest**: provenance for the index and each platform image, and each platform's SBOM.
6. **promote**: `scripts/promote.py promote` verifies the index again and moves `X.Y.Z` and finally
   `latest` to its digest.
7. **record**: commits `release-state.json` (index and platform digests, each platform's gate results) to
   `main`, only for builds that moved `latest`.
8. **verify-public**: pulls every platform by digest without credentials.
9. **notify**: opens (or comments on) one `release-failure` issue when any job fails, and closes it after
   the next fully successful run.

`latest` is never moved by a historical rebuild (`upstream_tag` input) or a pre-release. A failed gate on any
platform stops the run before anything is pushed. A failure after the build tags are pushed leaves `latest`
on the previous good digest; the next scheduled run sees that the state is unchanged and rebuilds.

### What the release gates prove

Every gate runs on each platform, natively, against that platform's image.

| Gate | Evidence |
| --- | --- |
| Labels, notices | OCI labels, upstream version, every license file and the checksummed notice index are in the image |
| Architecture, version | `file` on the MuseScore binary; `--long-version` reports the expected release |
| Startup | Init completes, HTTPS answers, MuseScore runs and maps a visible window, using the published `compose.yaml` with PUID/PGID 1234 |
| Exposure, auth | Only `127.0.0.1:3001` is published; 401 without or with a wrong password, 200 with the right one |
| Origin | An authenticated WebSocket upgrade from a foreign origin is refused with 403 |
| Non-root, hardening | MuseScore runs as the session user, never root; `sudo` is unusable |
| Links | MuseScore's environment names the link handler as `BROWSER`, with no `DEFAULT_BROWSER` and no executable `xdg-open` ahead of it. Driven with xdotool, the handler shows a sign-in link, copies it to the clipboard, refuses an address from another attempt, and delivers the matching one to a stand-in loopback listener |
| Audio routing, latency | MuseScore holds a playback stream on the session's PulseAudio server, which Selkies streams to the browser. That stream buffers no more than the seeded output buffer, so the setting reached the audio path |
| Export | Simple and complex fixtures export to PDF, MIDI, MusicXML and MSCZ; the MSCZ reopens and re-exports without losing notation |
| Browser | Headless Chrome logs in and renders the streamed desktop (non-trivial, colourful frame). A second page with another screen size renders too, and `/api/sessions` lists both as controllers: it joined instead of taking over |
| Settings | The seeded scores folder, disabled in-app update check and autostart persist in `/config` |
| Persistence | Settings and scores survive container recreation, with the configured ownership |
| App close | Closing MuseScore leaves the session up, with a menu entry to relaunch it |
| Scores guard | A missing or unwritable `/scores` mount stops the container with an explicit message |
| Instances | A second instance from its own directory and port runs beside the first |
| TLS | Every MuseScore session of the run logs Qt's OpenSSL backend as active (Qt loads OpenSSL at run time; the image's OpenSSL 3 serves both platforms), so MuseScore's online features have HTTPS |
| Inventory | Qt version, Debian package list, bundled libraries and notices recorded for compliance |

**Not automated** (residual risk, check by hand after major upgrades): audible sound in a real browser,
end-to-end playback latency, keyboard shortcuts across browsers, the clipboard between the session and a
real browser, file-dialog workflows, sign-in with a real MuseScore.com account (only the handler's relay
is tested), and MuseScore actually invoking the handler (the tests check the environment Qt reads).

## Manual runs

```bash
gh workflow run release.yml                                  # normal discovery
gh workflow run release.yml -f force=true                    # rebuild even if nothing changed
gh workflow run release.yml -f upstream_tag=v4.7.7           # historical stable build (never moves latest)
gh run list --workflow release.yml --limit 5
```

Release runs never overlap: they share one concurrency group, so a run waits for the one in progress.
GitHub keeps only one *waiting* run per group, so a newer run (a schedule, a push, a dispatch) cancels
a run that is still waiting. Discovery always compares the current state, so nothing is lost for
scheduled and push runs. A manual run with `force` or `upstream_tag` can be replaced this way: if
`gh run list` shows it cancelled before it started, dispatch it again.

## Keeping the schedule alive

GitHub disables scheduled workflows in public repositories after 60 days without repository activity, and
emails the owner beforehand. The `record` job's commits to `release-state.json` count as activity whenever a
new build is published, which usually happens weekly because the base image is rebuilt often. If the
schedule is disabled anyway:

```bash
gh workflow enable release.yml
gh workflow run release.yml
```

## Maintainer responsibilities

- Read the `release-failure` issue when it opens. Typical causes: upstream changed the build (the source
  collector fails closed and names the statement to review), an upstream asset changed or was withdrawn
  (discovery refuses a downgrade), or a GUI regression in a new MuseScore or Selkies release.
- Review Dependabot pull requests for actions and the browser-test dependencies. CI runs the full gates on
  each one.
- Triage the Grype summary following [SECURITY.md](../SECURITY.md).
- Work through the open compliance items in [SOURCE_COMPLIANCE.md](../SOURCE_COMPLIANCE.md).
- To add a platform: an official AppImage for it, a base-image variant and a native GitHub runner must
  exist. Add it to `PLATFORMS` in `discover-release.py`, to the runner map in `build-test.yml` and to the
  platform pattern in `scripts/promote.py`, and run the gates through a pull request.

## Package visibility

The package is linked to this public repository through the `org.opencontainers.image.source` label, and
on its first publish it was created public. If it ever becomes private (for example after being re-created
in another account), the `verify-public` job fails. Restore the visibility under
**Package settings → Danger Zone → Change visibility**.
