// MuseScore Web MIDI bridge for the Selkies client page /s/<id>/: plays the user's MIDI keyboard into
// the tab's MuseScore.
//
// Where it runs: the image build inserts <script src="midi-bridge.js"></script> right after the tab
// guard's script (msw-guard.js) in the built Selkies client's index.html.
//
// The path of a key press: Web MIDI in this page, then one binary WebSocket message per MIDI message
// to the session manager at /msw/api/instances/<id>/midi (sessiond/midi.py), which passes it on to the
// instance's userspace ALSA sequencer (seqd, src/seqemu). MuseScore sees one input device there,
// "Browser MIDI", and connects to it by itself. MuseScore takes notes from it in note input mode (N),
// as from any MIDI keyboard.
//
// What is sent: MIDI 1.0 channel messages only (note on and off, key and channel pressure, control and
// program change, pitch bend), one per WebSocket message, which is what seqd takes. System messages
// (SysEx, clock, active sensing) are left out: MuseScore does not use them. Pitch bend and pressure
// arrive from some keyboards a thousand times a second, faster than MuseScore reads events, so each of
// those streams sends its latest value at most every COALESCE_MS; anything else first flushes them, so
// the order MuseScore sees is the order they were played in.
//
// When it sends: while this tab owns its instance (the guard's <html data-msw-instance="owned">), the
// page is visible, and the browser has given MIDI access. A hidden tab, or one another device took
// over, closes its socket; seqd then releases the notes and the sustain pedal this page held. Every
// tab of a browser receives a keyboard's MIDI, so visibility is what keeps a background tab's
// MuseScore from playing along.
//
// Asking for access: the browser asks the user once per site (Chrome and Edge show a prompt; Firefox
// installs a site permission add-on). The bridge asks only when the user presses "Connect MIDI
// keyboard", and connects without asking when access was given before. Browsers without Web MIDI
// (Safari) show nothing.
//
// The bridge's state is on <html data-msw-midi>: "off" (not asked), "blocked" (access refused),
// "waiting" (not sending: hidden, not owned, or connecting), "connected", or "unavailable" (no Web
// MIDI). It defines no global of its own.
(function () {
  'use strict';

  const INSTANCE_PATH = /^\/s\/([0-9a-f]{32})\//;
  const COALESCE_MS = 20;
  const RECONNECT_MS = [500, 1000, 2000, 5000, 10000];
  const EXPANDED_MS = 6000;
  const TOPMOST = '2147483647';
  // The Selkies input core leaves events alone under an element with this class.
  const NATIVE_INPUT = 'allow-native-input';

  const match = INSTANCE_PATH.exec(location.pathname);
  if (match === null) {
    return; // the guard says why this page cannot be used
  }
  const id = match[1];
  if (typeof navigator.requestMIDIAccess !== 'function' || !window.isSecureContext) {
    setState('unavailable');
    return;
  }

  let access = null;        // the MIDIAccess once given
  let socket = null;        // the WebSocket while one is open or opening
  let reconnects = 0;       // failed attempts since the last open socket
  let reconnectTimer = null;
  let lastClose = '';       // why the last socket closed, for the chip's tooltip
  const pending = new Map(); // coalesced stream -> its latest message
  let flushTimer = null;
  const attached = new WeakSet();
  let chip = null;
  let collapseTimer = null;

  whenBody(() => {
    chip = makeChip();
    document.body.append(chip);
    render();
  });
  window.addEventListener('msw-instance-change', update);
  document.addEventListener('visibilitychange', update);
  window.addEventListener('pagehide', () => closeSocket('the page was left'));
  askedBefore().then((granted) => {
    if (granted) {
      requestAccess();
    }
  });

  // Access to MIDI devices

  async function askedBefore() {
    if (!navigator.permissions || typeof navigator.permissions.query !== 'function') {
      return false;
    }
    try {
      const status = await navigator.permissions.query({ name: 'midi' });
      if (status.state === 'denied') {
        setState('blocked');
      }
      return status.state === 'granted';
    } catch (error) {
      return false; // the browser does not answer for MIDI: ask when the user wants it
    }
  }

  function requestAccess() {
    navigator.requestMIDIAccess({ sysex: false }).then((given) => {
      access = given;
      access.addEventListener('statechange', attachInputs);
      attachInputs();
      update();
      expand();
    }, (error) => {
      console.warn(`midi-bridge: MIDI access was refused (${error && error.name}: ${error && error.message})`);
      access = null;
      setState('blocked');
      expand();
    });
  }

  function attachInputs() {
    for (const input of access.inputs.values()) {
      if (!attached.has(input)) {
        attached.add(input);
        input.addEventListener('midimessage', onMessage);
      }
    }
    render();
  }

  function inputNames() {
    if (access === null) {
      return [];
    }
    return Array.from(access.inputs.values())
      .filter((input) => input.state !== 'disconnected')
      .map((input) => input.name || 'an unnamed MIDI device');
  }

  // Messages

  function onMessage(event) {
    const data = event.data;
    if (!sending() || !data || data.length === 0) {
      return;
    }
    const status = data[0];
    if (status < 0x80 || status >= 0xf0) {
      return; // running status never reaches a page; system messages are not for MuseScore
    }
    const kind = status & 0xf0;
    const length = kind === 0xc0 || kind === 0xd0 ? 2 : 3;
    if (data.length !== length || Array.prototype.some.call(data.subarray(1), (byte) => byte >= 0x80)) {
      console.warn(`midi-bridge: left out a malformed MIDI message ${hex(data)}`);
      return;
    }
    const message = data.slice();
    if (kind === 0xe0 || kind === 0xd0) {
      coalesce(status, message);
    } else if (kind === 0xa0) {
      coalesce((status << 8) | message[1], message);
    } else {
      flush();
      send(message);
    }
  }

  function coalesce(stream, message) {
    pending.set(stream, message);
    if (flushTimer === null) {
      flushTimer = setTimeout(flush, COALESCE_MS);
    }
  }

  function flush() {
    clearTimeout(flushTimer);
    flushTimer = null;
    for (const message of pending.values()) {
      send(message);
    }
    pending.clear();
  }

  function send(message) {
    if (socket !== null && socket.readyState === WebSocket.OPEN) {
      socket.send(message);
    }
  }

  // The socket

  function sending() {
    return access !== null && document.documentElement.dataset.mswInstance === 'owned'
      && document.visibilityState === 'visible';
  }

  function update() {
    if (sending()) {
      if (socket === null && reconnectTimer === null) {
        openSocket();
      }
    } else {
      closeSocket(document.visibilityState === 'visible' ? 'this tab does not own its MuseScore'
        : 'the tab is hidden');
    }
    render();
  }

  function openSocket() {
    const opened = new WebSocket(`wss://${location.host}/msw/api/instances/${id}/midi`);
    opened.binaryType = 'arraybuffer';
    socket = opened;
    opened.addEventListener('open', () => {
      reconnects = 0;
      lastClose = '';
      render();
    });
    opened.addEventListener('close', (event) => {
      if (socket !== opened) {
        return; // closed by closeSocket, which has moved on
      }
      socket = null;
      pending.clear();
      lastClose = event.reason || `the connection closed (code ${event.code})`;
      if (event.code === 1003 || event.code === 1008 || event.code === 1009) {
        console.error(`midi-bridge: the session manager refused this page's MIDI: ${lastClose}`);
      }
      scheduleReconnect();
      render();
    });
    render();
  }

  function scheduleReconnect() {
    if (!sending() || reconnectTimer !== null) {
      return;
    }
    const delay = RECONNECT_MS[Math.min(reconnects, RECONNECT_MS.length - 1)];
    reconnects += 1;
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null;
      update();
    }, delay);
  }

  function closeSocket(reason) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
    clearTimeout(flushTimer);
    flushTimer = null;
    pending.clear();
    if (socket !== null) {
      const closing = socket;
      socket = null;
      lastClose = reason;
      closing.close(1000, reason);
    }
  }

  // The chip: one small control at the bottom centre, over MuseScore's status bar

  function setState(state) {
    document.documentElement.dataset.mswMidi = state;
  }

  function render() {
    let state;
    if (access === null) {
      state = document.documentElement.dataset.mswMidi === 'blocked' ? 'blocked' : 'off';
    } else {
      state = socket !== null && socket.readyState === WebSocket.OPEN ? 'connected' : 'waiting';
    }
    setState(state);
    if (chip === null) {
      return;
    }
    const names = inputNames();
    let label;
    let detail;
    if (state === 'off') {
      label = 'Connect MIDI keyboard';
      detail = 'Play a MIDI keyboard on this computer into MuseScore. The browser asks for access once.';
    } else if (state === 'blocked') {
      label = 'MIDI blocked';
      detail = 'The browser refused access to MIDI devices. Allow MIDI for this site in the browser\'s '
        + 'site settings, then press here.';
    } else if (state === 'connected') {
      label = names.length === 0 ? 'MIDI: no keyboard found' : `MIDI: ${names.join(', ')}`;
      detail = names.length === 0 ? 'Connect a MIDI keyboard; press here to look again.'
        : 'In note input mode (N), notes you play are entered. Press here to look for keyboards again.';
    } else {
      label = 'MIDI: not connected';
      detail = lastClose === '' ? 'Connecting…' : `Not sending: ${lastClose}.`;
    }
    chip.title = detail;
    chip.setAttribute('aria-label', `${label}. ${detail}`);
    chip.firstChild.style.background = state === 'connected' && names.length > 0 ? '#2e9d4f'
      : state === 'blocked' ? '#c4314b' : '#8a8a8a';
    chip.lastChild.textContent = label;
  }

  function makeChip() {
    const element = document.createElement('button');
    element.type = 'button';
    element.id = 'msw-midi';
    element.classList.add(NATIVE_INPUT);
    Object.assign(element.style, {
      position: 'fixed', bottom: '2px', left: '50%', transform: 'translateX(-50%)', zIndex: TOPMOST,
      display: 'flex', alignItems: 'center', gap: '6px', maxWidth: 'min(420px, calc(100vw - 24px))',
      padding: '2px 10px', borderRadius: '11px', border: '1px solid #5c5c5c', background: '#f3f3f3',
      color: '#1b1b1b', font: '12px/1.4 system-ui, sans-serif', cursor: 'pointer', opacity: '0.85',
      boxSizing: 'border-box', whiteSpace: 'nowrap', overflow: 'hidden',
    });
    const light = document.createElement('span');
    Object.assign(light.style, { width: '8px', height: '8px', borderRadius: '50%', flex: 'none' });
    const text = document.createElement('span');
    Object.assign(text.style, { overflow: 'hidden', textOverflow: 'ellipsis' });
    element.append(light, text);
    // asks for access, or with access asks again: Firefox lists keyboards plugged in later only then
    element.addEventListener('click', requestAccess);
    element.addEventListener('mouseenter', expand);
    element.addEventListener('focus', expand);
    expand();
    return element;
  }

  // Shown in full for a few seconds after a change or on hover, then just its light.
  function expand() {
    if (chip === null) {
      return;
    }
    chip.lastChild.style.display = '';
    clearTimeout(collapseTimer);
    collapseTimer = setTimeout(() => {
      if (chip.matches(':hover') || document.activeElement === chip) {
        expand();
        return;
      }
      chip.lastChild.style.display = 'none';
    }, EXPANDED_MS);
  }

  function hex(data) {
    return Array.from(data, (byte) => byte.toString(16).padStart(2, '0')).join(' ');
  }

  function whenBody(work) {
    if (document.body !== null) {
      work();
    } else {
      document.addEventListener('DOMContentLoaded', work, { once: true });
    }
  }
})();
