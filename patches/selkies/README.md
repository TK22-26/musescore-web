# Selkies patches: sound in time with the picture

The image runs Selkies, the streaming server and web client, with the patches in this directory applied
to the release `source.json` pins. They add lip sync to Selkies' WebSockets transport: playback sound
keeps time with the score's cursor on the screen.

## Why

Selkies sends sound and picture over the same WebSocket but plays each as soon as it arrives, so that a
remote desktop stays as responsive as it can
([selkies-project/selkies#620](https://github.com/selkies-project/selkies/issues/620)). Whenever the
server's video encoding falls behind, the picture arrives later than the sound. The A/V sync gate measured
the sound up to 69 ms ahead of the cursor on the arm64 runner, beyond what people notice (45 ms, ITU-R
BT.1359). Holding the sound back by that much costs latency, which does not matter while listening to
playback; drifting apart does.

## What the patches do

| Patch | Side | Change |
| --- | --- | --- |
| `0001` | pcmflux | `AudioFrame::is_quiet_mark`: tells the two-byte quiet mark, which carries no samples, from a frame that does |
| `0002` | server | The `av_sync` setting (`--av-sync`, `SELKIES_AV_SYNC`, off by default). A page that sends `_avsync,1` while it is on gets every audio and video frame behind the instant its content was captured: opcode `0x08`, a big-endian `i64` of `CLOCK_MONOTONIC` nanoseconds, then the original message. Video frames carry pixelflux's capture time. Audio frames carry the capture instant of their first sample, estimated from the earliest delivery bound over a two-second window (`crates/selkies/src/audio/capture_clock.rs`), since the sound server timestamps nothing |
| `0003` | web client | The least-squares sums the display refresh measurement fits with, shared (`lib/line-fit.ts`) |
| `0004` | web client | `AvSyncController` (`lib/av-sync.ts`): from the last two seconds of how long after capture the picture is shown and the sound reaches the output, the delay to hold the sound back by. It moves only when the difference leaves a 20 ms deadband, at most to 150 ms; it rises at once and falls only after a full window of lower readings |
| `0005` | web client | The playback worklet holds the sound back by the delay the page asks for: it grows the delay at a quiet moment (or after 1 s, with a fade), and shrinks it by dropping the oldest sound |
| `0006` | web client | Sends `_avsync,1` where the server's settings say it syncs, unwraps `0x08` in the socket worker and on the page, and carries each frame's capture instant beside it. If the server never wraps, the page behaves exactly as upstream |
| `0007` | web client | Measures the picture's lag (a canvas frame at the next animation frame of the thread that drew it, a `<video>` frame at its expected display time) and the sound's (its start on the page's clock, less the output latency and the delay held), feeds the controller on the 500 ms metrics tick, and publishes its state on `window.selkiesAvSync` |
| `0008` | web client | Two stream statistics, the A/V sync delay and the remaining skew, while a synced sample carries them |
| `0009` | web client | On a synced connection, a frame that arrives without a capture time, or with one that is not positive, is played or shown as before and kept out of the lag measurements (a bad one is logged); the stream statistics count a timed message at its size on the wire |
| `0010` | tests | Registers the new `tests/tools/av_sync_audit.ts` in Selkies' unit tier |

Frames the server has no capture time for, and pages that did not ask, are sent exactly as before. The
patches follow Selkies' own conventions (`AGENTS.md`), so they can be proposed upstream as they are.

## How they are built

`.github/workflows/selkies.yml`, called for every candidate image:

1. `scripts/selkies-patches.sh tree` fetches the pinned commit, checks that the pinned tag names it, and
   applies the patches in name order.
2. Selkies' own builds run on the result: `scripts/ci/build-web.sh` for the web client, and
   `infra/bundle/build.sh` for the bundle, inside Selkies' published toolchain image pulled by the digest
   in `source.json`. A bundle of the same patch set is taken from the Actions cache.
3. A check job runs Selkies' formatter, its settings reference check, clippy, the server's and pcmflux's
   unit tests, the web client's linters and type checks, and the audits of the client code the patches
   change or add (`tests/tools/*_audit.ts`) on the patched tree. It also archives the
   patched source, which the release publishes beside the image's other sources.

The `Dockerfile` installs the bundle, the interposers and the web client over the base image's. It stops
when the base image's `/opt/selkies/bin/selkies` is not the server of the pinned release
(`release_server_sha256`), or when the bundle was built from other patches (`scripts/selkies-patches.sh
hash`, recorded in the bundle's `build-info.json`).

## Moving to a new Selkies release

The image build fails with "is not the server of Selkies ..." once the base image ships another Selkies
release. Then:

1. Rebase the patches: clone Selkies at the new release tag, `git am` the patches here, resolve what no
   longer applies, and run the checks `selkies.yml` runs. Replace the `*.patch` files with
   `git format-patch --zero-commit --no-signature <tag>..` output.
2. Update `source.json`:
   - `tag` and `commit`: the release and the commit its tag names.
   - `release_server_sha256`: the SHA-256 of `bin/selkies` in the release's
     `selkies-<tag>-x86_64-linux-gnu.tar.gz` and `selkies-<tag>-aarch64-linux-gnu.tar.gz`. Check that the
     downloads match the digests GitHub lists for the release assets.
   - `toolchain.key`: `infra/bundle/toolchain.sh key` in the new release's tree.
   - `toolchain.digest`: the index digests of `ghcr.io/selkies-project/selkies/bundle-toolchain` tags
     `glibc-x86_64-<key>` and `glibc-aarch64-<key>`.
   - `node`: `NODE_VERSION` in the release's `.github/workflows/ci.yaml`.
3. Open a pull request. The A/V sync gate shows whether playback still keeps time with the cursor.
