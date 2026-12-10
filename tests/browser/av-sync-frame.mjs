// The playback cursor in one decoded video frame, for the analyser worker of
// av-sync-hooks.mjs.
//
// MuseScore draws its playback cursor as a rectangle in the voice 1 colour,
// #0065BF, at alpha 178: 0.4 spatium wide, from 3 spatium above the system to
// 6 spatium below it (MuseScore 4.7.8, notationconfiguration.cpp
// playbackCursorColor and playbackcursor.cpp). Over the white page that is
// about rgb(77, 146, 206) as Chrome shows it; staff lines and notes cut
// through it.
//
// The frame arrives as the browser converts it for display (VideoFrame.copyTo
// with format RGBX, colour-managed to sRGB) and is read in boxes of 2 x 4
// pixels: half the width, a quarter of the height. A box is cursor-blue when
// its mean colour has b > 170, b - r > 60 and b - g > 25. Every box column's
// longest vertical run of cursor-blue boxes is measured; columns with a run of
// at least MIN_RUN boxes, no more than two columns apart, form a cluster.
// Clusters are returned in frame pixels: {x0, x1, top, bottom, run}, at most
// MAX_CLUSTERS of them, with more: true when there were more.
//
// data: the RGBX pixels; offset and stride: where the first row starts and how
// far apart rows are, in bytes; width and height: the frame's in pixels. A last
// odd column, and rows past the last whole box, are not read.
//
// The worker runs this function from its source text, so it uses nothing from
// outside itself.
export function cursorClusters(data, offset, stride, width, height) {
  const MIN_RUN = 4;
  const MAX_CLUSTERS = 8;
  const w = width >> 1;
  const h = height >> 2;
  const s1 = stride;
  const s2 = 2 * stride;
  const s3 = 3 * stride;
  // per box column: the current run, the longest run and where it starts
  const run = new Int32Array(w);
  const best = new Int32Array(w);
  const bestTop = new Int32Array(w);
  for (let y = 0; y < h; y++) {
    let i = offset + 4 * y * stride;
    for (let x = 0; x < w; x++, i += 8) {
      // the box's sums over its 8 pixels: a mean b > 170 is a sum B > 1360, b - r > 60 is
      // B - R > 480, b - g > 25 is B - G > 200
      const B = data[i + 2] + data[i + 6] + data[i + s1 + 2] + data[i + s1 + 6]
        + data[i + s2 + 2] + data[i + s2 + 6] + data[i + s3 + 2] + data[i + s3 + 6];
      let blue = false;
      if (B > 1360) {
        const R = data[i] + data[i + 4] + data[i + s1] + data[i + s1 + 4]
          + data[i + s2] + data[i + s2 + 4] + data[i + s3] + data[i + s3 + 4];
        const G = data[i + 1] + data[i + 5] + data[i + s1 + 1] + data[i + s1 + 5]
          + data[i + s2 + 1] + data[i + s2 + 5] + data[i + s3 + 1] + data[i + s3 + 5];
        blue = B - R > 480 && B - G > 200;
      }
      if (blue) {
        run[x] += 1;
        if (run[x] > best[x]) {
          best[x] = run[x];
          bestTop[x] = y - run[x] + 1;
        }
      } else {
        run[x] = 0;
      }
    }
  }
  const clusters = [];
  let current = null;
  for (let x = 0; x < w; x++) {
    if (best[x] < MIN_RUN) continue;
    if (current && x - current.x1 <= 2) {
      current.x1 = x;
      current.top = Math.min(current.top, bestTop[x]);
      current.bottom = Math.max(current.bottom, bestTop[x] + best[x]);
      current.run = Math.max(current.run, best[x]);
    } else {
      current = { x0: x, x1: x, top: bestTop[x], bottom: bestTop[x] + best[x], run: best[x] };
      clusters.push(current);
    }
  }
  return {
    clusters: clusters.slice(0, MAX_CLUSTERS).map((c) => ({
      x0: c.x0 * 2, x1: c.x1 * 2 + 1, top: c.top * 4, bottom: c.bottom * 4, run: c.run * 4,
    })),
    more: clusters.length > MAX_CLUSTERS,
  };
}
