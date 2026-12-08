// Unit tests for the A/V sync analysis, on synthetic recordings: node --test tests/browser
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { analyse, cursorOf, GATE } from './av-sync-analysis.mjs';

const BARS = 24;
const RATE = 48_000;
const FRAME_MS = 1000 / 60;
const WIDTH = 1600;
// a blue toolbar button, on screen before and during playback
const BUTTON = { x0: 40, x1: 64, top: 8, bottom: 32, run: 24 };

// A recording of the fixture played with the sound `deltaMs` after the
// cursor, with the given changes.
function recording({ deltaMs = 10, missingOnset = null, cursor = true, skipEvery = 0 } = {}) {
  const contextStart = 2; // s of context time at the first onset
  const pageAt = (contextTime) => 5000 + 1000 * contextTime;
  const audio = Array.from({ length: BARS }, (_, k) => pageAt(contextStart + k));
  const stamps = [];
  for (let t = 0; t < contextStart + BARS + 1; t += 0.01) stamps.push([t, pageAt(t)]);
  const onsets = audio
    .map((_, k) => ({ frame: Math.round((contextStart + k) * RATE), peak: 0.5 }))
    .filter((_, k) => k !== missingOnset);

  // the cursor reaches bar k's system deltaMs before bar k's sound
  const systemAt = audio.map((t) => t - deltaMs);
  const decoded = [];
  const shown = [];
  let n = 0;
  for (let t = 4000; t < audio[BARS - 1] + 1500; t += FRAME_MS) {
    const ts = Math.round(t * 1000);
    const bar = systemAt.filter((s) => s <= t).length; // 0 before playback
    const clusters = [BUTTON];
    if (cursor && bar >= 1 && t < audio[BARS - 1] + 1000) {
      const progress = (t - systemAt[bar - 1]) / 1000;
      const top = 200 + 120 * ((bar - 1) % 6);
      const x = 100 + Math.min(progress, 1) * 1400;
      clusters.push({ x0: x - 2, x1: x + 2, top, bottom: top + 80, run: 80 });
    }
    n += 1;
    if (skipEvery && n % skipEvery === 0) {
      decoded.push({ ts, skipped: true });
    } else {
      decoded.push({ ts, decodedAt: t - 8, w: WIDTH, h: 1000, clusters, more: false });
    }
    shown.push({ ts, expected: t, n, dropped: 0 });
  }
  return {
    raw: {
      decoded,
      shown,
      errors: [],
      contexts: [{ sampleRate: RATE, onsets, stamps, latency: [[0, 0.005, 0.02, 'running']], createdAt: 0 }],
    },
    baselineEnd: 4500,
  };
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
  const { raw, baselineEnd } = recording({ deltaMs: 80 });
  const result = analyse(raw, { bars: BARS, baselineEnd });
  assert.equal(result.passed, false);
  assert.match(result.problems.join(' '), /median offset/);
});

test('fails when the sound is too early', () => {
  const { raw, baselineEnd } = recording({ deltaMs: -60 });
  const result = analyse(raw, { bars: BARS, baselineEnd });
  assert.equal(result.passed, false);
  assert.match(result.problems.join(' '), /median offset/);
});

test('fails on a missing note onset instead of mispairing bars', () => {
  const { raw, baselineEnd } = recording({ missingOnset: 7 });
  const result = analyse(raw, { bars: BARS, baselineEnd });
  assert.equal(result.passed, false);
  assert.match(result.problems.join(' '), /heard 23 note onsets/);
});

test('fails when no frame shows the cursor', () => {
  const { raw, baselineEnd } = recording({ cursor: false });
  const result = analyse(raw, { bars: BARS, baselineEnd });
  assert.equal(result.passed, false);
  assert.match(result.problems.join(' '), /no presented frame showed the playback cursor/);
});

test('fails when the analyser skipped too many frames', () => {
  const { raw, baselineEnd } = recording({ skipEvery: 5 });
  const result = analyse(raw, { bars: BARS, baselineEnd });
  assert.equal(result.passed, false);
  assert.match(result.problems.join(' '), /skipped/);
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
  assert.deepEqual(cursorOf({ clusters: [BUTTON, cursor] }, [BUTTON]), { x: 502, top: 200, bottom: 280, height: 80 });
  assert.equal(cursorOf({ clusters: [BUTTON] }, [BUTTON]), null);
  const twin = { x0: 900, x1: 904, top: 400, bottom: 476, run: 76 };
  assert.equal(cursorOf({ clusters: [cursor, twin] }, []), null);
});
