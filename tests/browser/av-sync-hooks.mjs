// Instrumentation for av-sync.mjs, which installs it in the page before the
// Selkies client runs: BrowserContext.addInitScript(installAvSyncHooks,
// source of cursorClusters in av-sync-frame.mjs). Playwright sends the function
// as source text, so it uses nothing from outside itself. Everything is
// recorded on the page's clock, performance.now(), in window.__av:
//
//   decoded   the playback cursor in every decoded video frame, found by a
//             worker: {ts, decodedAt, w, h, clusters: [{x0, x1, top, bottom,
//             run}], more, queued} in frame pixels, where queued is how many
//             frames were waiting before it; {ts, skipped: true} when the
//             worker's backlog was full and the frame was dropped unanalysed;
//             or {ts, error}
//   analyser  {backlog: the most frames the worker holds, formats: every
//             format of decoded frame, [{key, format, colorSpace, coded,
//             visible, display, firstTs, frames}] where key is the rest as
//             JSON, in the order they first came (the client's decoder may
//             start at another size than the stream's)}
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
export function installAvSyncHooks(cursorClustersSource) {
  if (window.top !== window || window.__av) return;
  // the frames the analyser holds at most: half a second at 60 fps, 6.4 MB each at 1600 x 1000
  const BACKLOG = 30;
  const av = (window.__av = {
    decoded: [], shown: [], contexts: [], errors: [], analyser: { backlog: BACKLOG, formats: [] },
  });
  const blobUrl = (source) => URL.createObjectURL(new Blob([source], { type: 'text/javascript' }));

  // ---- video: find the playback cursor in every decoded frame -----------------
  // The worker converts each frame as it arrives, into a buffer of its own, and gives the frame
  // back at once, so the decoder never waits for the analysis. Frames are analysed in decoding
  // order (cursorClusters); one is dropped only when BACKLOG frames are already waiting, so a
  // frame that takes longer than its interval does not cost the next one.
  const ANALYSER = `${cursorClustersSource}
    const BACKLOG = ${BACKLOG};
    const RGBX = { format: 'RGBX' };
    const queue = []; // {ts, decodedAt, w, h, queued, buffer, offset, stride, ready, error}
    const spare = []; // buffers of analysed frames, for the next ones
    let scheduled = false;
    function schedule() {
      if (!scheduled && queue.length && queue[0].ready) {
        scheduled = true;
        setTimeout(drain, 0);
      }
    }
    // one frame per turn, so that new frames are taken in between
    function drain() {
      scheduled = false;
      const item = queue.shift();
      if (item.error) {
        postMessage({ ts: item.ts, error: item.error });
      } else {
        try {
          const { clusters, more } = cursorClusters(item.buffer, item.offset, item.stride, item.w, item.h);
          postMessage({ ts: item.ts, decodedAt: item.decodedAt, w: item.w, h: item.h, clusters, more, queued: item.queued });
        } catch (e) {
          postMessage({ ts: item.ts, error: String(e) });
        }
      }
      if (item.buffer) spare.push(item.buffer);
      schedule();
    }
    onmessage = ({ data: { frame, ts, decodedAt } }) => {
      if (queue.length >= BACKLOG) {
        frame.close();
        postMessage({ ts, skipped: true });
        return;
      }
      const rect = frame.visibleRect;
      const item = { ts, decodedAt, w: rect.width, h: rect.height, queued: queue.length, buffer: null,
        offset: 0, stride: 0, ready: false, error: null };
      queue.push(item);
      let copied;
      try {
        const size = frame.allocationSize(RGBX);
        let buffer = spare.pop();
        if (!buffer || buffer.byteLength < size) buffer = new Uint8Array(size);
        item.buffer = buffer;
        copied = frame.copyTo(buffer, RGBX);
      } catch (e) {
        copied = Promise.reject(e);
      }
      copied.then(([plane]) => {
        item.offset = plane.offset;
        item.stride = plane.stride;
      }, (e) => {
        item.error = String(e);
      }).finally(() => {
        frame.close();
        item.ready = true;
        schedule();
      });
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
            const rect = frame.visibleRect;
            const format = { format: frame.format, colorSpace: frame.colorSpace.toJSON(),
              coded: [frame.codedWidth, frame.codedHeight], visible: [rect.x, rect.y, rect.width, rect.height],
              display: [frame.displayWidth, frame.displayHeight] };
            const key = JSON.stringify(format);
            const known = av.analyser.formats.find((f) => f.key === key);
            if (known) known.frames += 1;
            else av.analyser.formats.push({ key, ...format, firstTs: frame.timestamp, frames: 1 });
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
}
