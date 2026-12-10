// Installed into the page with addInitScript by midi-check.mjs: a MIDI keyboard the test plays.
//
// Web MIDI is replaced by a stand-in with one input, "Smoke Test Keyboard", the way a page sees a
// keyboard plugged into the computer: navigator.requestMIDIAccess resolves to a MIDIAccess whose
// input fires "midimessage" events, and the "midi" permission reads as not yet asked, so the page
// asks only when its control is pressed. The test plays through window.__mswTestKeyboard.
(() => {
  'use strict';

  const input = new EventTarget();
  Object.assign(input, {
    id: 'smoke-keyboard', name: 'Smoke Test Keyboard', manufacturer: 'musescore-web', version: '1',
    type: 'input', state: 'connected', connection: 'open',
  });
  const access = new EventTarget();
  Object.assign(access, { inputs: new Map([[input.id, input]]), outputs: new Map(), sysexEnabled: false });
  const requests = [];

  Object.defineProperty(Navigator.prototype, 'requestMIDIAccess', {
    configurable: true,
    writable: true,
    value(options) {
      requests.push(options === undefined ? null : { ...options });
      return Promise.resolve(access);
    },
  });

  const query = Permissions.prototype.query;
  Object.defineProperty(Permissions.prototype, 'query', {
    configurable: true,
    writable: true,
    value(descriptor) {
      if (descriptor && descriptor.name === 'midi') {
        const status = new EventTarget();
        Object.assign(status, { name: 'midi', state: requests.length > 0 ? 'granted' : 'prompt', onchange: null });
        return Promise.resolve(status);
      }
      return query.call(this, descriptor);
    },
  });

  window.__mswTestKeyboard = {
    requests,
    play(bytes) {
      const event = new Event('midimessage');
      Object.defineProperty(event, 'data', { value: new Uint8Array(bytes) });
      input.dispatchEvent(event);
    },
  };
})();
