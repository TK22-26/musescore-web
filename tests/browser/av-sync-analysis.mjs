// Analysis for av-sync.mjs: how far the sound a page plays is from the moment
// the page shows the playback cursor reaching the note, bar by bar.
//
// Input is what av-sync-hooks.mjs recorded (window.__av), all on the page's
// clock. The fixture has one note per bar on the downbeat and one bar per
// system, at exactly one bar per second:
//   - audio: bar k's note leaves the page for the output device at
//     a + b * frame / sampleRate - outputLatency, where a and b map the audio
//     context's clock to the page's (getOutputTimestamp, least squares). That
//     mapping is to when the device plays a frame: Chrome adds the device's
//     delay, which it reports as outputLatency (audio_destination.cc). The
//     device is the listener's own, as is the screen, whose delay
//     expectedDisplayTime leaves out too; in CI it is a stand-in, whose 32 ms
//     belong to no listener. Chrome reports outputLatency to 1 ms only to a
//     page that may use the microphone, and to 8 ms otherwise, so the run
//     records that permission (microphonePermission);
//   - video: bar k (k >= 2) is first seen in the first presented frame whose
//     cursor is on a new system, at that frame's expectedDisplayTime. The
//     cursor reaches a new system when it moves back to the left: within a
//     bar it only moves right, and how much of it shows varies, since staff
//     lines and notes cut through it. A bar is measured only when the frame
//     presented just before that one was analysed too and showed the cursor
//     on the old system. When the page missed the presentation of frames in
//     between (a gap in presentedFrames, as a busy main thread causes), the
//     bar is still measured when every frame decoded in between was analysed
//     and showed the cursor on the old system, since the unobserved frames
//     are among those. A bar whose change falls next to a frame the analyser
//     dropped is left out, and at least minValidBars must remain.
// delta[k] = audio[k] - video[k]: positive means the sound comes late.
//
// Every precondition is a problem when it fails: the analysis never passes on
// partial data.

// The limits are those of broadcast standards for sound and picture:
//   - ATSC IS-191: sound never more than 15 ms ahead of the picture, nor more
//     than 45 ms behind it. The middle 80 % of bars (p10 to p90) must be within
//     this: single bars vary by a video frame or two (17 ms at 60 fps) as the
//     cursor is captured, encoded and presented. It must hold throughout the
//     run, not on average: each third of the measured bars, in order, is judged
//     on its own, so an offset that leaves the window towards the end fails;
//   - ITU-R BT.1359: viewers detect sound 45 ms ahead or 125 ms behind. No bar
//     may be beyond that.
// How far the offset changes over the run is reported (drift, the fitted
// change from the first measured bar to the last) but not judged: the page's
// lip sync changes it on purpose. The sync lets the offset rest anywhere in
// its deadband (10 ms either way of its aim, 15 ms late) and moves it in a
// step when it follows the picture: 10 to 30 s into playback, Chrome's
// expected display time steps down by a refresh, and the sync then trades its
// delay on the sound for a hold on the picture. A line fitted through such a
// step reads it as drift. In the 8 CI recordings since the sync aims 15 ms
// late, the fitted change over the run was -15.3 to -0.9 ms, while over each
// stretch of 28 bars or more in which the sync held still it was -5.4 to 6.1
// ms. An offset that creeps out of the window fails in the third where it
// leaves it.
export const GATE = Object.freeze({
  barMs: 1000,
  windowMinMs: -15, // ATSC IS-191 (positive: sound late)
  windowMaxMs: 45,
  detectableMinMs: -45, // ITU-R BT.1359
  detectableMaxMs: 125,
  parts: 3, // the IS-191 window is judged in each third of the measured bars
  minValidBars: 50,
  minJoinRate: 0.9, // presented frames whose mediaTime is a decoded frame's timestamp
  skipBars: 3, // start-up transient
  maxClockErrorMsPerS: 1,
  // A misread note or system change puts a bar's sound and cursor a bar apart, or about half
  // of one: every bar must pair within this. The counts must match too.
  pairingLimitMs: 400,
  eventHoldoffMs: 200, // a second move left this soon after a system change is part of it
});

const STATIC_MARGIN = 4;

export function percentile(sorted, p) {
  if (sorted.length === 0) return NaN;
  const position = (sorted.length - 1) * p;
  const low = Math.floor(position);
  const high = Math.ceil(position);
  return sorted[low] + (sorted[high] - sorted[low]) * (position - low);
}

export function linearFit(xs, ys) {
  const n = xs.length;
  const mx = xs.reduce((s, x) => s + x, 0) / n;
  const my = ys.reduce((s, y) => s + y, 0) / n;
  let sxx = 0;
  let sxy = 0;
  for (let i = 0; i < n; i++) {
    sxx += (xs[i] - mx) ** 2;
    sxy += (xs[i] - mx) * (ys[i] - my);
  }
  const slope = sxy / sxx;
  return { slope, intercept: my - slope * mx };
}

const overlaps = (a, b) => a.x0 <= b.x1 + STATIC_MARGIN && a.x1 >= b.x0 - STATIC_MARGIN
  && a.top <= b.bottom + STATIC_MARGIN && a.bottom >= b.top - STATIC_MARGIN;

// The cursor in one analysed frame: the cluster with the longest vertical run
// that was not already on screen before playback. null when there is none or
// when two candidates are too alike to tell apart.
export function cursorOf(record, baseline) {
  if (!record || !record.clusters || record.more) return null;
  const candidates = record.clusters
    .filter((c) => !baseline.some((b) => overlaps(b, c)))
    .sort((p, q) => q.run - p.run);
  if (candidates.length === 0) return null;
  if (candidates.length > 1 && candidates[1].run >= 0.8 * candidates[0].run) return null;
  const c = candidates[0];
  return { x: (c.x0 + c.x1) / 2 };
}

const isSystemChange = (previous, current, width) => current.x < previous.x - 0.3 * width;

// The output latency the context reported last at or before page time t.
function outputLatencyAt(latency, t) {
  let found = latency[0];
  for (const record of latency) {
    if (record[0] > t) break;
    found = record;
  }
  return found[2] * 1000;
}

const round = (value, digits = 1) => Number(value.toFixed(digits));

// raw: window.__av; bars: bars in the fixture; baselineEnd: page time before
// playback started (clusters seen until then are not the cursor).
export function analyse(raw, { bars, baselineEnd }) {
  const problems = [];
  const metrics = { bars };
  const fail = (text) => { problems.push(text); };
  const done = () => ({ passed: problems.length === 0, problems, metrics });

  if (raw.errors && raw.errors.length) {
    metrics.hookErrors = raw.errors.slice(0, 20);
  }

  // ---- audio ----------------------------------------------------------------
  const playing = raw.contexts.filter((c) => c.onsets.length > 0);
  if (playing.length !== 1) {
    fail(`expected one audio context with note onsets, found ${playing.length} (of ${raw.contexts.length})`);
    return done();
  }
  const ctx = playing[0];
  const lastLatency = ctx.latency[ctx.latency.length - 1];
  metrics.audio = {
    sampleRate: ctx.sampleRate,
    state: lastLatency ? lastLatency[3] : null,
    baseLatencyMs: lastLatency ? round(lastLatency[1] * 1000) : null,
    outputLatencyMs: lastLatency ? round(lastLatency[2] * 1000) : null,
    stamps: ctx.stamps.length,
    onsets: ctx.onsets.length,
  };
  if (metrics.audio.state !== 'running') fail(`the audio context is ${metrics.audio.state}, not running`);
  if (ctx.stamps.length < 200) {
    fail(`only ${ctx.stamps.length} output timestamps; cannot map audio time to page time`);
    return done();
  }
  if (raw.microphonePermission !== 'granted') {
    fail(`the page may not use the microphone (${raw.microphonePermission}), so Chrome reports the output latency only to 8 ms`);
    return done();
  }
  const clock = linearFit(ctx.stamps.map((s) => s[0]), ctx.stamps.map((s) => s[1]));
  metrics.audio.clockMsPerS = round(clock.slope, 3);
  if (Math.abs(clock.slope - 1000) >= GATE.maxClockErrorMsPerS) {
    fail(`the audio context clock runs at ${clock.slope.toFixed(3)} ms per second, not in real time`);
  }
  const audio = ctx.onsets
    .map((o) => {
      const played = clock.intercept + clock.slope * (o.frame / ctx.sampleRate);
      return played - outputLatencyAt(ctx.latency, played);
    })
    .sort((p, q) => p - q);
  if (audio.length !== bars) {
    fail(`heard ${audio.length} note onsets, the fixture has ${bars}`);
    return done();
  }
  // Bars are not exactly 1000 ms apart in what the page plays: the client reclaims standing
  // latency a packet (5 to 10 ms) at a time and fills an underrun with silence.
  const audioIntervals = audio.slice(1).map((t, i) => t - audio[i]);
  metrics.audio.intervalMs = { min: round(Math.min(...audioIntervals)), max: round(Math.max(...audioIntervals)) };

  // ---- video ----------------------------------------------------------------
  const analysed = raw.decoded.filter((d) => d.clusters);
  const skipped = raw.decoded.filter((d) => d.skipped).length;
  metrics.video = {
    decoded: raw.decoded.length,
    analysed: analysed.length,
    // dropped frames cost only the bars they border, which minValidBars bounds
    skippedRate: raw.decoded.length ? round(skipped / raw.decoded.length, 3) : null,
    maxQueued: analysed.reduce((m, d) => Math.max(m, d.queued ?? 0), 0),
    // every format the decoder gave, with its frame count: the stream's size, and any other
    formats: (raw.analyser?.formats ?? []).map(({ key, ...format }) => format),
  };
  if (analysed.length === 0) {
    fail('no decoded video frame reached the analyser: the page does not decode through VideoDecoder');
    return done();
  }
  metrics.video.size = `${analysed[analysed.length - 1].w}x${analysed[analysed.length - 1].h}`;
  const width = analysed[analysed.length - 1].w;
  const baseline = analysed.filter((d) => d.decodedAt < baselineEnd).flatMap((d) => d.clusters);
  metrics.video.staticClusters = baseline.length;
  const byTs = new Map(analysed.map((d) => [d.ts, d]));

  const windowStart = audio[0] - 500;
  const windowEnd = audio[audio.length - 1] + 500;
  const shown = raw.shown
    .filter((s) => s.expected >= windowStart && s.expected <= windowEnd)
    .sort((p, q) => p.expected - q.expected);
  if (shown.length < 2) {
    fail(`the video element presented ${shown.length} frames during playback`);
    return done();
  }
  // every decoded frame counts, analysed or not: this checks that mediaTime names the frame
  const decodedTs = new Set(raw.decoded.map((d) => d.ts));
  const joined = shown.filter((s) => decodedTs.has(s.ts)).length;
  metrics.video.presented = shown.length;
  metrics.video.frameRate = round(shown.length / ((shown[shown.length - 1].expected - shown[0].expected) / 1000));
  metrics.video.joinRate = round(joined / shown.length, 3);
  metrics.video.droppedDuringPlayback = shown[shown.length - 1].dropped - shown[0].dropped;
  if (joined / shown.length < GATE.minJoinRate) {
    fail(`only ${joined} of ${shown.length} presented frames match a decoded frame (mediaTime is not the frame timestamp)`);
    return done();
  }

  // every decoded frame's timestamp, in order: the frames presented unobserved between two
  // presented ones are among those decoded between them
  const decodedOrder = raw.decoded.map((d) => d.ts).sort((p, q) => p - q);
  const decodedBetween = (from, to) => decodedOrder.filter((ts) => ts > from && ts < to);
  // the frames presented unobserved just before shown[i], which was seen with the cursor on a new
  // system, all showed it on the old one (at `previous`): shown[i] is then the first presented
  // frame with the cursor on the new system
  const unobservedOnOldSystem = (i, previous) => {
    const unobserved = shown[i].n - shown[i - 1].n - 1;
    if (unobserved === 0) return true;
    const candidates = decodedBetween(shown[i - 1].ts, shown[i].ts);
    if (candidates.length < unobserved) return false;
    return candidates.every((ts) => {
      const cursor = cursorOf(byTs.get(ts), baseline);
      return cursor !== null && !isSystemChange(previous, cursor, width);
    });
  };

  const events = [];
  let last = null;
  let withCursor = 0;
  for (let i = 0; i < shown.length; i++) {
    const cursor = cursorOf(byTs.get(shown[i].ts), baseline);
    if (!cursor) continue;
    withCursor += 1;
    if (last && isSystemChange(last.cursor, cursor, width)) {
      const t = shown[i].expected;
      if (events.length === 0 || t - events[events.length - 1].t >= GATE.eventHoldoffMs) {
        // exact only when the frame presented before was seen with the cursor on the old
        // system, and any frame presented unobserved in between showed it there too
        const valid = last.index === i - 1 && unobservedOnOldSystem(i, last.cursor);
        events.push({ t, valid });
      }
    }
    last = { index: i, cursor };
  }
  metrics.video.framesWithCursor = withCursor;
  metrics.video.events = events.length;
  if (withCursor === 0) {
    fail('no presented frame showed the playback cursor (check the colour thresholds against browser-avsync-playing.png)');
    return done();
  }
  if (events.length !== bars - 1) {
    fail(`saw the cursor reach a new system ${events.length} times, the fixture has ${bars - 1} system changes`);
    return done();
  }
  // nor in what it shows: a system change is seen a frame or two (17 ms at 60 fps) earlier or
  // later as the cursor is captured, encoded and presented
  const videoIntervals = events.slice(1).map((e, j) => e.t - events[j].t);
  metrics.video.intervalMs = { min: round(Math.min(...videoIntervals)), max: round(Math.max(...videoIntervals)) };

  // ---- offsets ------------------------------------------------------------
  // event j is bar j + 2, whose note is onset j + 1
  const deltas = [];
  for (let j = 0; j < events.length; j++) {
    const bar = j + 2;
    const delta = audio[j + 1] - events[j].t;
    if (Math.abs(delta) > GATE.pairingLimitMs) {
      fail(`bar ${bar}: sound and cursor are ${round(delta)} ms apart, beyond pairing by bar`);
      return done();
    }
    if (bar > GATE.skipBars && events[j].valid) deltas.push({ bar, deltaMs: delta });
  }
  metrics.deltas = deltas.map((d) => ({ bar: d.bar, deltaMs: round(d.deltaMs) }));
  metrics.validBars = deltas.length;
  if (deltas.length < GATE.minValidBars) {
    fail(`only ${deltas.length} bars were measured exactly, at least ${GATE.minValidBars} are needed`);
    return done();
  }
  const sorted = deltas.map((d) => d.deltaMs).sort((p, q) => p - q);
  const fit = linearFit(deltas.map((d) => d.bar), deltas.map((d) => d.deltaMs));
  const drift = fit.slope * (deltas[deltas.length - 1].bar - deltas[0].bar);
  metrics.deltaMs = {
    median: round(percentile(sorted, 0.5)),
    mean: round(sorted.reduce((s, d) => s + d, 0) / sorted.length),
    p10: round(percentile(sorted, 0.1)),
    p90: round(percentile(sorted, 0.9)),
    spread: round(percentile(sorted, 0.9) - percentile(sorted, 0.1)),
    drift: round(drift),
  };
  const m = metrics.deltaMs;
  m.min = round(sorted[0]);
  m.max = round(sorted[sorted.length - 1]);
  metrics.parts = [];
  for (let p = 0; p < GATE.parts; p++) {
    const part = deltas.slice(Math.round((p * deltas.length) / GATE.parts),
      Math.round(((p + 1) * deltas.length) / GATE.parts));
    const values = part.map((d) => d.deltaMs).sort((a, b) => a - b);
    metrics.parts.push({
      bars: `${part[0].bar}-${part[part.length - 1].bar}`,
      median: round(percentile(values, 0.5)),
      p10: round(percentile(values, 0.1)),
      p90: round(percentile(values, 0.9)),
    });
  }
  const outside = metrics.parts.filter((q) => q.p10 < GATE.windowMinMs || q.p90 > GATE.windowMaxMs);
  if (outside.length > 0) {
    fail(`the middle 80 % of the bars is outside ${GATE.windowMinMs} to ${GATE.windowMaxMs} ms (ATSC IS-191; positive: sound late) in ${outside.length} of the run's ${GATE.parts} thirds: ${outside.map((q) => `bars ${q.bars} are ${q.p10} to ${q.p90} ms`).join(', ')}`);
  }
  if (m.min < GATE.detectableMinMs || m.max > GATE.detectableMaxMs) {
    fail(`bars range from ${m.min} to ${m.max} ms, beyond the detectable ${GATE.detectableMinMs} to ${GATE.detectableMaxMs} ms (ITU-R BT.1359)`);
  }
  return done();
}
