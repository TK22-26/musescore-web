// The "ended" page: why an instance ended, and what was kept of it. Shown at /msw/ended/<id>, and
// at /s/<id>/ itself when nginx finds the instance's Selkies socket gone.

import {
  button, element, logDetails, noAnswer, openInstance, openNew, request, unexpected,
} from './common.js';

const ADDRESS = /^\/(?:msw\/ended\/([0-9a-f]{32})$|s\/([0-9a-f]{32})\/)/;
const page = document.getElementById('msw-ended');
const status = document.getElementById('msw-status');
const content = document.getElementById('msw-content');

async function explain(id) {
  let answer;
  try {
    answer = await request('GET', `/msw/api/instances/${id}`);
  } catch (error) {
    failed(noAnswer(error));
    return;
  }
  if (answer.status === 404) {
    page.dataset.reason = 'unknown';
    status.textContent = 'MuseScore Web no longer knows this MuseScore: it ended before MuseScore Web was '
      + 'last restarted, or a long time ago.';
    return;
  }
  if (answer.status !== 200) {
    failed(unexpected(answer));
    return;
  }
  const instance = answer.body;
  if (instance.state !== 'ENDED') {
    status.textContent = 'This MuseScore is still running.';
    const actions = element('p', '', 'msw-actions');
    actions.append(button('Go back to it', () => openInstance(id), { action: 'reconnect', primary: true }));
    content.replaceChildren(actions);
    return;
  }
  page.dataset.reason = instance.reason;
  status.textContent = instance.description;
  const parts = [];
  if (instance.rescued.length > 0) {
    parts.push(element('h2', 'Unsaved new scores were kept'),
      element('p', 'MuseScore had a new score that was never saved. Its last autosave is now in:'),
      list(instance.rescued));
  }
  if (instance.problems.length > 0 || instance.unknown_entries.length > 0 || instance.kept_data_dir !== null) {
    parts.push(element('h2', 'Something needs a look'),
      element('p', 'Ending this MuseScore did not go cleanly. Tell whoever runs MuseScore Web:'));
    const notes = [...instance.problems];
    if (instance.unknown_entries.length > 0) {
      notes.push(`Files MuseScore Web does not know were left in place: ${instance.unknown_entries.join(', ')}`);
    }
    if (instance.kept_data_dir !== null) {
      notes.push(`Its data was kept in ${instance.kept_data_dir}`);
    }
    parts.push(list(notes, 'msw-problem'));
  }
  if (instance.log.length > 0) {
    parts.push(logDetails(instance.log.join('\n')));
  }
  content.replaceChildren(...parts);
}

function list(lines, className = '') {
  const node = element('ul', '', className);
  node.append(...lines.map((line) => element('li', line)));
  return node;
}

function failed(text) {
  status.textContent = text;
  const actions = element('p', '', 'msw-actions');
  actions.append(button('Try again', () => location.reload(), { action: 'retry' }));
  content.replaceChildren(actions);
}

document.getElementById('msw-new').addEventListener('click', openNew);
const match = ADDRESS.exec(location.pathname);
if (match === null) {
  status.textContent = `This address (${location.pathname}) does not name a MuseScore.`;
} else {
  const id = match[1] || match[2];
  page.dataset.instanceId = id;
  explain(id);
}
