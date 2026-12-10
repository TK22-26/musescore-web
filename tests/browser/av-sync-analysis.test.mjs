// Unit tests for the A/V sync analysis, on synthetic recordings: node --test tests/browser
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { analyse, cursorOf, GATE } from './av-sync-analysis.mjs';

const BARS = 64;
const RATE = 48_000;
const FRAME_MS = 1000 / 60;
const WIDTH = 1600;
// a blue toolbar button, on screen before and during playback
const BUTTON = { x0: 40, x1: 64, top: 8, bottom: 32, run: 24 };

// A recording of the fixture played with the sound leaving the page `deltaMs`
// after the cursor, through an output device with `outputLatencyMs` of delay,
// with the given changes. With `reclaim`, the audio queued in the client
// grows by 1.25 ms a bar and the client drops a 5 ms packet every fourth bar
// to take it back, as the Selkies client does with standing latency; the
// cursor keeps time. `split` draws the cursor cut in two by a staff line, its
// longest part alternating. `extraMs(k)` adds to bar k's offset.
// `missedCallback({bar, firstOfSystem, lastBeforeSystem})` makes the page miss
// the presentation callback of a frame: it is presented, but not in `shown`.
function recording({
  deltaMs = 10, outputLatencyMs = 32, missingOnset = null, cursor = true, skipEvery = 0, reclaim = false,
  split = false, microphonePermission = 'granted', extraMs = () => 0, missedCallback = () => false,
} = {}) {
  const contextStart = 2; // s of context time at the first onset
  // the context's clock maps to when the device plays a frame (getOutputTimestamp)
  const playedAt = (contextTime) => 5000 + 1000 * contextTime;
  const queuedMs = (k) => (reclaim ? 1.25 * (k % 4) : 0);
  const noteFrame = (k) => Math.round((contextStart + k + queuedMs(k) / 1000) * RATE);
  const stamps = [];
  for (let t = 0; t < contextStart + BARS + 1; t += 0.01) stamps.push([t, playedAt(t)]);
  const onsets = Array.from({ length: BARS }, (_, k) => ({ frame: noteFrame(k), peak: 0.5 }))
    .filter((_, k) => k !== missingOnset);
  const audio = Array.from({ length: BARS }, (_, k) => playedAt(noteFrame(k) / RATE) - outputLatencyMs);

  // the cursor reaches bar k's system deltaMs before bar k's sound would leave the page with
  // nothing queued
  const systemAt = audio.map((t, k) => t - queuedMs(k) - deltaMs - extraMs(k));
  const decoded = [];
  const shown = [];
  let n = 0;
  let previousBar = 0;
  for (let t = 4000; t < audio[BARS - 1] + 1500; t += FRAME_MS) {
    const ts = Math.round(t * 1000);
    const bar = systemAt.filter((s) => s <= t).length; // 0 before playback
    const firstOfSystem = bar >= 2 && bar > previousBar;
    const lastBeforeSystem = bar >= 1 && systemAt.filter((s) => s <= t + FRAME_MS).length > bar;
    previousBar = bar;
    const clusters = [BUTTON];
    if (cursor && bar >= 1 && t < audio[BARS - 1] + 1000) {
      const progress = (t - systemAt[bar - 1]) / 1000;
      const top = 200 + 120 * ((bar - 1) % 6);
      const x = 100 + Math.min(progress, 1) * 1400;
      if (split) {
        const upper = n % 2 === 0;
        clusters.push({ x0: x - 2, x1: x + 2, top: upper ? top : top + 44, bottom: upper ? top + 40 : top + 80, run: upper ? 40 : 36 });
      } else {
        clusters.push({ x0: x - 2, x1: x + 2, top, bottom: top + 80, run: 80 });
      }
    }
    n += 1;
    if (skipEvery && n % skipEvery === 0) {
      decoded.push({ ts, skipped: true });
    } else {
      decoded.push({ ts, decodedAt: t - 8, w: WIDTH, h: 1000, clusters, more: false });
    }
    if (!missedCallback({ bar, firstOfSystem, lastBeforeSystem })) shown.push({ ts, expected: t, n, dropped: 0 });
  }
  return {
    raw: {
      decoded,
      shown,
      errors: [],
      microphonePermission,
      contexts: [{ sampleRate: RATE, onsets, stamps, latency: [[0, 0.005, outputLatencyMs / 1000, 'running']], createdAt: 0 }],
    },
    baselineEnd: 4500,
  };
}

// the analysis of a recording with the given changes
function analysed(options) {
  const { raw, baselineEnd } = recording(options);
  return analyse(raw, { bars: BARS, baselineEnd });
}

test('measures the offset of sound after the cursor', () => {
  const { raw, baselineEnd } = recording({ deltaMs: 10 });
  const result = analyse(raw, { bars: BARS, baselineEnd });
  assert.deepEqual(result.problems, []);
  assert.equal(result.passed, true);
  // a system change is seen at the next presented frame: up to one frame later
  assert.ok(result.metrics.deltaMs.median <= 10 && result.metrics.deltaMs.median > 10 - FRAME_MS,
    JSON.stringify(result.metrics.deltaMs));
  assert.equal(result.metrics.validBars, BARS - 1 - (GATE.skipBars - 1));
  assert.ok(Math.abs(result.metrics.deltaMs.drift) < 1);
});

test('fails when the sound is too late', () => {
  const { raw, baselineEnd } = recording({ deltaMs: 60 });
  const result = analyse(raw, { bars: BARS, baselineEnd });
  assert.equal(result.passed, false);
  assert.deepEqual(result.problems.length, 1, result.problems.join('; '));
  assert.match(result.problems[0], /outside -15 to 45 ms \(ATSC IS-191/);
});

test('fails when the sound is too early', () => {
  const { raw, baselineEnd } = recording({ deltaMs: -30 });
  const result = analyse(raw, { bars: BARS, baselineEnd });
  assert.equal(result.passed, false);
  assert.match(result.problems.join(' '), /outside -15 to 45 ms/);
});

test('passes the jitter of a video frame either way', () => {
  // seen up to a frame after it is presented, too: 20 ms comes out as 3 to 37 ms
  const { raw, baselineEnd } = recording({ deltaMs: 20, extraMs: (k) => [0, FRAME_MS, -FRAME_MS][k % 3] });
  const result = analyse(raw, { bars: BARS, baselineEnd });
  assert.deepEqual(result.problems, []);
});

test('fails on a single bar out of sync enough to notice', () => {
  const { raw, baselineEnd } = recording({ deltaMs: 10, extraMs: (k) => (k === 30 ? 130 : 0) });
  const result = analyse(raw, { bars: BARS, baselineEnd });
  assert.equal(result.passed, false);
  assert.match(result.problems.join(' '), /beyond the detectable -45 to 125 ms \(ITU-R BT.1359\)/);
});

test('fails when the offset leaves the window partway through the run and stays out', () => {
  // 10 ms, then 55 ms from bar 48: a sixth of the measured bars
  const { raw, baselineEnd } = recording({ deltaMs: 10, extraMs: (k) => (k >= 48 ? 45 : 0) });
  const result = analyse(raw, { bars: BARS, baselineEnd });
  assert.equal(result.passed, false);
  assert.deepEqual(result.problems.length, 1, result.problems.join('; '));
  assert.match(result.problems[0], /outside -15 to 45 ms \(ATSC IS-191/);
});

test('passes four bars of sound beyond the window after a stall, until the lip sync follows it', () => {
  // 10 ms, and 55 ms for bars 36 to 39: measured up to 51 ms, as in the release run it is taken from
  const { raw, baselineEnd } = recording({ deltaMs: 10, extraMs: (k) => (k >= 36 && k < 40 ? 45 : 0) });
  const result = analyse(raw, { bars: BARS, baselineEnd });
  assert.deepEqual(result.problems, []);
  assert.ok(result.metrics.deltaMs.max > GATE.windowMaxMs, JSON.stringify(result.metrics.deltaMs));
});

test('passes a step the lip sync makes within the window, which a fitted line reads as drift', () => {
  // the sync shedding a delay on the sound for a hold on the picture: 25 ms late, then 10
  const { raw, baselineEnd } = recording({ deltaMs: 10, extraMs: (k) => (k < 15 ? 15 : 0) });
  const result = analyse(raw, { bars: BARS, baselineEnd });
  assert.deepEqual(result.problems, []);
  assert.ok(result.metrics.deltaMs.drift < -15, JSON.stringify(result.metrics.deltaMs));
});

test('fails on a missing note onset instead of mispairing bars', () => {
  const { raw, baselineEnd } = recording({ missingOnset: 7 });
  const result = analyse(raw, { bars: BARS, baselineEnd });
  assert.equal(result.passed, false);
  assert.match(result.problems.join(' '), /heard 63 note onsets, the fixture has 64/);
});

test('fails when no frame shows the cursor', () => {
  const { raw, baselineEnd } = recording({ cursor: false });
  const result = analyse(raw, { bars: BARS, baselineEnd });
  assert.equal(result.passed, false);
  assert.match(result.problems.join(' '), /no presented frame showed the playback cursor/);
});

test('leaves out only the bars next to a dropped frame', () => {
  const { raw, baselineEnd } = recording({ deltaMs: 10, skipEvery: 37 });
  const result = analyse(raw, { bars: BARS, baselineEnd });
  assert.equal(result.passed, true, result.problems.join('; '));
  assert.ok(result.metrics.validBars < BARS - GATE.skipBars, `${result.metrics.validBars} bars measured`);
  assert.ok(result.metrics.validBars >= GATE.minValidBars);
  assert.ok(Math.abs(result.metrics.deltaMs.median - 10) <= FRAME_MS, `median ${result.metrics.deltaMs.median}`);
  assert.equal(result.metrics.video.joinRate, 1);
});

test('measures a bar whose callback the page missed just before the system change', () => {
  // the unobserved frame was decoded and analysed with the cursor on the old system, so the next
  // one seen is the first to show the new system: every bar is measured, as without the misses
  const every = analysed({ deltaMs: 10 });
  const { raw, baselineEnd } = recording({ deltaMs: 10, missedCallback: ({ lastBeforeSystem }) => lastBeforeSystem });
  const result = analyse(raw, { bars: BARS, baselineEnd });
  assert.equal(result.passed, true, result.problems.join('; '));
  assert.deepEqual(result.metrics.deltas, every.metrics.deltas);
});

test('leaves out a bar whose first frame on the new system was presented unobserved', () => {
  // when that frame was on screen is not known: in every eighth bar
  const every = analysed({ deltaMs: 10 });
  const missed = ({ bar, firstOfSystem }) => firstOfSystem && bar % 8 === 0;
  const { raw, baselineEnd } = recording({ deltaMs: 10, missedCallback: missed });
  const result = analyse(raw, { bars: BARS, baselineEnd });
  assert.equal(result.passed, true, result.problems.join('; '));
  assert.deepEqual(result.metrics.deltas, every.metrics.deltas.filter((d) => d.bar % 8 !== 0));
});

test('fails when dropped frames leave too few bars measured exactly', () => {
  // every 7th frame: a bar is 60 frames, so the drops fall at every phase of a system change and
  // take out the frame before it or the change itself in 2 bars of 7
  const { raw, baselineEnd } = recording({ skipEvery: 7 });
  const result = analyse(raw, { bars: BARS, baselineEnd });
  assert.equal(result.passed, false);
  assert.match(result.problems.join(' '), /bars were measured exactly/);
});

test('fails when the presented frames are not the decoded ones', () => {
  const { raw, baselineEnd } = recording();
  raw.shown = raw.shown.map((s) => ({ ...s, ts: s.ts + 1 }));
  const result = analyse(raw, { bars: BARS, baselineEnd });
  assert.equal(result.passed, false);
  assert.match(result.problems.join(' '), /mediaTime is not the frame timestamp/);
});

test('fails when the audio clock does not run in real time', () => {
  const { raw, baselineEnd } = recording();
  raw.contexts[0].stamps = raw.contexts[0].stamps.map(([c, p]) => [c, p * 1.01]);
  const result = analyse(raw, { bars: BARS, baselineEnd });
  assert.equal(result.passed, false);
  assert.match(result.problems.join(' '), /not in real time/);
});

test('ignores what was on screen before playback, and refuses ambiguous frames', () => {
  const cursor = { x0: 500, x1: 504, top: 200, bottom: 280, run: 80 };
  assert.deepEqual(cursorOf({ clusters: [BUTTON, cursor] }, [BUTTON]), { x: 502 });
  assert.equal(cursorOf({ clusters: [BUTTON] }, [BUTTON]), null);
  const twin = { x0: 900, x1: 904, top: 400, bottom: 476, run: 76 };
  assert.equal(cursorOf({ clusters: [cursor, twin] }, []), null);
});

test('measures where the sound leaves the page, not where the output device plays it', () => {
  for (const outputLatencyMs of [0, 32, 150]) {
    const { raw, baselineEnd } = recording({ deltaMs: 10, outputLatencyMs });
    const result = analyse(raw, { bars: BARS, baselineEnd });
    assert.deepEqual(result.problems, [], `output latency ${outputLatencyMs} ms`);
    assert.ok(result.metrics.deltaMs.median <= 10 && result.metrics.deltaMs.median > 10 - FRAME_MS,
      `output latency ${outputLatencyMs} ms: ${JSON.stringify(result.metrics.deltaMs)}`);
  }
});

test('fails when the output latency is only known to 8 ms', () => {
  const { raw, baselineEnd } = recording({ microphonePermission: 'prompt' });
  const result = analyse(raw, { bars: BARS, baselineEnd });
  assert.equal(result.passed, false);
  assert.match(result.problems.join(' '), /only to 8 ms/);
});

test('a packet the client drops to reclaim latency is part of the measurement, not a misread note', () => {
  const { raw, baselineEnd } = recording({ deltaMs: 10, reclaim: true });
  const result = analyse(raw, { bars: BARS, baselineEnd });
  assert.deepEqual(result.problems, []);
  assert.equal(result.metrics.audio.intervalMs.min, 996.3);
  assert.ok(Math.abs(result.metrics.deltaMs.drift) < 1, JSON.stringify(result.metrics.deltaMs));
});

test('a cursor cut in two by a staff line is one system change per bar', () => {
  const { raw, baselineEnd } = recording({ deltaMs: 10, split: true });
  const result = analyse(raw, { bars: BARS, baselineEnd });
  assert.deepEqual(result.problems, []);
  assert.equal(result.metrics.video.events, BARS - 1);
});
