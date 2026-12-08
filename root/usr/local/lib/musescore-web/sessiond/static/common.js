// Shared by the session manager's pages: its API, and elements built from text only (nothing the
// API returns ever becomes markup).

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

// What an answer that was not the expected one says, for the page.
export function unexpected(answer) {
  const reason = answer.body && typeof answer.body.reason === 'string' ? ` (${answer.body.reason})` : '';
  return `The session manager answered HTTP ${answer.status}${reason}.`;
}

export function element(tag, text = '', className = '') {
  const node = document.createElement(tag);
  node.textContent = text;
  if (className !== '') {
    node.className = className;
  }
  return node;
}

export function button(label, onClick, primary = false) {
  const node = element('button', label, primary ? 'msw-primary' : '');
  node.type = 'button';
  node.addEventListener('click', onClick);
  return node;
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
