// Analysis for av-sync.mjs: how far the sound a page plays is from the moment
// the page shows the playback cursor reaching the note, bar by bar.
//
// Input is what av-sync-hooks.js recorded (window.__av), all on the page's
// clock. The fixture has one note per bar on the downbeat and one bar per
// system, at exactly one bar per second:
//   - audio: bar k's note leaves the page for the output device at
//     a + b * frame / sampleRate, where a and b map the audio context's clock
//     to the page's (getOutputTimestamp, least squares);
//   - video: bar k (k >= 2) is first seen in the first presented frame whose
//     cursor is on a new system, at that frame's expectedDisplayTime.
// delta[k] = audio[k] - video[k]: positive means the sound comes late.
//
// Every precondition is a problem when it fails: the analysis never passes on
// partial data.

export const GATE = Object.freeze({
  barMs: 1000,
  medianMinMs: -30,
  medianMaxMs: 20,
  maxSpreadMs: 25, // p90 - p10
  maxDriftMs: 5, // fitted change of delta over the measured bars
  minValidBars: 15,
  minJoinRate: 0.9, // presented frames matched to an analysed decoded frame
  maxSkippedRate: 0.1, // decoded frames the analyser dropped unanalysed
  skipBars: 3, // start-up transient
  audioIntervalToleranceMs: 3,
  videoIntervalToleranceMs: 25,
  maxClockErrorMsPerS: 1,
  pairingLimitMs: 400,
  eventHoldoffMs: 200, // a second jump this soon after an event (an auto-pan) is the same event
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
  return { x: (c.x0 + c.x1) / 2, top: c.top, bottom: c.bottom, height: c.bottom - c.top };
}

function isJump(previous, current, width) {
  const pitch = Math.max(8, 0.5 * Math.max(previous.height, current.height));
  return Math.abs(current.top - previous.top) > pitch || current.x < previous.x - 0.3 * width;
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
  const clock = linearFit(ctx.stamps.map((s) => s[0]), ctx.stamps.map((s) => s[1]));
  metrics.audio.clockMsPerS = round(clock.slope, 3);
  if (Math.abs(clock.slope - 1000) >= GATE.maxClockErrorMsPerS) {
    fail(`the audio context clock runs at ${clock.slope.toFixed(3)} ms per second, not in real time`);
  }
  const audio = ctx.onsets
    .map((o) => clock.intercept + clock.slope * (o.frame / ctx.sampleRate))
    .sort((p, q) => p - q);
  if (audio.length !== bars) {
    fail(`heard ${audio.length} note onsets, the fixture has ${bars}`);
    return done();
  }
  const audioIntervals = audio.slice(1).map((t, i) => t - audio[i]);
  const badAudio = audioIntervals.filter((d) => Math.abs(d - GATE.barMs) > GATE.audioIntervalToleranceMs);
  metrics.audio.intervalMs = { min: round(Math.min(...audioIntervals)), max: round(Math.max(...audioIntervals)) };
  if (badAudio.length) {
    fail(`note onsets are not ${GATE.barMs} ± ${GATE.audioIntervalToleranceMs} ms apart: ${badAudio.map((d) => round(d)).join(', ')}`);
    return done();
  }

  // ---- video ----------------------------------------------------------------
  const analysed = raw.decoded.filter((d) => d.clusters);
  const skipped = raw.decoded.filter((d) => d.skipped).length;
  metrics.video = {
    decoded: raw.decoded.length,
    analysed: analysed.length,
    skippedRate: raw.decoded.length ? round(skipped / raw.decoded.length, 3) : null,
  };
  if (analysed.length === 0) {
    fail('no decoded video frame reached the analyser: the page does not decode through VideoDecoder');
    return done();
  }
  metrics.video.size = `${analysed[analysed.length - 1].w}x${analysed[analysed.length - 1].h}`;
  if (skipped / raw.decoded.length > GATE.maxSkippedRate) {
    fail(`the analyser skipped ${skipped} of ${raw.decoded.length} decoded frames`);
  }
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
  const joined = shown.filter((s) => byTs.has(s.ts)).length;
  metrics.video.presented = shown.length;
  metrics.video.frameRate = round(shown.length / ((shown[shown.length - 1].expected - shown[0].expected) / 1000));
  metrics.video.joinRate = round(joined / shown.length, 3);
  metrics.video.droppedDuringPlayback = shown[shown.length - 1].dropped - shown[0].dropped;
  if (joined / shown.length < GATE.minJoinRate) {
    fail(`only ${joined} of ${shown.length} presented frames match a decoded frame (mediaTime is not the frame timestamp)`);
    return done();
  }

  const events = [];
  let last = null;
  let withCursor = 0;
  for (let i = 0; i < shown.length; i++) {
    const cursor = cursorOf(byTs.get(shown[i].ts), baseline);
    if (!cursor) continue;
    withCursor += 1;
    if (last && isJump(last.cursor, cursor, width)) {
      const t = shown[i].expected;
      if (events.length === 0 || t - events[events.length - 1].t >= GATE.eventHoldoffMs) {
        // exact only when the frame before was seen with the cursor on the old
        // system and no frame was presented unobserved in between
        const valid = last.index === i - 1 && shown[i].n === shown[i - 1].n + 1;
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
  const badVideo = [];
  for (let j = 1; j < events.length; j++) {
    if (events[j].valid && events[j - 1].valid) {
      const d = events[j].t - events[j - 1].t;
      if (Math.abs(d - GATE.barMs) > GATE.videoIntervalToleranceMs) badVideo.push(round(d));
    }
  }
  if (badVideo.length) {
    fail(`system changes are not ${GATE.barMs} ± ${GATE.videoIntervalToleranceMs} ms apart: ${badVideo.join(', ')}`);
    return done();
  }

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
  if (m.median < GATE.medianMinMs || m.median > GATE.medianMaxMs) {
    fail(`median offset ${m.median} ms is outside [${GATE.medianMinMs}, ${GATE.medianMaxMs}] ms (positive: sound late)`);
  }
  if (m.spread > GATE.maxSpreadMs) fail(`offsets spread ${m.spread} ms (p90 - p10), more than ${GATE.maxSpreadMs} ms`);
  if (Math.abs(m.drift) > GATE.maxDriftMs) fail(`offset drifts by ${m.drift} ms over the run, more than ${GATE.maxDriftMs} ms`);
  return done();
}
