// Browser-level checks of a running MuseScore Web container: every browser tab
// gets a MuseScore of its own.
//
// Opens the web client the way a user would (HTTPS, basic auth, self-signed
// certificate accepted) in Google Chrome, and fails unless every page renders
// the streamed application (many colours, mostly not black) and the server
// agrees about which tab owns which MuseScore. Saves screenshots, the browser
// console log and browser-result-<scenario>.json in MSW_OUT whether it passes
// or fails.
//
// MSW_SCENARIO selects what is checked:
//
//   handover  One page opens the address and must land on the instance that
//             was started ahead of it (MSW_EXPECT_ID): no tab waits for a
//             MuseScore to start while a spare is ready.
//
//   tabs      Run against a container with MUSESCORE_SPARE_INSTANCES=0,
//             MUSESCORE_MAX_INSTANCES=3 and a short MUSESCORE_DETACHED_GRACE
//             (MSW_GRACE_SECONDS):
//             1. pages A and B open the address and each gets its own
//                instance; the manager lists each with one page, and each
//                instance's Selkies lists one controller;
//             2. reloading A keeps its instance;
//             3. a duplicate of A (its sessionStorage copied, as Chrome's
//                Duplicate Tab does) opening A's address gets a new instance C
//                and leaves A connected;
//             4. at the limit a fourth page shows the instance list and the
//                API answers 503 without starting a MuseScore;
//             5. writes browser-ready.json ({a, b, c}) and keeps every page
//                open until the file browser-release appears: the smoke test
//                checks the instances' processes meanwhile, quits one
//                MuseScore, opens one score in A and C and restarts the
//                manager. browser-release holds JSON {"shared_score": "<path>"};
//             6. A still renders, and A and C show the shared-score banner;
//             7. a page in a second browser (another device) opening C's
//                address takes C over: C shows the taken-over notice;
//             8. B is closed: after the grace period its instance ends as
//                idle, and its address shows the ended page.
//
// Configuration: see common.mjs, plus
//   MSW_SCENARIO       handover or tabs
//   MSW_EXPECT_ID      (handover) the spare instance's id
//   MSW_GRACE_SECONDS  (tabs) the container's MUSESCORE_DETACHED_GRACE

import path from 'node:path';
import { BrowserRun, required, sleep } from './common.mjs';

const scenario = required('MSW_SCENARIO');
const run = new BrowserRun(scenario);
// the manager polls each instance's page count every 5 s
const managerPollMs = 5_000;
const holdDeadlineMs = 20 * 60_000;

async function api(context, method, apiPath) {
  const target = run.address(apiPath);
  const options = { headers: { Origin: new URL(run.url).origin } };
  const response = method === 'GET'
    ? await context.request.get(target, options)
    : await context.request.fetch(target, { ...options, method });
  let body = null;
  try {
    body = await response.json();
  } catch {
    throw new Error(`${method} ${apiPath} answered HTTP ${response.status()} without JSON`);
  }
  return { status: response.status(), body };
}

async function instances(context) {
  const { status, body } = await api(context, 'GET', '/msw/api/instances');
  if (status !== 200 || !Array.isArray(body.instances)) {
    throw new Error(`GET /msw/api/instances answered ${status}: ${JSON.stringify(body)}`);
  }
  return body.instances;
}

// Poll the manager until `predicate(instances)` holds (it sees pages every 5 s).
async function untilInstances(context, description, predicate, timeoutMs = 4 * managerPollMs) {
  const deadline = Date.now() + timeoutMs;
  let listed = [];
  while (Date.now() < deadline) {
    listed = await instances(context);
    if (predicate(listed)) {
      return listed;
    }
    await sleep(1_000);
  }
  throw new Error(`${description}: the manager lists ${JSON.stringify(listed)}`);
}

const pagesOf = (listed, id) => (listed.find((i) => i.id === id) || { pages: -1 }).pages;

async function controllers(context, id) {
  const response = await context.request.get(run.address(`/s/${id}/api/sessions`));
  if (!response.ok()) {
    throw new Error(`GET /s/${id}/api/sessions answered HTTP ${response.status()}`);
  }
  const listing = await response.json();
  if (!listing || !Array.isArray(listing.sessions)) {
    throw new Error(`GET /s/${id}/api/sessions returned no session list: ${JSON.stringify(listing)}`);
  }
  return listing.sessions.map((s) => s.role);
}

async function handover(context) {
  const expected = required('MSW_EXPECT_ID');
  const page = await run.newPage(context, 'handover');
  await page.goto(run.url, { waitUntil: 'domcontentloaded', timeout: 60_000 });
  const started = Date.now();
  const id = await run.waitForInstance(page, 'handover');
  run.result.handover = { id, msToRender: Date.now() - started };
  if (id !== expected) {
    throw new Error(`the page opened instance ${id}, not the spare ${expected} that was ready`);
  }
  run.step(`a new tab was given the ready spare ${id}`);
}

async function tabs(browser, context) {
  const graceMs = Number(required('MSW_GRACE_SECONDS')) * 1000;

  const pageA = await run.newPage(context, 'a');
  await pageA.goto(run.url, { waitUntil: 'domcontentloaded', timeout: 60_000 });
  const a = await run.waitForInstance(pageA, 'a');
  const pageB = await run.newPage(context, 'b', { width: 1280, height: 800 });
  await pageB.goto(run.url, { waitUntil: 'domcontentloaded', timeout: 60_000 });
  const b = await run.waitForInstance(pageB, 'b');
  if (a === b) {
    throw new Error(`two tabs share instance ${a}`);
  }
  await untilInstances(context, 'one page each on A and B',
    (l) => l.length === 2 && pagesOf(l, a) === 1 && pagesOf(l, b) === 1);
  for (const id of [a, b]) {
    const roles = await controllers(context, id);
    if (roles.length !== 1 || roles[0] !== 'controller') {
      throw new Error(`instance ${id}: expected one controller, Selkies lists ${JSON.stringify(roles)}`);
    }
  }
  run.step(`tabs A and B have instances ${a} and ${b}, one controller each`);

  await pageA.reload({ waitUntil: 'domcontentloaded' });
  if (await run.waitForInstance(pageA, 'a-reloaded') !== a) {
    throw new Error(`reloading A left instance ${a}`);
  }
  await untilInstances(context, 'A keeps its instance after a reload',
    (l) => l.length === 2 && pagesOf(l, a) === 1);
  run.step('reloading A kept its instance');

  // Duplicate Tab copies sessionStorage into the new tab, once
  const stored = await pageA.evaluate(() => JSON.stringify(Object.entries(sessionStorage)));
  const pageC = await run.newPage(context, 'c');
  await pageC.addInitScript((entries) => {
    if (sessionStorage.getItem('msw-test-duplicated') === null) {
      for (const [key, value] of JSON.parse(entries)) {
        sessionStorage.setItem(key, value);
      }
      sessionStorage.setItem('msw-test-duplicated', '1');
    }
  }, stored);
  await pageC.goto(run.address(`/s/${a}/`), { waitUntil: 'domcontentloaded', timeout: 60_000 });
  const c = await run.waitForInstance(pageC, 'c');
  if (c === a || c === b) {
    throw new Error(`the duplicate of A opened instance ${c} instead of a new one`);
  }
  await untilInstances(context, 'the duplicate leaves A connected',
    (l) => l.length === 3 && pagesOf(l, a) === 1 && pagesOf(l, c) === 1);
  const rolesA = await controllers(context, a);
  if (rolesA.length !== 1) {
    throw new Error(`after the duplicate opened, instance ${a} lists ${JSON.stringify(rolesA)}`);
  }
  run.step(`a duplicate of A got its own instance ${c}; A stayed connected`);

  const pageD = await run.newPage(context, 'd');
  await pageD.goto(run.url, { waitUntil: 'domcontentloaded', timeout: 60_000 });
  await pageD.waitForSelector('#msw-instance-list', { timeout: 60_000 });
  const listedIds = await pageD.$$eval('#msw-instance-list [data-instance-id]',
    (rows) => rows.map((row) => row.getAttribute('data-instance-id')).sort());
  if (JSON.stringify(listedIds) !== JSON.stringify([a, b, c].sort())) {
    throw new Error(`the instance list shows ${JSON.stringify(listedIds)}`);
  }
  await run.screenshot(pageD, 'limit');
  const refused = await api(context, 'POST', '/msw/api/instances');
  if (refused.status !== 503 || refused.body.reason !== 'limit') {
    throw new Error(`POST at the limit answered ${refused.status}: ${JSON.stringify(refused.body)}`);
  }
  if ((await instances(context)).length !== 3) {
    throw new Error('a MuseScore was started beyond the limit');
  }
  await pageD.close();
  run.step('at the limit a new tab shows the instance list and no MuseScore starts');

  run.writeJson('browser-ready.json', { a, b, c });
  run.step('waiting for the smoke test (browser-release)');
  const { shared_score: sharedScore } = await run.waitForFile('browser-release', holdDeadlineMs);
  run.result.sharedScore = sharedScore;

  await run.waitForRender(pageA, 'a-after-manager-restart');
  for (const [page, name] of [[pageA, 'a'], [pageC, 'c']]) {
    await page.waitForSelector('#msw-shared-banner', { timeout: 4 * managerPollMs });
    const banner = await page.textContent('#msw-shared-banner');
    if (!banner.includes(path.basename(sharedScore))) {
      throw new Error(`${name}: the shared-score banner does not name ${sharedScore}: ${banner}`);
    }
    await run.screenshot(page, `${name}-shared`);
  }
  run.step('A still renders after the manager restarted; A and C warn about the shared score');

  const otherDevice = await run.newContext(browser);
  const pageF = await run.newPage(otherDevice, 'other-device');
  await pageF.goto(run.address(`/s/${c}/`), { waitUntil: 'domcontentloaded', timeout: 60_000 });
  if (await run.waitForInstance(pageF, 'other-device') !== c) {
    throw new Error(`the other device left instance ${c}`);
  }
  await pageC.waitForSelector('#msw-taken-over', { timeout: 30_000 });
  await run.screenshot(pageC, 'c-taken-over');
  run.step(`another device took instance ${c} over; tab C says so`);

  await pageB.close();
  const endDeadline = Date.now() + graceMs + 120_000;
  let ended = null;
  while (Date.now() < endDeadline) {
    const { status, body } = await api(context, 'GET', `/msw/api/instances/${b}`);
    if (status !== 200) {
      throw new Error(`GET /msw/api/instances/${b} answered ${status}: ${JSON.stringify(body)}`);
    }
    if (body.state === 'ENDED') {
      ended = body;
      break;
    }
    await sleep(2_000);
  }
  if (!ended || ended.reason !== 'idle') {
    throw new Error(`instance ${b} did not end as idle after its tab closed: ${JSON.stringify(ended)}`);
  }
  run.result.ended = ended;
  const pageE = await run.newPage(context, 'ended');
  await pageE.goto(run.address(`/s/${b}/`), { waitUntil: 'domcontentloaded', timeout: 60_000 });
  await pageE.waitForSelector(`#msw-ended[data-instance-id="${b}"][data-reason="idle"]`, { timeout: 30_000 });
  await run.screenshot(pageE, 'ended');
  run.step(`B's instance ended as idle after the grace period; its address shows the ended page`);
  run.result.instances = { a, b, c };
}

await run.run(async (browser) => {
  const context = await run.newContext(browser);
  if (scenario === 'handover') {
    await handover(context);
  } else if (scenario === 'tabs') {
    await tabs(browser, context);
  } else {
    throw new Error(`unknown MSW_SCENARIO ${scenario}`);
  }
});
