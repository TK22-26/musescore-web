// Does the streamed sound keep time with the playback cursor?
//
// Opens one MuseScore instance in Google Chrome with av-sync-hooks.mjs
// installed, waits until the stream renders and the page's audio runs, then
// writes avsync-ready.json and waits for playback: the smoke test, which has
// opened tests/fixtures/avsync.musicxml in that instance, starts it in
// MuseScore. After the last bar it writes avsync-played.json and waits for the
// smoke test's avsync-measured.json. Then the recording is analysed
// (av-sync-analysis.mjs) and written to av-sync.json, with the raw recording in
// av-sync-raw.json, which holds what analyse() takes, so a run can be analysed
// again. Fails unless every gate in GATE holds.
//
// Configuration: see common.mjs, plus
//   MSW_EXPECT_ID      the instance that has the fixture open
//   MSW_AVSYNC_BARS    the fixture's number of bars

import { BrowserRun, required, sleep } from './common.mjs';
import { analyse, GATE } from './av-sync-analysis.mjs';
import { cursorClusters } from './av-sync-frame.mjs';
import { installAvSyncHooks } from './av-sync-hooks.mjs';

const run = new BrowserRun('avsync');
const id = required('MSW_EXPECT_ID');
const bars = Number(required('MSW_AVSYNC_BARS'));
if (!Number.isInteger(bars) || bars < GATE.skipBars + GATE.minValidBars + 1) {
  throw new Error(`MSW_AVSYNC_BARS=${process.env.MSW_AVSYNC_BARS} is too few bars to measure`);
}

async function until(page, description, predicate, timeoutMs) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (await page.evaluate(predicate)) return;
    await sleep(250);
  }
  const state = await page.evaluate(() => ({
    decoded: window.__av.decoded.length,
    shown: window.__av.shown.length,
    contexts: window.__av.contexts.map((c) => ({
      onsets: c.onsets.length,
      state: c.latency.length ? c.latency[c.latency.length - 1][3] : null,
    })),
    errors: window.__av.errors,
  }));
  throw new Error(`${description} within ${timeoutMs / 1000} s: ${JSON.stringify(state)}`);
}

await run.run(async (browser) => {
  const context = await run.newContext(browser);
  // Chrome reports the output device's latency to 1 ms only to a page that may use the
  // microphone (8 ms otherwise); the analysis subtracts it. The client opens the microphone only
  // when the user turns it on.
  await context.grantPermissions(['microphone']);
  await context.addInitScript(installAvSyncHooks, String(cursorClusters));
  const page = await run.newPage(context, 'avsync');
  await page.goto(run.address(`/s/${id}/`), { waitUntil: 'domcontentloaded', timeout: 60_000 });
  if (await run.waitForInstance(page, 'avsync') !== id) {
    throw new Error(`the page left instance ${id}`);
  }
  await until(page, 'the page did not decode, present and analyse video frames',
    () => window.__av.shown.length > 0 && window.__av.decoded.some((d) => d.clusters), 60_000);
  await until(page, 'the page\'s audio did not start',
    () => window.__av.contexts.some((c) => c.latency.length && c.latency[c.latency.length - 1][3] === 'running'),
    60_000);
  const baselineEnd = await page.evaluate(() => performance.now());
  // the client's lip sync (patches/selkies) publishes its state on window.selkiesAvSync: sample it
  // every second, beside the measurement
  await page.evaluate(() => {
    window.__avSyncSamples = [];
    setInterval(() => {
      const state = window.selkiesAvSync;
      window.__avSyncSamples.push({ t: performance.now(), ...(state ? JSON.parse(JSON.stringify(state)) : { missing: true }) });
    }, 1000);
  });
  run.step(`instance ${id} renders and its audio runs; waiting for playback`);
  run.writeJson('avsync-ready.json', { id });

  await until(page, 'no note was heard after playback was requested',
    () => window.__av.contexts.some((c) => c.onsets.length > 0), 120_000);
  await sleep(8_000);
  await run.screenshot(page, 'avsync-playing');
  await sleep((bars - 8) * GATE.barMs + 2_000);
  // the smoke test measures the CPU time every process used over the playback, this browser's
  // included, so it takes its second snapshot while the browser still runs: now, before it
  // writes avsync-measured.json
  run.writeJson('avsync-played.json', { at: Date.now() });
  await run.waitForFile('avsync-measured.json', 60_000);

  const raw = await page.evaluate(async () => ({
    ...window.__av,
    avSync: window.__avSyncSamples,
    microphonePermission: (await navigator.permissions.query({ name: 'microphone' })).state,
  }));
  raw.bars = bars;
  raw.baselineEnd = baselineEnd;
  run.writeJson('av-sync-raw.json', raw);
  const analysis = analyse(raw, { bars, baselineEnd });
  analysis.gate = GATE;
  analysis.metrics.browser = run.result.browserVersion;
  // the lip sync's state at the end of playback, and the range of the sound's delay and of the
  // picture's hold during it (one of them is 0 at any time)
  const synced = raw.avSync.filter((s) => !s.missing && s.t >= baselineEnd);
  const last = raw.avSync[raw.avSync.length - 1] ?? { missing: true };
  const range = (name) => (synced.length === 0 ? null
    : { min: Math.min(...synced.map((s) => s[name])), max: Math.max(...synced.map((s) => s[name])) });
  analysis.metrics.lipSync = { last, delayMs: range('delayMs'), holdMs: range('holdMs') };
  if (last.missing || last.requested !== true || last.active !== true) {
    analysis.passed = false;
    analysis.problems.push(`the page's lip sync was not on at the end of playback: ${JSON.stringify(last)}`);
  }
  run.writeJson('av-sync.json', analysis);
  run.result.avsync = analysis.metrics.deltaMs || null;
  if (!analysis.passed) {
    throw new Error(analysis.problems.join('; '));
  }
  const m = analysis.metrics.deltaMs;
  run.step(`sound after cursor: median ${m.median} ms (p10 ${m.p10}, p90 ${m.p90}; by third ${analysis.metrics.parts.map((q) => `${q.p10} to ${q.p90}`).join(', ')}; drift ${m.drift}) over ${analysis.metrics.validBars} bars`);
});
