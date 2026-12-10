// Shared by the browser checks: settings from the environment, the browser,
// pages that log to the run's console log, and the test that a page shows the
// streamed application.
//
// Configuration comes from the environment so credentials never appear in
// process listings:
//   MSW_URL        e.g. https://127.0.0.1:3001/
//   MSW_USER       basic auth user
//   MSW_PASSWORD   basic auth password
//   MSW_OUT        directory for screenshots, logs and the result file
//   MSW_CHANNEL    browser channel, default "chrome" (Google Chrome decodes H.264)

import { chromium } from 'playwright-core';
import { PNG } from 'pngjs';
import fs from 'node:fs';
import path from 'node:path';

export function required(name) {
  const value = process.env[name];
  if (!value) {
    throw new Error(`${name} must be set`);
  }
  return value;
}

export const INSTANCE_PATH = /^\/s\/([0-9a-f]{32})\/$/;
export const sleep = (ms) => new Promise((resolve) => { setTimeout(resolve, ms); });
const renderDeadlineMs = 150_000;

// A frame counts as showing an application when many distinct colours are
// present and a substantial part of the viewport is not near-black.
export function frameStats(buffer) {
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

export const rendersApplication = (stats) => stats.colours >= 200 && stats.litFraction >= 0.25;

// One run of a browser check: its settings, result and console log. run()
// launches the browser, runs the scenario and always writes
// browser-result-<name>.json, then exits non-zero unless the scenario passed.
export class BrowserRun {
  constructor(name) {
    this.name = name;
    this.url = required('MSW_URL');
    this.username = required('MSW_USER');
    this.password = required('MSW_PASSWORD');
    this.outDir = required('MSW_OUT');
    this.channel = process.env.MSW_CHANNEL || 'chrome';
    fs.mkdirSync(this.outDir, { recursive: true });
    this.consoleLog = fs.createWriteStream(this.file(`browser-console-${name}.log`));
    this.result = { url: this.url, channel: this.channel, scenario: name, passed: false, steps: [], pages: {} };
  }

  file(name) {
    return path.join(this.outDir, name);
  }

  address(pathname) {
    return new URL(pathname, this.url).href;
  }

  step(text) {
    this.result.steps.push(text);
    console.log(`[browser] ${text}`);
  }

  // A browser context logged in with the deployment's credentials: one per
  // device, because Web Locks and storage are per context.
  newContext(browser) {
    return browser.newContext({
      ignoreHTTPSErrors: true,
      httpCredentials: { username: this.username, password: this.password },
    });
  }

  async newPage(context, name, viewport = { width: 1600, height: 1000 }) {
    const page = await context.newPage();
    await page.setViewportSize(viewport);
    page.on('console', (msg) => this.consoleLog.write(`[${name}] [${msg.type()}] ${msg.text()}\n`));
    page.on('pageerror', (err) => this.consoleLog.write(`[${name}] [pageerror] ${err.message}\n`));
    this.result.pages[name] = { viewport };
    return page;
  }

  async screenshot(page, name) {
    fs.writeFileSync(this.file(`browser-${name}.png`), await page.screenshot());
  }

  // Wait until the stream on the page shows the application.
  async waitForRender(page, name) {
    const started = Date.now();
    let stats = null;
    let shot = null;
    while (Date.now() - started < renderDeadlineMs) {
      await page.waitForTimeout(5_000);
      shot = await page.screenshot();
      stats = frameStats(shot);
      if (rendersApplication(stats)) {
        break;
      }
    }
    fs.writeFileSync(this.file(`browser-${name}.png`), shot);
    this.result.pages[name] = { ...this.result.pages[name], frame: stats, waitedMs: Date.now() - started };
    if (!rendersApplication(stats)) {
      throw new Error(`${name}: stream did not render application content: ${JSON.stringify(stats)}`);
    }
  }

  // Wait until the page owns an instance and the stream shows the application;
  // return the instance id.
  //
  // The id is the one of the document whose tab guard published that it owns its
  // instance (<html data-msw-instance="owned">), read in that same document. Until
  // the guard has decided, the address is no answer: a duplicated tab starts on the
  // first tab's address and is sent on to a MuseScore of its own only once the
  // guard has found the first tab's lock held. waitForFunction follows the page
  // through those navigations.
  async waitForInstance(page, name) {
    const owned = await page.waitForFunction(
      () => document.documentElement.dataset.mswInstance === 'owned' && location.pathname,
      null, { timeout: 120_000 });
    const pathname = await owned.jsonValue();
    await owned.dispose();
    const match = INSTANCE_PATH.exec(pathname);
    if (match === null) {
      throw new Error(`${name}: the tab guard owns an instance on ${pathname}, which is no instance's address`);
    }
    const id = match[1];
    await page.waitForSelector('canvas, video', { state: 'attached', timeout: 60_000 });
    await this.waitForRender(page, name);
    const now = INSTANCE_PATH.exec(new URL(page.url()).pathname);
    if (now === null || now[1] !== id) {
      throw new Error(`${name}: the page left instance ${id} for ${page.url()} after its guard owned it`);
    }
    this.result.pages[name].instance = id;
    return id;
  }

  // Wait for the smoke test to create `name` in MSW_OUT; return its JSON content.
  async waitForFile(name, deadlineMs) {
    const file = this.file(name);
    const until = Date.now() + deadlineMs;
    while (!fs.existsSync(file)) {
      if (Date.now() > until) {
        throw new Error(`the smoke test never wrote ${name}`);
      }
      await sleep(1_000);
    }
    return JSON.parse(fs.readFileSync(file, 'utf8'));
  }

  writeJson(name, value) {
    fs.writeFileSync(this.file(name), JSON.stringify(value, null, 2));
  }

  async run(scenario) {
    const browser = await chromium.launch({
      channel: this.channel,
      headless: true,
      args: ['--autoplay-policy=no-user-gesture-required'],
    });
    try {
      this.result.browserVersion = browser.version();
      await scenario(browser);
      this.result.passed = true;
    } catch (error) {
      this.result.error = String(error && error.message ? error.message : error);
    } finally {
      await browser.close();
      this.consoleLog.end();
      this.writeJson(`browser-result-${this.name}.json`, this.result);
      console.log(JSON.stringify(this.result, null, 2));
    }
    process.exit(this.result.passed ? 0 : 1);
  }
}
