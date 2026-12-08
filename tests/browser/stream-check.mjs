// Browser-level check of a running MuseScore Web container.
//
// Opens the Selkies web client the way a user would (HTTPS, basic auth,
// self-signed certificate accepted), waits for the remote desktop stream to
// render, and fails unless the rendered page shows real, varied content
// rather than a blank or uniform frame. Then opens a second page, as a second
// tab or device of the same user would, and fails unless it renders too and
// the server lists both pages as controllers: the second joins the session
// beside the first instead of taking it over. Saves screenshots and the
// browser console log for review.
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

const rendersApplication = (stats) => stats.colours >= 200 && stats.litFraction >= 0.25;

fs.mkdirSync(outDir, { recursive: true });
const consoleLog = fs.createWriteStream(path.join(outDir, 'browser-console.log'));
const result = { url, channel, passed: false, pages: {} };

// Open the client in a new page and wait until the stream shows the application.
async function openStream(context, name, viewport) {
  const page = await context.newPage();
  await page.setViewportSize(viewport);
  page.on('console', (msg) => consoleLog.write(`[${name}] [${msg.type()}] ${msg.text()}\n`));
  page.on('pageerror', (err) => consoleLog.write(`[${name}] [pageerror] ${err.message}\n`));
  const entry = { viewport };
  result.pages[name] = entry;

  const response = await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 60_000 });
  entry.status = response ? response.status() : null;
  if (entry.status !== 200) {
    throw new Error(`${name}: expected HTTP 200 from ${url}, got ${entry.status}`);
  }
  entry.title = await page.title();
  await page.waitForSelector('canvas, video', { state: 'attached', timeout: 60_000 });

  const started = Date.now();
  let stats = null;
  let shot = null;
  while (Date.now() - started < deadlineMs) {
    await page.waitForTimeout(5_000);
    shot = await page.screenshot();
    stats = frameStats(shot);
    if (rendersApplication(stats)) {
      break;
    }
  }
  fs.writeFileSync(path.join(outDir, `browser-${name}.png`), shot);
  entry.frame = stats;
  entry.waitedMs = Date.now() - started;
  if (!rendersApplication(stats)) {
    throw new Error(`${name}: stream did not render application content: ${JSON.stringify(stats)}`);
  }
  return page;
}

const browser = await chromium.launch({
  channel,
  headless: true,
  args: ['--autoplay-policy=no-user-gesture-required'],
});
try {
  const context = await browser.newContext({
    ignoreHTTPSErrors: true,
    httpCredentials: { username, password },
  });
  await openStream(context, 'first', { width: 1600, height: 1000 });
  // a second device of the same user, with a smaller screen
  await openStream(context, 'second', { width: 1280, height: 800 });

  const sessionsResponse = await context.request.get(new URL('api/sessions', url).href);
  if (!sessionsResponse.ok()) {
    throw new Error(`GET /api/sessions answered HTTP ${sessionsResponse.status()}`);
  }
  const listing = await sessionsResponse.json();
  result.sessions = listing;
  if (!listing || !Array.isArray(listing.sessions)) {
    throw new Error(`GET /api/sessions returned no session list: ${JSON.stringify(listing)}`);
  }
  const { sessions } = listing;
  const roles = sessions.map((s) => s.role);
  if (sessions.length !== 2 || !roles.every((role) => role === 'controller')) {
    throw new Error(`expected both pages connected as controllers, the server lists ${JSON.stringify(roles)}`);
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
