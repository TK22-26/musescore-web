// Instrumentation for av-sync.mjs. Playwright injects it into the page before
// the Selkies client runs (BrowserContext.addInitScript). Everything is
// recorded on the page's clock, performance.now(), in window.__av:
//
//   decoded   the playback cursor in every decoded video frame, found by a
//             worker: {ts, decodedAt, w, h, clusters: [{x0, x1, top, bottom,
//             run}]} in frame pixels, or {ts, skipped: true} when the worker
//             fell behind and dropped the frame unanalysed
//   shown     every frame the <video> element presents
//             (requestVideoFrameCallback): {ts, expected, n, dropped}
//   contexts  per AudioContext the page creates: {sampleRate, onsets: [{frame,
//             peak}], stamps: [[contextTime, performanceTime]], latency:
//             [[now, baseLatency, outputLatency, state]]}. Onsets come from an
//             AudioWorklet probe on the input of the audio destination, so
//             they are sample-accurate in the context's frames; stamps map
//             context time to page time (getOutputTimestamp)
//
// The hooks change nothing the client sees: the probe's output is muted, and
// decoded frames are cloned before the client gets them.
(() => {
  if (window.top !== window || window.__av) return;
  const av = (window.__av = { decoded: [], shown: [], contexts: [], errors: [] });
  const blobUrl = (source) => URL.createObjectURL(new Blob([source], { type: 'text/javascript' }));

  // ---- video: find the playback cursor in every decoded frame -----------------
  // MuseScore's playback cursor is a tall, thin, translucent blue bar over the
  // score. Frames are scaled to half width and a quarter height (area
  // averaged), then every column's longest vertical run of cursor-blue pixels
  // is measured. Columns with a run of at least MIN_RUN rows form clusters.
  const ANALYSER = `
    const MIN_RUN = 4;
    const MAX_CLUSTERS = 8;
    const queue = [];
    let busy = false;
    let canvas = null;
    let ctx = null;
    const isCursorBlue = (r, g, b) => b > 170 && b - r > 60 && b - g > 25;
    function analyse({ frame, ts, decodedAt }) {
      const W = frame.displayWidth;
      const H = frame.displayHeight;
      const w = Math.max(1, Math.round(W / 2));
      const h = Math.max(1, Math.round(H / 4));
      if (!canvas || canvas.width !== w || canvas.height !== h) {
        canvas = new OffscreenCanvas(w, h);
        ctx = canvas.getContext('2d', { willReadFrequently: true });
        ctx.imageSmoothingEnabled = true;
        ctx.imageSmoothingQuality = 'high';
      }
      ctx.drawImage(frame, 0, 0, w, h);
      frame.close();
      const data = ctx.getImageData(0, 0, w, h).data;
      const clusters = [];
      let current = null;
      for (let x = 0; x < w; x++) {
        let best = 0;
        let bestTop = -1;
        let run = 0;
        for (let y = 0; y < h; y++) {
          const i = (y * w + x) * 4;
          if (isCursorBlue(data[i], data[i + 1], data[i + 2])) {
            run += 1;
            if (run > best) { best = run; bestTop = y - run + 1; }
          } else {
            run = 0;
          }
        }
        if (best >= MIN_RUN) {
          if (current && x - current.x1 <= 2) {
            current.x1 = x;
            current.top = Math.min(current.top, bestTop);
            current.bottom = Math.max(current.bottom, bestTop + best);
            current.run = Math.max(current.run, best);
          } else {
            current = { x0: x, x1: x, top: bestTop, bottom: bestTop + best, run: best };
            clusters.push(current);
          }
        }
      }
      const scaled = clusters.slice(0, MAX_CLUSTERS).map((c) => ({
        x0: c.x0 * 2, x1: c.x1 * 2 + 1, top: c.top * 4, bottom: c.bottom * 4, run: c.run * 4,
      }));
      postMessage({ ts, decodedAt, w: W, h: H, clusters: scaled, more: clusters.length > MAX_CLUSTERS });
    }
    function drain() {
      while (queue.length > 1) {
        const old = queue.shift();
        old.frame.close();
        postMessage({ ts: old.ts, skipped: true });
      }
      const item = queue.shift();
      if (item) {
        try { analyse(item); } catch (e) { postMessage({ ts: item.ts, error: String(e) }); }
      }
      if (queue.length) setTimeout(drain, 0); else busy = false;
    }
    onmessage = ({ data }) => {
      queue.push(data);
      if (!busy) { busy = true; setTimeout(drain, 0); }
    };
  `;
  let analyser = null;
  const analyserReady = () => {
    if (!analyser) {
      analyser = new Worker(blobUrl(ANALYSER));
      analyser.onmessage = ({ data }) => {
        if (data.error) av.errors.push(`analyser: ${data.error}`);
        av.decoded.push(data);
      };
    }
    return analyser;
  };
  const NativeVideoDecoder = window.VideoDecoder;
  if (NativeVideoDecoder) {
    window.VideoDecoder = class extends NativeVideoDecoder {
      constructor(init) {
        super({
          ...init,
          output(frame) {
            try {
              const copy = frame.clone();
              analyserReady().postMessage({ frame: copy, ts: frame.timestamp, decodedAt: performance.now() }, [copy]);
            } catch (e) {
              av.errors.push(`clone: ${e}`);
            }
            init.output(frame);
          },
        });
      }
    };
  }
  const watch = (video) => {
    const step = (_now, metadata) => {
      av.shown.push({
        ts: Math.round(metadata.mediaTime * 1e6),
        expected: metadata.expectedDisplayTime,
        n: metadata.presentedFrames,
        dropped: video.getVideoPlaybackQuality().droppedVideoFrames,
      });
      video.requestVideoFrameCallback(step);
    };
    video.requestVideoFrameCallback(step);
  };
  new MutationObserver((_, observer) => {
    const video = document.getElementById('videoStream');
    if (video) {
      observer.disconnect();
      watch(video);
    }
  }).observe(document, { childList: true, subtree: true });

  // ---- audio: note onsets in what the page sends to its output ----------------
  // Armed after 150 ms below -36 dBFS, an onset is the first sample at or above
  // -18 dBFS; then it disarms until the next quiet stretch.
  const PROBE = `
    class OnsetProbe extends AudioWorkletProcessor {
      constructor() {
        super();
        this.quiet = 0;
        this.armed = false;
        this.quietFrames = Math.round(0.150 * sampleRate);
      }
      process(inputs) {
        const channels = inputs[0];
        if (channels.length) {
          for (let i = 0; i < channels[0].length; i++) {
            let a = 0;
            for (const c of channels) a = Math.max(a, Math.abs(c[i]));
            if (a < 0.016) {
              if (++this.quiet >= this.quietFrames) this.armed = true;
            } else {
              this.quiet = 0;
            }
            if (this.armed && a >= 0.125) {
              this.port.postMessage({ frame: currentFrame + i, peak: a });
              this.armed = false;
            }
          }
        }
        return true;
      }
    }
    registerProcessor('av-onset-probe', OnsetProbe);
  `;
  const nativeConnect = AudioNode.prototype.connect;
  const tapped = new WeakMap();  // AudioContext -> {probe, pending}
  AudioNode.prototype.connect = function connect(destination, ...rest) {
    const result = nativeConnect.call(this, destination, ...rest);
    if (destination instanceof AudioDestinationNode) {
      const tap = tapped.get(this.context);
      if (tap) {
        if (tap.probe) nativeConnect.call(this, tap.probe); else tap.pending.add(this);
      }
    }
    return result;
  };
  const NativeAudioContext = window.AudioContext;
  window.AudioContext = class extends NativeAudioContext {
    constructor(options) {
      super(options);
      const record = { sampleRate: this.sampleRate, onsets: [], stamps: [], latency: [], createdAt: performance.now() };
      av.contexts.push(record);
      const tap = { probe: null, pending: new Set() };
      tapped.set(this, tap);
      this.audioWorklet.addModule(blobUrl(PROBE)).then(() => {
        const probe = new AudioWorkletNode(this, 'av-onset-probe', { outputChannelCount: [1] });
        const mute = new GainNode(this, { gain: 0 });
        // connected to the destination through a muted gain, so the graph pulls it
        nativeConnect.call(probe, mute);
        nativeConnect.call(mute, this.destination);
        probe.port.onmessage = ({ data }) => record.onsets.push(data);
        tap.probe = probe;
        for (const node of tap.pending) nativeConnect.call(node, probe);
        tap.pending.clear();
      }).catch((e) => av.errors.push(`probe: ${e}`));
      const timer = setInterval(() => {
        if (this.state === 'closed') {
          clearInterval(timer);
          return;
        }
        const stamp = this.getOutputTimestamp();
        if (stamp.contextTime > 0) record.stamps.push([stamp.contextTime, stamp.performanceTime]);
        record.latency.push([performance.now(), this.baseLatency, this.outputLatency, this.state]);
      }, 10);
    }
  };
})();
