// Shared helpers for every page.
const csrfMeta = document.querySelector('meta[name=csrf]');
window.CSRF = csrfMeta ? csrfMeta.content : '';

// Calls the API, attaches the CSRF header, unwraps {success, data, message}, throws Error(message) on failure.
async function api(path, {method = 'GET', body, headers = {}} = {}) {
  const options = {method, headers: {'Content-Type': 'application/json', 'X-CSRF-Token': window.CSRF, ...headers}};
  if (body !== undefined) options.body = JSON.stringify(body);
  const res = await fetch(path, options);
  let payload = null;
  try { payload = await res.json(); } catch (_) { /* non-JSON response */ }
  if (res.status === 401 && !path.includes('/auth/login')) { window.location = '/login'; }
  if (!res.ok || !payload || payload.success === false) {
    throw new Error((payload && payload.message) || 'Request failed (' + res.status + ')');
  }
  return payload.data;
}

// Builds a DOM element. Children are added as text nodes, so untrusted text can never become HTML.
function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key === 'class') node.className = value;
    else if (key.startsWith('on')) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value);
  }
  for (const child of children.flat()) {
    node.append(child instanceof Node ? child : document.createTextNode(child == null ? '' : child));
  }
  return node;
}

// ---------- UI helpers (toast, modal forms, formatting) ----------
function toast(message, kind = 'info') {
  let box = document.getElementById('toasts');
  if (!box) { box = el('div', {id: 'toasts'}); document.body.append(box); }
  const t = el('div', {class: 'toast ' + kind, role: 'status'}, message);
  box.append(t);
  setTimeout(() => t.remove(), kind === 'error' ? 6000 : 3200);
}

// Opens a modal with the given fields. fields: [{name, label, type: text|textarea|select|number|password|checkbox, options, required, value, hint}]
// Resolves with {name: value} when submitted, or null when cancelled.
function formDialog({title, intro = '', fields = [], submitLabel = 'Save', danger = false}) {
  return new Promise((resolve) => {
    const form = el('form', {});
    const inputs = {};
    for (const f of fields) {
      let input;
      if (f.type === 'textarea') input = el('textarea', {rows: f.rows || 3, maxlength: f.maxlength || 4000});
      else if (f.type === 'select') input = el('select', {}, ...(f.options || []).map(o => el('option', {value: o.value ?? o}, o.label ?? o)));
      else input = el('input', {type: f.type || 'text'});
      if (f.required) input.required = true;
      if (f.minlength) input.minLength = f.minlength;
      if (f.placeholder) input.placeholder = f.placeholder;
      if (f.type === 'checkbox') input.checked = !!f.value; else if (f.value !== undefined) input.value = f.value;
      inputs[f.name] = input;
      form.append(f.type === 'checkbox' ? el('label', {}, input, f.label) : el('label', {}, f.label, input, f.hint ? el('span', {class: 'muted'}, f.hint) : ''));
    }
    const close = (value) => { overlay.remove(); document.removeEventListener('keydown', onKey); resolve(value); };
    const onKey = (e) => { if (e.key === 'Escape') close(null); };
    const cancel = el('button', {type: 'button', class: 'secondary', onclick: () => close(null)}, 'Cancel');
    const submit = el('button', {type: 'submit', class: danger ? 'danger' : ''}, submitLabel);
    form.append(el('div', {class: 'actions'}, cancel, submit));
    form.addEventListener('submit', (e) => {
      e.preventDefault();
      const out = {};
      for (const f of fields) out[f.name] = f.type === 'checkbox' ? inputs[f.name].checked : inputs[f.name].value.trim();
      close(out);
    });
    const overlay = el('div', {class: 'overlay', onclick: (e) => { if (e.target === overlay) close(null); }},
      el('div', {class: 'modal', role: 'dialog', 'aria-modal': 'true'}, el('h2', {}, title), intro ? el('p', {class: 'muted'}, intro) : '', form));
    document.body.append(overlay);
    document.addEventListener('keydown', onKey);
    const first = form.querySelector('input,textarea,select'); if (first) first.focus();
  });
}
const confirmDialog = (title, intro, label = 'Confirm', danger = false) => formDialog({title, intro, submitLabel: label, danger}).then(r => r !== null);

const fmtDate = (s) => (s ? new Date(s).toLocaleString([], {dateStyle: 'medium', timeStyle: 'short'}) : '-');
function ago(s) {
  if (!s) return '-';
  const m = Math.max(0, Math.round((Date.now() - new Date(s).getTime()) / 60000));
  if (m < 1) return 'just now'; if (m < 60) return m + 'm ago';
  if (m < 1440) return Math.round(m / 60) + 'h ago'; return Math.round(m / 1440) + 'd ago';
}
const label = (s) => String(s || '-').replace(/_/g, ' ');
const initials = (name) => String(name || '?').split(/\s+/).map(w => w[0]).slice(0, 2).join('').toUpperCase();
const statusBadge = (s) => el('span', {class: 'badge s-' + s}, label(s));
const prioBadge = (p) => el('span', {class: 'badge ' + (p || '')}, p || '-');

const logoutButton = document.getElementById('logout');
if (logoutButton) {
  logoutButton.addEventListener('click', async () => {
    await api('/api/auth/logout', {method: 'POST'});
    window.location = '/login';
  });
}
