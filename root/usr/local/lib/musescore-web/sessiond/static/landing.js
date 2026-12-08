// The landing page /: a MuseScore for this tab. The tab's own instance if it has one that is still
// running (the tab came back to /), else a new one; at the limit, the list of running MuseScores.
// Every way out uses location.replace, so / stays out of the history and Back starts nothing.

import {
  INSTANCE_ID, TAB_INSTANCE, button, element, logDetails, openInstance, request, unexpected,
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
      if (known.status === 200 && LIVE.has(known.body.state)) {
        openInstance(own);
        return;
      }
    }
    sessionStorage.removeItem(TAB_INSTANCE);
  }
  status.textContent = new URLSearchParams(location.search).get('reason') === 'duplicate'
    ? 'This tab is a copy of another tab, so it gets a MuseScore of its own. Starting MuseScore…'
    : 'Starting MuseScore…';
  const answer = await request('POST', '/msw/api/instances');
  const reason = answer.body === null ? null : answer.body.reason;
  if (answer.status === 201) {
    openInstance(answer.body.id);
  } else if (answer.status === 503 && reason === 'limit') {
    status.textContent = `All ${answer.body.limit} MuseScores that can run at a time are in use.`;
    offerList(answer.body.instances,
      'Reconnect to one that is not open in any tab, or close one you no longer need, then try again.');
  } else if (answer.status === 503 && reason === 'memory') {
    status.textContent = 'There is not enough memory for another MuseScore: '
      + `${answer.body.available_mb} MiB free, ${answer.body.required_mb} MiB needed.`;
    const listed = await request('GET', '/msw/api/instances');
    if (listed.status !== 200) {
      failed(unexpected(listed));
      return;
    }
    offerList(listed.body.instances, 'Close a MuseScore you no longer need, then try again.');
  } else if (answer.status === 503 && reason === 'shutting-down') {
    failed('MuseScore Web is shutting down. Try again once it is back.');
  } else if ((answer.status === 500 || answer.status === 409) && answer.body !== null) {
    failed(answer.body.description, answer.body.detail);
  } else {
    failed(unexpected(answer));
  }
}

function offerList(instances, advice) {
  const list = element('div');
  const reload = async () => {
    let listed;
    try {
      listed = await request('GET', '/msw/api/instances');
    } catch (error) {
      failed(noAnswer(error));
      return;
    }
    if (listed.status !== 200) {
      failed(unexpected(listed));
      return;
    }
    renderInstanceList(list, listed.body.instances, reload);
  };
  renderInstanceList(list, instances, reload);
  content.replaceChildren(element('p', advice), element('p', 'Closing a MuseScore loses the changes made since '
    + 'its last autosave; saved scores stay in the scores folder.'), list, tryAgain());
}

function failed(text, log = '') {
  status.textContent = text;
  content.replaceChildren(...(log === '' ? [] : [logDetails(log)]), tryAgain());
}

function tryAgain() {
  const actions = element('p', '', 'msw-actions');
  actions.append(button('Try again', () => location.replace('/'), true));
  return actions;
}

function noAnswer(error) {
  return `The session manager did not answer (${error.message}).`;
}

open().catch((error) => failed(noAnswer(error)));
