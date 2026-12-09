// Does a MIDI keyboard on the user's computer play into MuseScore?
//
// Opens one MuseScore instance in Google Chrome with midi-hooks.js installed (a stand-in Web MIDI
// keyboard). The bridge must not ask for MIDI access by itself; the test presses its control and
// waits for it to connect (<html data-msw-midi="connected">), then writes midi-ready.json. The smoke
// test, which has opened tests/fixtures/midi-input.musicxml in that instance, puts MuseScore in note
// input mode and writes midi-play.json. The test then plays C4, E4, G4 and C5 as quarter notes would
// be played, with what a real keyboard sends between them and the bridge must leave out or thin (active
// sensing, and a burst of pitch bend faster than seqd takes), checks that the bridge stayed connected,
// and writes midi-played.json. The smoke test checks the saved score.
//
// Configuration: see common.mjs, plus
//   MSW_EXPECT_ID      the instance that has the fixture open

import { fileURLToPath } from 'node:url';
import { BrowserRun, required, sleep } from './common.mjs';

const NOTES = [60, 64, 67, 72];
// seqd takes at most 1000 messages a second with a burst of 1000, and closes a connection that sends
// more: without its thinning, this burst would end the bridge's connection
const BEND_BURST = 1500;

const run = new BrowserRun('midi');
const id = required('MSW_EXPECT_ID');
const hooks = fileURLToPath(new URL('./midi-hooks.js', import.meta.url));

const bridgeState = (page) => page.evaluate(() => document.documentElement.dataset.mswMidi ?? null);

await run.run(async (browser) => {
  const context = await run.newContext(browser);
  await context.addInitScript({ path: hooks });
  const page = await run.newPage(context, 'midi');
  await page.goto(run.address(`/s/${id}/`), { waitUntil: 'domcontentloaded', timeout: 60_000 });
  if (await run.waitForInstance(page, 'midi') !== id) {
    throw new Error(`the page left instance ${id}`);
  }
  await page.waitForFunction(() => document.documentElement.dataset.mswInstance === 'owned', null,
    { timeout: 30_000 });

  const before = await bridgeState(page);
  const askedEarly = await page.evaluate(() => window.__mswTestKeyboard.requests.length);
  if (before !== 'off' || askedEarly !== 0) {
    throw new Error(`before its control was pressed the bridge was "${before}" and had asked for MIDI access `
      + `${askedEarly} times: it must wait for the user`);
  }
  await page.click('#msw-midi');
  await page.waitForFunction(() => document.documentElement.dataset.mswMidi === 'connected', null,
    { timeout: 30_000 }).catch(async () => {
    throw new Error(`the bridge did not connect within 30 s: it is "${await bridgeState(page)}", `
      + `its control says "${await page.getAttribute('#msw-midi', 'title')}"`);
  });
  const options = await page.evaluate(() => window.__mswTestKeyboard.requests[0]);
  if (options === null || options.sysex !== false) {
    throw new Error(`the bridge asked for MIDI access with ${JSON.stringify(options)}, expected { sysex: false }`);
  }
  const label = (await page.textContent('#msw-midi')).trim();
  if (!label.includes('Smoke Test Keyboard')) {
    throw new Error(`the bridge's control reads "${label}", which does not name the keyboard`);
  }
  run.step(`instance ${id}: the bridge connected once its control was pressed ("${label}")`);
  await run.screenshot(page, 'midi-connected');
  run.writeJson('midi-ready.json', { id });

  await run.waitForFile('midi-play.json', 300_000);
  const play = (bytes) => page.evaluate((message) => window.__mswTestKeyboard.play(message), bytes);
  for (const note of NOTES) {
    await play([0xfe]); // active sensing, which many keyboards send every 300 ms
    await play([0x90, note, 96]);
    await page.evaluate((count) => {
      for (let value = 0; value < count; value += 1) {
        window.__mswTestKeyboard.play([0xe0, value & 0x7f, (value >> 7) & 0x7f]);
      }
      window.__mswTestKeyboard.play([0xe0, 0x00, 0x40]); // back to the centre
    }, BEND_BURST);
    await sleep(150);
    await play([0x80, note, 64]);
    await sleep(500);
  }
  await sleep(1_000);
  const after = await bridgeState(page);
  if (after !== 'connected') {
    throw new Error(`after playing, the bridge was "${after}": the session manager or seqd closed its connection `
      + `("${await page.getAttribute('#msw-midi', 'title')}")`);
  }
  run.step(`played MIDI notes ${NOTES.join(', ')}, each with active sensing and ${BEND_BURST} pitch bends`);
  run.writeJson('midi-played.json', { notes: NOTES });
});
