// Browser-level check of a running MuseScore Web container.
//
// Opens the Selkies web client the way a user would (HTTPS, basic auth,
// self-signed certificate accepted), waits for the remote desktop stream to
// render, and fails unless the rendered page shows real, varied content
// rather than a blank or uniform frame. Saves screenshots and the browser
// console log for review.
//
// Configuration comes from the environment so credentials never appear in
// process listings:
//   MSW_URL       e.g. https://127.0.0.1:3001/
//   MSW_USER      basic auth user
//   MSW_PASSWORD  basic auth password
//   MSW_OUT       directory for screenshots and logs
//   MSW_CHANNEL   browser channel, default "chrome" (Google Chrome decodes H.264)

import { chromium } from 'playwright-core';
import { PNG } from 'pngjs';
import fs from 'node:fs';
import path from 'node:path';

function required(name) {
  const value = process.env[name];
  if (!value) {
    throw new Error(`${name} must be set`);
  }
  return value;
}

const url = required('MSW_URL');
const username = required('MSW_USER');
const password = required('MSW_PASSWORD');
const outDir = required('MSW_OUT');
const channel = process.env.MSW_CHANNEL || 'chrome';
const deadlineMs = 150_000;

// A frame counts as showing an application when many distinct colours are
// present and a substantial part of the viewport is not near-black.
function frameStats(buffer) {
  const png = PNG.sync.read(buffer);
  const colours = new Set();
  let lit = 0;
  const total = png.width * png.height;
  for (let i = 0; i < png.data.length; i += 4 * 7) {
    const r = png.data[i];
    const g = png.data[i + 1];
    const b = png.data[i + 2];
    colours.add((r >> 3) << 10 | (g >> 3) << 5 | (b >> 3));
    if (r + g + b > 90) lit += 1;
  }
  const sampled = Math.ceil(total / 7);
  return { width: png.width, height: png.height, colours: colours.size, litFraction: lit / sampled };
}

fs.mkdirSync(outDir, { recursive: true });
const consoleLog = fs.createWriteStream(path.join(outDir, 'browser-console.log'));
const result = { url, channel, passed: false };

const browser = await chromium.launch({
  channel,
  headless: true,
  args: ['--autoplay-policy=no-user-gesture-required'],
});
try {
  const context = await browser.newContext({
    ignoreHTTPSErrors: true,
    httpCredentials: { username, password },
    viewport: { width: 1600, height: 1000 },
  });
  const page = await context.newPage();
  page.on('console', (msg) => consoleLog.write(`[${msg.type()}] ${msg.text()}\n`));
  page.on('pageerror', (err) => consoleLog.write(`[pageerror] ${err.message}\n`));

  const response = await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 60_000 });
  result.status = response ? response.status() : null;
  if (result.status !== 200) {
    throw new Error(`expected HTTP 200 from ${url}, got ${result.status}`);
  }
  result.title = await page.title();

  await page.waitForSelector('canvas, video', { state: 'attached', timeout: 60_000 });

  const started = Date.now();
  let stats = null;
  let shot = null;
  while (Date.now() - started < deadlineMs) {
    await page.waitForTimeout(5_000);
    shot = await page.screenshot();
    stats = frameStats(shot);
    if (stats.colours >= 200 && stats.litFraction >= 0.25) {
      break;
    }
  }
  fs.writeFileSync(path.join(outDir, 'browser-stream.png'), shot);
  result.frame = stats;
  result.waitedMs = Date.now() - started;
  if (!(stats.colours >= 200 && stats.litFraction >= 0.25)) {
    throw new Error(`stream did not render application content: ${JSON.stringify(stats)}`);
  }
  result.passed = true;
} catch (error) {
  result.error = String(error && error.message ? error.message : error);
} finally {
  await browser.close();
  consoleLog.end();
  fs.writeFileSync(path.join(outDir, 'browser-result.json'), JSON.stringify(result, null, 2));
  console.log(JSON.stringify(result, null, 2));
}
process.exit(result.passed ? 0 : 1);
