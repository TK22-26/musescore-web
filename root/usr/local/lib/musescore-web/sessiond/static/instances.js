// /msw/instances: the running MuseScores, to reconnect to or close.

import { openNew, request, unexpected } from './common.js';
import { renderInstanceList } from './instance-list.js';

const status = document.getElementById('msw-status');
const content = document.getElementById('msw-content');

async function load() {
  let answer;
  try {
    answer = await request('GET', '/msw/api/instances');
  } catch (error) {
    status.textContent = `The session manager did not answer (${error.message}).`;
    return;
  }
  if (answer.status !== 200) {
    status.textContent = unexpected(answer);
    return;
  }
  status.textContent = `At most ${answer.body.limit} MuseScores can run at a time.`;
  renderInstanceList(content, answer.body.instances, load);
}

document.getElementById('msw-refresh').addEventListener('click', load);
document.getElementById('msw-new').addEventListener('click', openNew);
load();
