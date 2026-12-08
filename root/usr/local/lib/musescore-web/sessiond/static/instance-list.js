// The list of running MuseScores, on the landing page at the limit and on /msw/instances.

import {
  button, element, formatTime, namesOf, noAnswer, openInstance, request, unexpected,
} from './common.js';

const STATE_WORDS = {
  STARTING: 'Starting',
  READY: 'Started, not opened in a tab yet',
  ATTACHED: 'Open in a tab',
  DETACHED: 'Not open in any tab',
  STOPPING: 'Closing',
};

const CLOSE_WARNING = 'Close this MuseScore? Changes made since its last autosave are lost. '
  + 'Saved scores stay in the scores folder.';

// Show `instances` (from GET /msw/api/instances) in `container`, as #msw-instance-list. Spares, which
// no tab has asked for yet, are left out. `reload` is called once a Close has been accepted.
export function renderInstanceList(container, instances, reload) {
  const shown = instances.filter((instance) => !instance.spare);
  const list = element('ul', '', 'msw-list');
  list.id = 'msw-instance-list';
  list.append(...shown.map((instance) => row(instance, reload)));
  container.replaceChildren(...(shown.length === 0 ? [element('p', 'No MuseScore is running.')] : []), list);
}

function row(instance, reload) {
  const item = element('li', '', 'msw-instance');
  item.dataset.instanceId = instance.id;
  item.dataset.state = instance.state;
  const state = instance.state === 'ATTACHED' && instance.pages > 1
    ? `Open in ${instance.pages} tabs`
    : STATE_WORDS[instance.state] || instance.state;
  item.append(
    element('p', state, 'msw-state'),
    element('p', `Last open in a tab: ${formatTime(instance.last_attached_at)}. `
      + `Started: ${formatTime(instance.created_at)}.`, 'msw-meta'),
    scores(instance),
  );
  if (instance.shared_scores.length > 0) {
    const shared = element('p', 'Also open in another MuseScore: ', 'msw-warning');
    shared.append(namesOf(instance.shared_scores));
    item.append(shared);
  }
  for (const problem of instance.problems) {
    item.append(element('p', problem, 'msw-problem'));
  }
  const message = element('p', '', 'msw-problem');
  message.hidden = true;
  const actions = element('p', '', 'msw-actions');
  if (instance.state === 'DETACHED') {
    actions.append(button('Reconnect', () => openInstance(instance.id), { action: 'reconnect', primary: true }));
  }
  if (instance.state !== 'STOPPING') {
    actions.append(button('Close', () => close(instance.id, message, reload), { action: 'close' }));
  }
  item.append(actions, message);
  return item;
}

function scores(instance) {
  const paragraph = element('p');
  if (instance.open_scores.length > 0) {
    paragraph.append('Open scores: ', namesOf(instance.open_scores));
    if (instance.new_score_open) {
      paragraph.append(', and an unsaved new score');
    }
  } else {
    paragraph.textContent = instance.new_score_open ? 'Open: an unsaved new score' : 'No score open';
  }
  paragraph.append('.');
  return paragraph;
}

async function close(id, message, reload) {
  if (!window.confirm(CLOSE_WARNING)) {
    return;
  }
  let answer;
  try {
    answer = await request('DELETE', `/msw/api/instances/${id}`);
  } catch (error) {
    show(message, `Closing failed. ${noAnswer(error)}`);
    return;
  }
  // 404 and 409: it has ended already, which the list then shows
  if (answer.status === 202 || answer.status === 404 || answer.status === 409) {
    reload();
    return;
  }
  show(message, `Closing failed. ${unexpected(answer)}`);
}

function show(message, text) {
  message.textContent = text;
  message.hidden = false;
}
