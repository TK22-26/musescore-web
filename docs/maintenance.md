# Maintenance

This page is for whoever maintains the repository. Users only need [updating.md](updating.md).

## Workflows

| Workflow | Trigger | Does |
| --- | --- | --- |
| `release.yml` | Every 6 hours (`17 */6 * * *` UTC), manual dispatch, pushes to `main` that touch packaging inputs | Discover inputs, then build, test, publish and promote if anything changed |
| `ci.yml` | Pull requests, manual dispatch | Static checks, source collection and the full build and test gates. Never publishes; read-only token |
| `build-test.yml`, `source.yml` | Called by the two above | Shared build/test and source-collection jobs, so releases and pull requests run identical gates. `build-test.yml` runs once per platform, on a native runner (`ubuntu-24.04`, `ubuntu-24.04-arm`) |
| `selkies.yml` | Called by `build-test.yml` | Builds the patched Selkies per platform (cached per patch set), runs Selkies' own checks on the patches, and archives the patched source. See [patches/selkies](../patches/selkies/README.md) |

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
   architecture, builds the candidate from the exact input record and runs the gates (`scripts/smoke-test.sh`,
   through `scripts/run-smoke-test.sh`; see [Known upstream crashes](#known-upstream-crashes)). Then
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

### Registry rate limits

CI and release discovery use the job's read-only package access to resolve the Selkies base image.
Without credentials, or if GHCR denies the job token access to that public image, discovery tries
an anonymous pull of its manifest. The published image check keeps its own credentials and
`verify-public` always runs anonymously.

On HTTP 429 the Python registry client waits 15, 30, 60 and 120 seconds between attempts, adding
up to five seconds of jitter each time. It respects longer `Retry-After` values within an eight-minute
sleep budget per request. If throttling persists, discovery fails before building. A normal release
run will check the inputs again after the limit clears.

### What the release gates prove

Every gate runs on each platform, natively, against that platform's image. The candidate is deployed
with the published `compose.yaml` and PUID/PGID 1234, first with the default instance settings, then with
no spare, a limit of 3 and a 20-second grace period for the tab checks.

| Gate | Evidence |
| --- | --- |
| Labels, notices | OCI labels, upstream version, every license file and the checksummed notice index are in the image |
| Architecture, version | `file` on the MuseScore binary; `--long-version` reports the expected release |
| Startup | Init completes, HTTPS answers, the session manager answers, and exactly one spare instance is ready with a visible MuseScore window; its launcher's output is in the container log and its `instance.log`; MuseScore's log says it renders with software, as the record the manager writes for its version requires |
| Version, app window | MuseScore reports the expected version; its main window is at least 800 px wide and is the only window it shows: no startup dialog |
| Exposure | Only `127.0.0.1:3001` is published; inside the container only port 3001 listens on TCP (every Selkies session is on a Unix socket) |
| Auth | `/`, the instance API and an instance's page answer 401 without or with a wrong password, 200 with the right one |
| Origin | An authenticated WebSocket upgrade of an instance from a foreign origin is refused with 403 |
| CSRF | The instance API refuses to start a MuseScore for a request from another origin, marked cross-site, or without an `Origin` (403), and none is started |
| Non-root, hardening | MuseScore runs as the session user, never root; `sudo` is unusable |
| Instance directories | MuseScore's `TMPDIR` (with its IPC socket, named as the image records it for the close command) and `XDG_DATA_HOME` are the instance's own; there is no IPC socket in the shared `/tmp` |
| Links | MuseScore's environment names the link handler as `BROWSER`, with no `DEFAULT_BROWSER` and no executable `xdg-open` ahead of it. Driven with xdotool, the handler shows a sign-in link, copies it to the clipboard, refuses an address from another attempt, and delivers the matching one to a stand-in loopback listener |
| Audio routing, latency | MuseScore holds a playback stream on its instance's PulseAudio server, which Selkies streams to the browser. That stream buffers no more than the seeded output buffer, so the setting reached the audio path |
| Export | Simple and complex fixtures export to PDF, MIDI, MusicXML and MSCZ; the MSCZ reopens and re-exports without losing notation |
| Settings | The seeded scores folder, disabled in-app update check, output buffer, 2-minute autosave, completed first-launch setup and welcome dialog (off, counted as shown for this MuseScore version) and autostart persist in `/config` |
| Hand-over | Headless Chrome opens the address and is given the ready spare, renders it, and a new spare is started |
| A/V sync | MuseScore plays an 80-bar fixture with one note per bar and one bar per system. In the page, a probe on the audio output and the presented video frames time, bar by bar, the note against the first frame showing the cursor on its system. A bar counts only when that frame's display time is exact: the frame presented before it was seen with the cursor on the old system, and so was every frame decoded in between when the page missed a presentation. A system change is the heaviest frame to encode and decode, and on CI's shared 4-core runners the page misses its presentation in up to a fifth of the bars, so the fixture has 77 bars to measure for the 50 needed. Both are timed where they leave the browser: the output device's own latency, which the browser reports, is left out like the screen's (CI's device is a stand-in). The middle 80 % of the at least 50 bars measured must be within ATSC IS-191's limits (sound at most 15 ms early or 45 ms late), and no bar may be beyond what ITU-R BT.1359 finds detectable (45 ms early, 125 ms late). How much the offset changes over the run is reported but not judged: the lip sync changes it on purpose, in a step, when it trades its delay on the sound for a hold on the picture (`tests/browser/av-sync-analysis.mjs` gives the measurements). The page's lip sync (`window.selkiesAvSync`, sampled every second) must be asked for and on at the end of playback; the run reports how far it held the sound back and how far the picture. The run records it all in `av-sync.json` |
| Browser MIDI | MuseScore opens an empty two-bar score and connects by itself to `Browser MIDI`, the input device of the instance's seqd. In Chrome, a stand-in Web MIDI keyboard is connected through the page's control (the page must not ask for MIDI access before). With MuseScore in note input mode, it plays C4, E4, G4 and C5 with active sensing and 1500-message pitch-bend bursts between them. The saved score must hold exactly those four quarter notes; seqd must have taken between 8 and 200 messages, so system messages were left out and pitch bend thinned; and it must have emulated every sequencer call MuseScore made |
| Shutdown | `docker compose stop` ends every instance through the manager within the 45-second grace period |
| Persistence | Settings and scores survive container recreation, with the configured ownership; the address of an instance from before the restart shows the ended page |
| Tabs | Two tabs get instances of their own; a reload keeps its instance; a duplicated tab gets a new one and leaves the original connected; at the limit a tab gets the instance list and the API refuses with 503 |
| Tab isolation | The three MuseScore processes have different displays, runtime, temporary and data directories |
| App close | Ctrl+Q in one tab's MuseScore ends only that MuseScore, and its X server holds no key down afterwards; the others keep running, the instance and container stay up, and the desktop menu can relaunch it |
| Shared score | The same score opened in two tabs is reported open in both by the manager, and both tabs show the warning naming it |
| Manager restart | After SIGKILL, s6 restarts the session manager, which adopts all running instances; no MuseScore restarts, and a tab still renders |
| Browser | A second browser context reconnects to a tab's instance, and the first page shows that it was taken over; a closed tab's instance ends as idle after the grace period, and its address shows the ended page |
| Instance end | An ended instance leaves no process and no runtime directory |
| Profile | Real MuseScore sessions leave only files the manager knows how to handle; a closed instance's unsaved new score is copied to `scores/Recovered/`, owned by PUID, unchanged; `MuseScore4.ini` keeps its seeded keys |
| Restart rescue | After `docker kill`, the next start rescues the unsaved new score of the killed instance |
| TLS | Every MuseScore session of the run logs Qt's OpenSSL backend as active (Qt loads OpenSSL at run time; the image's OpenSSL 3 serves both platforms), so MuseScore's online features have HTTPS |
| Scores guard, settings guard | A missing or unwritable `/scores` mount, or `EXIT_ON_APP_CLOSE=true`, stops the container with an explicit message |
| Deployments | A second deployment from its own directory and port runs beside the first |
| Local network | That second deployment is published with `MUSESCORE_BIND` set to the runner's network address: Docker publishes it there alone, and `127.0.0.1` refuses the connection. Chrome opening that address is given the ready spare and renders it (the stream's and instance API's same-origin checks accept the network address without `MUSESCORE_ORIGIN`); a stream request naming another address of the host is refused with 403 |
| Inventory | Qt version, Debian package list, bundled libraries and notices recorded for compliance |
| Crashes | No process of the image dumped core at any point of the test, whether or not a gate depended on it, other than a known upstream crash (below). The test hands every core dump on the machine to `tests/core-handler.sh` while it runs. The diagnostics' `crashes/` folder lists each dump with where it faulted (`dumps.tsv`) and has a gdb backtrace of each dump from the image |

**Not automated** (residual risk, check by hand after major upgrades): a real MIDI keyboard, Web MIDI's permission prompts in Chrome, Edge and Firefox, audible sound in a real browser,
the delay from pressing play to hearing it, keyboard shortcuts across browsers, the clipboard between the session and a
real browser, file-dialog workflows, sign-in with a real MuseScore.com account (only the handler's relay
is tested), MuseScore actually invoking the handler (the tests check the environment Qt reads), tab
behaviour in Firefox and Safari (the gates use Chrome), and MuseScore's own autosave of a new score (the
rescue gate plants the autosave file).

### Known upstream crashes

`tests/known-crashes.json` lists crashes that were traced to a defect in MuseScore or another upstream
component and reported there. The crashes gate passes such a crash with a warning that links the report;
any other crash fails it. An entry matches only the exact defect it was made for: the file that faulted,
that file's GNU build ID, the faulting address in it and the signal. A new MuseScore build has a new build
ID, so the entry no longer matches it and the gate is strict again.

Such a crash can also take down a MuseScore that another gate was waiting for. `scripts/run-smoke-test.sh`
therefore runs the gates a second time when the first attempt failed and every crash of the image's
processes in it was a known one. The second attempt is the result. Its `retry` check says what failed the
first time and after which crash, and the first attempt's diagnostics are in `attempt-1/`. With any other
crash, or none, the first failure stands, and there is never a third attempt.

| Upstream report | MuseScore | Platform | Crash |
|---|---|---|---|
| [musescore/MuseScore#35988](https://github.com/musescore/MuseScore/issues/35988) | 4.7.8 | linux/amd64 | MuseScore's logger races at startup: the audio engine thread calls a log destination that the main thread adds and removes without the logger's lock. Seen twice in about 330 MuseScore starts in the tests; a crashed spare is replaced, and a tab whose own new MuseScore crashes is offered Try again |

To add an entry, take the `FAULT`, `BUILD_ID` and `SIGNAL` columns of the dump's line in the
diagnostics' `crashes/dumps.tsv` (`FAULT` is the file and the address, as `file+0xaddress`), confirm the
cause from the backtrace and the upstream source, and report it upstream first. Remove an entry once the
image moves to another build of that file, since it can no longer match.

A defect that corrupts memory has no fixed faulting address, so it cannot be listed here and has to be
contained instead. [musescore/MuseScore#35998](https://github.com/musescore/MuseScore/issues/35998)
(MuseScore's MIDI input thread reads its sequencer handle after closing it) is contained in
`src/seqemu/libseqemu_guard.c`; see [Closed input handles](../src/seqemu/README.md#closed-input-handles).

### The pinned Selkies launch

Each instance's Selkies session is started by `root/usr/local/bin/musescore-web-instance`, which follows
the base image's `svc-selkies/run` with the differences its header lists. The image build checks that
file against a reviewed SHA-256 (`reviewed_launch` in the `Dockerfile`) and fails when the base image
changes it. When that happens, compare the new `svc-selkies/run` with the old one, carry every relevant
change into `musescore-web-instance`, and update the hash. The build also fails when the Selkies web
client no longer has the single `<meta charset="utf-8">` that the tab guard is inserted after.

### The patched Selkies

The image runs Selkies with the lip sync patches in `patches/selkies`, built from the release the base
image ships. When the base image moves to another Selkies release, the image build fails until the
patches are rebased onto it; [patches/selkies/README.md](../patches/selkies/README.md) lists the steps.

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
