// MuseScore Web tab guard for the Selkies client page /s/<id>/.
//
// Where it runs: the image build inserts <script src="msw-guard.js"></script> into the built Selkies
// 2.3.0 client's index.html immediately after <meta charset="utf-8">. A classic synchronous script
// there runs before every other script of the page (the page's own scripts after it are module
// scripts, which are deferred), so the accessors below are in place before selkies-core.js and the
// dashboard look for the properties they define.
//
// One browser tab, one instance: the tab that holds the Web Lock "msw-instance-<id>" owns the
// instance, and only that tab lets the Selkies client connect. Web Locks are per origin and shared by
// every tab of a browser; a tab's locks go when its page unloads. So:
//   - a reload takes the lock back (the guard retries for about 3 s while the old page lets go);
//   - a duplicated tab, or the address copied into another tab of the same browser, finds the lock
//     held, forgets the copied Selkies tab id and goes to /?reason=duplicate for an instance of its
//     own, without ever connecting (a connection would take the display from the first tab);
//   - another browser or device has locks of its own: it connects and takes the instance over, and
//     this page says so (#msw-taken-over).
//
// How the client is held back, with the hooks Selkies 2.3.0 documents for host pages:
//   - selkies-core.js assigns window.selkiesCoreInitialize, and whoever starts the client calls it:
//     the dashboard, which polls for the function every 10 ms and gives up after 10 s, or the core
//     itself on load when window.__SELKIES_DEFER_INITIALIZATION is not set (the stock page sets it;
//     the guard leaves it alone and works either way). The guard defines that property with an
//     accessor: the setter keeps the function the core assigns, and the getter hands out, as soon as
//     there is one, a stand-in that starts the client only once this tab holds the lock (at once if
//     it does already, else when it gets it, and never in a tab that loses). The dashboard finds a
//     function straight away, so the time the lock takes never runs into its 10 s limit.
//   - window.selkiesTransport is the client's page-side handle on its session socket, assigned on
//     every (re)connection. The guard defines it with an accessor that adds a message listener to
//     each socket: Selkies sends "KILL a new primary client connected ..." to the page whose display
//     another page took (crates/selkies/src/ws/handler.rs, kill_superseded).
//
// While it owns the instance the guard asks the session manager about it every 5 s: an instance
// that has ended (or that the manager no longer knows) replaces the page with the "ended" page, and
// scores that another instance has open too are named in a banner (#msw-shared-banner).
//
// Whether this tab owns its instance is published for the page's other scripts (midi-bridge.js) and
// the release tests on <html data-msw-instance>: absent until the guard decides, then "owned", or
// "taken-over" once another device took the instance; each change also fires an
// "msw-instance-change" event on window.
//
// The guard defines no global of its own.
(function () {
  'use strict';

  const INSTANCE_PATH = /^\/s\/([0-9a-f]{32})\//;
  const LOCK_RETRY_MS = 200;
  const LOCK_PATIENCE_MS = 3000;
  const POLL_MS = 5000;
  const KILL = 'KILL ';
  const TAKEOVER = 'KILL a new primary client connected';
  const TOPMOST = '2147483647';
  // The Selkies input core leaves events alone under an element with this class.
  const NATIVE_INPUT = 'allow-native-input';

  let owner = false;
  let core;
  const held = []; // calls made before this tab held the lock: [this, arguments]
  function initialize(...args) {
    if (owner) {
      return core.apply(this, args);
    }
    held.push([this, args]);
    return undefined;
  }
  Object.defineProperty(window, 'selkiesCoreInitialize', {
    configurable: true,
    enumerable: true,
    get() { return typeof core === 'function' ? initialize : core; },
    set(value) { core = value; },
  });

  let transport = null;
  const watched = new WeakSet();
  Object.defineProperty(window, 'selkiesTransport', {
    configurable: true,
    enumerable: true,
    get() { return transport; },
    set(value) {
      transport = value;
      if (value === null || value === undefined || watched.has(value)) {
        return;
      }
      watched.add(value);
      if (typeof value.addEventListener === 'function') {
        value.addEventListener('message', onSocketMessage);
      } else {
        console.error('msw-guard: the session socket handle has no addEventListener; '
          + 'a takeover by another device will not be shown');
      }
    },
  });

  const match = INSTANCE_PATH.exec(location.pathname);
  if (match === null) {
    fail(`this address (${location.pathname}) does not name a MuseScore.`);
    return;
  }
  const id = match[1];
  if (!navigator.locks) {
    fail('this browser cannot tell its tabs apart (it has no Web Locks API), so opening MuseScore here '
      + 'could disconnect another tab. Use a current Chrome, Edge, Firefox or Safari.');
    return;
  }

  let leaving = false;
  let pollTimer = null;
  let banner = null;
  let dismissedShared = '';
  let takenOver = null;

  const lockStarted = Date.now();
  takeLock();

  function takeLock() {
    navigator.locks.request(`msw-instance-${id}`, { ifAvailable: true }, (lock) => {
      if (lock === null) {
        if (Date.now() - lockStarted < LOCK_PATIENCE_MS) {
          setTimeout(takeLock, LOCK_RETRY_MS);
        } else {
          duplicate();
        }
        return undefined;
      }
      own();
      return new Promise(() => {}); // held for as long as the page lives
    }).catch((error) => fail(`the tab lock cannot be taken (${error}).`));
  }

  function publish(state) {
    document.documentElement.dataset.mswInstance = state;
    window.dispatchEvent(new Event('msw-instance-change'));
  }

  function own() {
    sessionStorage.setItem('msw_instance', id);
    owner = true;
    publish('owned');
    poll();
    // each in a task of its own, not in the lock's callback: an error thrown there would end the
    // callback, and with it the lock
    for (const [self, args] of held.splice(0)) {
      setTimeout(() => core.apply(self, args), 0);
    }
  }

  function duplicate() {
    sessionStorage.removeItem('selkies_tab_id');
    sessionStorage.removeItem('msw_instance');
    leave('/?reason=duplicate');
  }

  function leave(address) {
    leaving = true;
    location.replace(address);
  }

  function poll() {
    clearTimeout(pollTimer);
    fetch(`/msw/api/instances/${id}`, {
      cache: 'no-store',
      credentials: 'same-origin',
      headers: { Accept: 'application/json' },
    }).then(async (response) => {
      if (response.status === 404) {
        leave(`/msw/ended/${id}`); // the manager does not know it: it ended before a restart
        return;
      }
      if (!response.ok) {
        console.warn(`msw-guard: GET /msw/api/instances/${id} answered HTTP ${response.status}`);
        return;
      }
      const instance = await response.json();
      if (instance.state === 'ENDED') {
        leave(`/msw/ended/${id}`);
        return;
      }
      showShared(Array.isArray(instance.shared_scores) ? instance.shared_scores : []);
    }).catch((error) => {
      console.warn(`msw-guard: asking the session manager about this MuseScore failed: ${error}`);
    }).finally(() => {
      if (!leaving) {
        pollTimer = setTimeout(poll, POLL_MS);
      }
    });
  }

  function onSocketMessage(event) {
    if (typeof event.data !== 'string' || !event.data.startsWith(KILL)) {
      return;
    }
    if (event.data.startsWith(TAKEOVER)) {
      showTakenOver();
    } else {
      poll(); // disconnected for another reason: the instance may have ended
    }
  }

  function showShared(paths) {
    if (paths.length === 0) {
      dismissedShared = '';
      removeBanner();
      return;
    }
    const key = paths.slice().sort().join('\n');
    if (key === dismissedShared) {
      return;
    }
    const names = paths.map((path) => path.slice(path.lastIndexOf('/') + 1)).join(', ');
    const text = paths.length === 1
      ? `This score is also open in another tab: ${names}. Saving in both overwrites one tab's changes.`
      : `These scores are also open in another tab: ${names}. Saving in both overwrites one tab's changes.`;
    if (banner === null) {
      banner = box('div', {
        position: 'fixed', top: '12px', left: '50%', transform: 'translateX(-50%)',
        maxWidth: 'min(720px, calc(100vw - 24px))', display: 'flex', gap: '12px', alignItems: 'flex-start',
        padding: '10px 14px', borderRadius: '6px', background: '#fff4ce', color: '#3b2f00',
        border: '1px solid #c19c00', boxShadow: '0 2px 8px rgba(0, 0, 0, 0.3)',
      });
      banner.id = 'msw-shared-banner';
      banner.setAttribute('role', 'status');
      banner.append(box('span', { flex: '1' }), button('Dismiss', null));
      const shown = banner;
      whenBody(() => document.body.append(shown));
    }
    banner.firstChild.textContent = text;
    // dismissing hides these scores until the set of shared scores changes
    banner.lastChild.onclick = () => {
      dismissedShared = key;
      removeBanner();
    };
  }

  function removeBanner() {
    if (banner !== null) {
      banner.remove();
      banner = null;
    }
  }

  function showTakenOver() {
    if (takenOver !== null) {
      return;
    }
    publish('taken-over');
    takenOver = overlay('msw-taken-over', 'This MuseScore was opened in another tab or device.',
      'Reconnect here to take it back; the other one is then disconnected.', [
        button('Reconnect here', () => location.reload()),
        button('Open a new MuseScore', () => {
          sessionStorage.removeItem('selkies_tab_id');
          sessionStorage.removeItem('msw_instance');
          leave('/');
        }),
      ]);
  }

  function fail(reason) {
    console.error(`msw-guard: ${reason}`);
    whenBody(() => overlay('msw-guard-error', 'MuseScore cannot open in this tab.', `The reason: ${reason}`, [
      button('Open a new MuseScore', () => location.replace('/')),
    ]));
  }

  function overlay(elementId, title, detail, buttons) {
    const backdrop = box('div', {
      position: 'fixed', inset: '0', display: 'flex', alignItems: 'center', justifyContent: 'center',
      background: 'rgba(0, 0, 0, 0.6)',
    });
    backdrop.id = elementId;
    const dialog = box('div', {
      maxWidth: 'min(520px, calc(100vw - 32px))', padding: '20px 24px', borderRadius: '8px',
      background: '#ffffff', color: '#1b1b1b', boxShadow: '0 4px 16px rgba(0, 0, 0, 0.4)',
    });
    dialog.setAttribute('role', 'alertdialog');
    dialog.setAttribute('aria-modal', 'true');
    const heading = box('p', { margin: '0 0 8px', fontSize: '18px', fontWeight: '600' });
    heading.textContent = title;
    const explanation = box('p', { margin: '0 0 16px' });
    explanation.textContent = detail;
    const actions = box('div', { display: 'flex', gap: '8px', flexWrap: 'wrap' });
    actions.append(...buttons);
    dialog.append(heading, explanation, actions);
    backdrop.append(dialog);
    document.body.append(backdrop);
    buttons[0].focus();
    return backdrop;
  }

  // An element of the guard's own: styled through the CSSOM, and outside the client's input handling.
  function box(tag, style) {
    const element = document.createElement(tag);
    element.classList.add(NATIVE_INPUT);
    Object.assign(element.style, {
      zIndex: TOPMOST, font: '15px/1.4 system-ui, sans-serif', boxSizing: 'border-box',
    }, style);
    return element;
  }

  function button(label, onClick) {
    const element = box('button', {
      padding: '6px 14px', borderRadius: '4px', border: '1px solid #5c5c5c', background: '#f3f3f3',
      color: '#1b1b1b', cursor: 'pointer', flex: 'none',
    });
    element.type = 'button';
    element.textContent = label;
    element.onclick = onClick;
    return element;
  }

  function whenBody(work) {
    if (document.body !== null) {
      work();
    } else {
      document.addEventListener('DOMContentLoaded', work, { once: true });
    }
  }
})();
