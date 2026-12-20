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

The release tests also found the other way round. In Chrome, where the picture reaches the screen through a
`<video>`, its lag stepped down by one display refresh (18 to 22 ms) at some moment 10 to 30 s into
playback and stayed there: the browser started expecting its frames on the screen a refresh sooner. The
sound then reached the listener about 22 ms after its picture, and with no delay left to shed, holding the
sound back could not help. So the sync holds the picture back instead where the sound is the later one, by
50 ms at most: a held picture delays everything on the screen, every answer to a click or a key included.

The first gate runs with the picture hold failed on amd64, twice, with the sound early: once the hold was on,
the bars' median put the sound 7 to 10 ms ahead of the cursor and a tenth of them more than 15 ms ahead,
past what ATSC IS-191 accepts, while the sync read only 3 to 4 ms. The hold's timers let frames go up to
4 ms late (`setTimeout` drops a fraction of a millisecond, and a timer set from a timer more than five deep
waits at least 4 ms), and the sync took that lateness off the picture's lag as if it had asked for it. And
aiming the two level, its 10 ms deadband let it rest with the sound early while each bar's picture varies
about 12 ms either way, partly because a cursor move waits up to a refresh for the next capture. So the
hold's timers never fire early, only the hold the sync asked for comes off a frame's lag, and the sync aims
at the sound 15 ms behind the picture: the middle of the window ATSC IS-191 accepts, 15 ms early to 45 ms
late.

## What the patches do

| Patch | Side | Change |
| --- | --- | --- |
| `0001` | pcmflux | `AudioFrame::is_quiet_mark`: tells the two-byte quiet mark, which carries no samples, from a frame that does |
| `0002` | server | The `av_sync` setting (`--av-sync`, `SELKIES_AV_SYNC`, off by default). A page that sends `_avsync,2` while it is on gets every audio and video frame behind the instant its content was captured: opcode `0x0a`, a big-endian `i64` of `CLOCK_MONOTONIC` nanoseconds, then the original message. Video frames carry pixelflux's capture time. Audio frames carry the capture instant of their first sample, estimated from the earliest delivery bound over a two-second window (`crates/selkies/src/audio/capture_clock.rs`), since the sound server timestamps nothing |
| `0003` | web client | The least-squares sums the display refresh measurement fits with, shared (`lib/line-fit.ts`) |
| `0004` | web client | `AvSyncController` (`lib/av-sync.ts`): from the last two seconds of how long after capture the picture is shown and the sound reaches the output, the delay to hold the sound back by (from `0013`, one signed offset that holds the picture back instead where the sound is the later one; from `0016`, aimed at the sound 15 ms behind the picture rather than level). It moves only when the difference leaves a deadband (20 ms here, 10 ms from `0011`), at most to 150 ms; it rises at once and falls only after a full window of lower readings |
| `0005` | web client | The playback worklet holds the sound back by the delay the page asks for: it grows the delay at a quiet moment (or after 1 s, with a fade), and shrinks it by dropping the oldest sound |
| `0006` | web client | Sends `_avsync,2` where the server's settings say it syncs, unwraps `0x0a` in the socket worker and on the page, and carries each frame's capture instant beside it. If the server never wraps, the page behaves exactly as upstream |
| `0007` | web client | Measures the picture's lag (a canvas frame at the next animation frame of the thread that drew it, a `<video>` frame at its expected display time; from `0013`, less the time the frame was held back, and from `0015` less only the hold the sync gave it) and the sound's (its start on the page's clock, less the output latency and the delay held), feeds the controller on the 500 ms metrics tick, and publishes its state on `window.selkiesAvSync` |
| `0008` | web client | Two stream statistics, the A/V sync delay and the remaining skew, while a synced sample carries them |
| `0009` | web client | On a synced connection, a frame that arrives without a capture time, or with one that is not positive, is played or shown as before and kept out of the lag measurements (a bad one is logged); the stream statistics count a timed message at its size on the wire |
| `0010` | tests | Registers the new `tests/tools/av_sync_audit.ts` in Selkies' unit tier |
| `0011` | web client | The deadband drops to 10 ms. The controller's readings varied by about 3 ms either way between readings in the release tests, while the picture's presentation moved by one display refresh (16.7 ms at 60 Hz) and stayed there, which a 20 ms deadband never followed |
| `0012` | web client | `createPictureHold` (`lib/picture-hold.ts`): holds encoded video messages back, ahead of any decoder, by the hold in force when their frame's first message arrives; keeps them in arrival order; and hands each on with exactly how long it waited (from `0015`, with the hold its frame was given) |
| `0013` | web client | The controller decides one signed offset, from holding the picture back by 50 ms to holding the sound back by 150 ms, and reports which ceiling binds. The picture is held where video is first read: by the socket worker for what it sends straight to the video worker, and by the page for the rest. Each frame carries its wait (from `0015`, its given hold) to where its lag is measured, so a held picture is never counted as late. Acks are taken as a frame arrives, so the server's link measurement leaves the hold out. The hold is let go at once while no sound plays. The `av_sync` setting's help text (`docs/settings.md`) says so |
| `0014` | web client | A third stream statistic, the picture hold, while a synced sample carries it |
| `0015` | web client | The picture hold sets its timers in whole milliseconds rounded up, so none runs before its due and none is set for a remainder that HTML's nested-timer clamp stretches to 4 ms. Each frame goes on with the hold it was given, and only that comes off its lag: a late timer, its place behind a frame held longer and the refresh it caught stay in, so the skew the sync reads is the one shown. A JPEG frame acked as presented is dated less that hold |
| `0016` | web client | The controller aims at the sound 15 ms behind its picture (`SYNC_TARGET_MS`), the middle of ATSC IS-191's window, instead of level; the 10 ms deadband about it keeps the sound 5 to 25 ms late. The `av_sync` setting's help text (`docs/settings.md`) says so |

Selkies 2.3.1 uses `0x08` for lossless still updates and `0x09` for pieces of a large video frame.
The `_avsync,2` request opts into the `0x0a` wrapper. A page with the older client can still receive
ordinary media because its `_avsync,1` request leaves wrapping off. Frames without a capture time
also travel unwrapped.

On a slow connection the server trims redundant audio blocks for each socket before adding the
timestamp. It can split a timestamped video frame into pieces and send audio between them. Both
browser readers reassemble the frame before reading its timestamp. The client counts all pieces
and their headers for the server's acknowledgments, and keeps the sync delay separate from the
extra audio it buffers while the connection is slow.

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
3. Check new WebSocket opcodes and capability requests against the timestamp wrapper. Keep still
   updates, video fragments and interleaved audio distinct in the server and client tests.
4. Open a pull request. The A/V sync gate shows whether playback still keeps time with the cursor.
