// The landing page /: a MuseScore for this tab. The tab's own instance if it has one that is still
// running (the tab came back to /), else a new one; at the limit, the list of running MuseScores.
// Every way out uses location.replace, so / stays out of the history and Back starts nothing.
//
// One view at a time fills #msw-content: #msw-starting while a MuseScore starts, #msw-limit with the
// list of running MuseScores at the limit, and #msw-error[data-reason] for anything else that stops
// this tab from getting one (data-reason is the API's reason, or no-answer / unexpected-answer).

import {
  INSTANCE_ID, NO_ANSWER, TAB_INSTANCE, element, logDetails, noAnswer, openInstance, reasonOf, request,
  tryAgain, unexpected,
} from './common.js';
import { renderInstanceList } from './instance-list.js';

const LIVE = new Set(['READY', 'ATTACHED', 'DETACHED']);
const status = document.getElementById('msw-status');
const content = document.getElementById('msw-content');

async function open() {
  const own = sessionStorage.getItem(TAB_INSTANCE);
  if (own !== null) {
    if (INSTANCE_ID.test(own)) {
      const known = await request('GET', `/msw/api/instances/${own}`);
      if (known.status === 200 && known.body !== null && LIVE.has(known.body.state)) {
        openInstance(own);
        return;
      }
    }
    sessionStorage.removeItem(TAB_INSTANCE);
  }
  show('msw-starting', new URLSearchParams(location.search).get('reason') === 'duplicate'
    ? 'This tab is a copy of another tab, so it gets a MuseScore of its own. Starting MuseScore…'
    : 'Starting MuseScore…',
  element('p', 'MuseScore opens in this tab as soon as it has started.'));
  const answer = await request('POST', '/msw/api/instances');
  const reason = reasonOf(answer);
  if (answer.status === 201) {
    openInstance(answer.body.id);
  } else if (answer.status === 503 && reason === 'limit') {
    offerList(show('msw-limit', `All ${answer.body.limit} MuseScores that can run at a time are in use.`),
      answer.body.instances,
      'Reconnect to one that is not open in any tab, or close one you no longer need, then try again.');
  } else if (answer.status === 503 && reason === 'memory') {
    const text = 'There is not enough memory for another MuseScore: '
      + `${answer.body.available_mb} MiB free, ${answer.body.required_mb} MiB needed.`;
    const listed = await request('GET', '/msw/api/instances');
    if (listed.status !== 200) {
      failed(`${text} ${unexpected(listed)}`, reason);
      return;
    }
    offerList(failed(text, reason, { withRetry: false }), listed.body.instances,
      'Close a MuseScore you no longer need, then try again.');
  } else if (answer.status === 503 && reason === 'shutting-down') {
    failed('MuseScore Web is shutting down. Try again once it is back.', reason);
  } else if ((answer.status === 500 || answer.status === 409) && answer.body !== null) {
    failed(answer.body.description, reason, { log: answer.body.detail });
  } else {
    failed(unexpected(answer), reason);
  }
}

// Make `id` the view, with `text` as the page's status line.
function show(id, text, ...children) {
  status.textContent = text;
  const view = element('section');
  view.id = id;
  view.append(...children);
  content.replaceChildren(view);
  return view;
}

// The error view; without `withRetry`, the caller adds what the view offers.
function failed(text, reason, { log = '', withRetry = true } = {}) {
  const view = show('msw-error', text, ...(log === '' ? [] : [logDetails(log)]));
  view.dataset.reason = reason;
  if (withRetry) {
    view.append(tryAgain());
  }
  return view;
}

// The running MuseScores in `view`, to reconnect to or close, and Try again.
function offerList(view, instances, advice) {
  const list = element('div');
  const reload = async () => {
    let listed;
    try {
      listed = await request('GET', '/msw/api/instances');
    } catch (error) {
      failed(noAnswer(error), NO_ANSWER);
      return;
    }
    if (listed.status !== 200) {
      failed(unexpected(listed), reasonOf(listed));
      return;
    }
    renderInstanceList(list, listed.body.instances, reload);
  };
  renderInstanceList(list, instances, reload);
  view.append(element('p', advice), element('p', 'Closing a MuseScore loses the changes made since its last '
    + 'autosave; saved scores stay in the scores folder.'), list, tryAgain());
}

open().catch((error) => failed(noAnswer(error), NO_ANSWER));
