// Unit tests for the cursor search in one frame: node --test tests/browser/*.test.mjs
import { test } from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import { cursorClusters } from './av-sync-frame.mjs';

// MuseScore's playback cursor over the white page and over a black staff line, as Chrome
// converts the stream for display (VideoFrame.copyTo RGBX, BT.709)
const PAGE = [255, 255, 255];
const LINE = [0, 0, 0];
const CURSOR = [77, 146, 206];
const CURSOR_ON_LINE = [0, 69, 129];

// An RGBX frame: `offset` bytes before the first row, rows `stride` bytes apart
function frame(width, height, { offset = 0, padding = 0 } = {}) {
  const stride = 4 * width + padding;
  const data = new Uint8Array(offset + stride * height);
  const set = (x, y, [r, g, b]) => {
    const i = offset + y * stride + 4 * x;
    data[i] = r;
    data[i + 1] = g;
    data[i + 2] = b;
    data[i + 3] = 255;
  };
  for (let y = 0; y < height; y++) for (let x = 0; x < width; x++) set(x, y, PAGE);
  return { data, offset, stride, width, height, set };
}

// a system's five staff lines, 2 pixels thick and 12 apart, from row `top`
const staffLine = (top, y) => y >= top && y < top + 60 && (y - top) % 12 < 2;

function drawCursor(f, x0, width, top, bottom, staffTop) {
  for (let y = top; y < bottom; y++) {
    for (let x = x0; x < x0 + width; x++) f.set(x, y, staffLine(staffTop, y) ? CURSOR_ON_LINE : CURSOR);
  }
}

function drawStaff(f, staffTop) {
  for (let y = 0; y < f.height; y++) {
    if (staffLine(staffTop, y)) for (let x = 0; x < f.width; x++) f.set(x, y, LINE);
  }
}

const find = (f) => cursorClusters(f.data, f.offset, f.stride, f.width, f.height);

test('finds MuseScore\'s cursor across the staff lines that cut it', () => {
  const f = frame(320, 200);
  drawStaff(f, 60);
  drawCursor(f, 100, 4, 32, 150, 60); // 3 spatium above the staff to 6 below, spatium 9
  const { clusters, more } = find(f);
  assert.equal(more, false);
  assert.equal(clusters.length, 1);
  const [c] = clusters;
  assert.equal(c.x0, 100);
  assert.equal(c.x1, 103);
  // the run is cut where a box holds too much of a staff line, so it is a part of the cursor
  assert.ok(c.run >= 16 && c.top >= 32 && c.bottom <= 152, JSON.stringify(c));
});

test('averages each box of 2 x 4 pixels against the thresholds', () => {
  // one colour per frame: a mean blue of 171 passes, 170 does not; likewise b - r and b - g
  const cases = [
    [[100, 140, 171], true], [[100, 140, 170], false],
    [[110, 140, 171], true], [[111, 140, 171], false],
    [[100, 145, 171], true], [[100, 146, 171], false],
  ];
  for (const [colour, blue] of cases) {
    const f = frame(8, 16);
    for (let y = 0; y < 16; y++) for (let x = 0; x < 8; x++) f.set(x, y, colour);
    assert.equal(find(f).clusters.length, blue ? 1 : 0, `rgb(${colour})`);
  }
  // half a box of pure blue and half of white average to rgb(128, 128, 255): blue enough
  const f = frame(8, 16);
  for (let y = 0; y < 16; y++) for (let x = 0; x < 8; x += 2) f.set(x, y, [0, 0, 255]);
  assert.equal(find(f).clusters.length, 1);
});

test('finds a cursor that straddles two boxes', () => {
  for (const x0 of [101, 102, 103]) {
    const f = frame(320, 200);
    drawCursor(f, x0, 4, 40, 140, 1000);
    const { clusters } = find(f);
    assert.equal(clusters.length, 1, `cursor at x = ${x0}`);
    assert.ok(clusters[0].x0 <= x0 && clusters[0].x1 >= x0 + 3, JSON.stringify(clusters[0]));
  }
});

test('reads rows by their stride and from their offset', () => {
  const plain = frame(320, 200);
  const padded = frame(320, 200, { offset: 64, padding: 48 });
  for (const f of [plain, padded]) drawCursor(f, 200, 4, 40, 140, 1000);
  assert.deepEqual(find(padded), find(plain));
});

test('ignores a blue run shorter than four boxes', () => {
  const f = frame(320, 200);
  drawCursor(f, 50, 4, 40, 52, 1000); // 12 rows: three boxes
  drawCursor(f, 150, 4, 40, 56, 1000); // 16 rows: four boxes
  const { clusters } = find(f);
  assert.equal(clusters.length, 1);
  assert.equal(clusters[0].x0, 150);
});

test('caps the clusters and says when there were more', () => {
  const f = frame(640, 100);
  for (let k = 0; k < 9; k++) drawCursor(f, 20 + 60 * k, 4, 10, 90, 1000);
  const { clusters, more } = find(f);
  assert.equal(clusters.length, 8);
  assert.equal(more, true);
});

test('runs from its source text alone, as the analyser worker runs it', () => {
  const context = vm.createContext({ Int32Array, Math });
  vm.runInContext(String(cursorClusters), context);
  const f = frame(320, 200);
  drawStaff(f, 60);
  drawCursor(f, 100, 4, 32, 150, 60);
  const fromSource = vm.runInContext('cursorClusters', context)(f.data, f.offset, f.stride, f.width, f.height);
  assert.deepEqual(JSON.parse(JSON.stringify(fromSource)), find(f));
});
