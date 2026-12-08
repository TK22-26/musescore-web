// Shared by the session manager's pages: its API, and elements built from text only (nothing the
// API returns ever becomes markup).
//
// Scripts that drive the pages (the release's browser checks) find them by these markers: the views
// #msw-starting, #msw-limit and #msw-error[data-reason]; #msw-instance-list with an element
// [data-instance-id][data-state] per instance; #msw-ended[data-instance-id][data-reason]; and buttons
// by their data-action (reconnect, close, retry).

export const INSTANCE_ID = /^[0-9a-f]{32}$/;
// this tab's instance, in sessionStorage; msw-guard.js keeps it too
export const TAB_INSTANCE = 'msw_instance';

// {status, body} of an API request; body is null when the answer is not JSON. A request that gets
// no answer at all rejects.
export async function request(method, path) {
  const response = await fetch(path, {
    method,
    cache: 'no-store',
    credentials: 'same-origin',
    headers: { Accept: 'application/json' },
  });
  const type = response.headers.get('Content-Type') || '';
  const body = type.startsWith('application/json') ? await response.json() : null;
  return { status: response.status, body };
}

// The data-reason of an error view when the session manager did not answer at all.
export const NO_ANSWER = 'no-answer';

// The reason an answer gives, or for one without a reason, that it was not the expected answer.
export function reasonOf(answer) {
  return answer.body !== null && typeof answer.body.reason === 'string' ? answer.body.reason : 'unexpected-answer';
}

// What an answer that was not the expected one says, for the page.
export function unexpected(answer) {
  return `The session manager answered HTTP ${answer.status} (${reasonOf(answer)}).`;
}

export function noAnswer(error) {
  return `The session manager did not answer (${error.message}).`;
}

export function element(tag, text = '', className = '') {
  const node = document.createElement(tag);
  node.textContent = text;
  if (className !== '') {
    node.className = className;
  }
  return node;
}

// A button; `action` becomes its data-action, `primary` marks the one to press.
export function button(label, onClick, { action, primary = false }) {
  const node = element('button', label, primary ? 'msw-primary' : '');
  node.type = 'button';
  node.dataset.action = action;
  node.addEventListener('click', onClick);
  return node;
}

// The Try again button: back to / for a new attempt.
export function tryAgain() {
  const actions = element('p', '', 'msw-actions');
  actions.append(button('Try again', () => location.replace('/'), { action: 'retry', primary: true }));
  return actions;
}

export function basename(path) {
  return path.slice(path.lastIndexOf('/') + 1);
}

export function formatTime(iso) {
  return iso === null ? 'never' : new Date(iso).toLocaleString();
}

// A list of paths shown by name, the full paths in its tooltip.
export function namesOf(paths) {
  const node = element('span', paths.map(basename).join(', '));
  node.title = paths.join('\n');
  return node;
}

// The last lines of an instance's log, folded away.
export function logDetails(lines) {
  const details = element('details');
  details.append(element('summary', 'Last lines of its log'), element('pre', lines));
  return details;
}

// Go to an instance in this tab; replace() keeps the page that led there out of the history.
export function openInstance(id) {
  sessionStorage.setItem(TAB_INSTANCE, id);
  location.replace(`/s/${id}/`);
}

export function openNew() {
  sessionStorage.removeItem(TAB_INSTANCE);
  location.replace('/');
}
