//Shared helpers for every page.
const csrfMeta = document.querySelector('meta[name=csrf]');
window.CSRF = csrfMeta ? csrfMeta.content : '';

// Calls the API, attaches the CSRF header, unwraps {success, data, message}, throws Error(message) on failure.//
async function api(path, { method = 'GET', body, headers = {} } = {}) {
    const options = { method, headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': window.CSRF, ...headers } };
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

const logoutButton = document.getElementById('logout');
if (logoutButton) {
    logoutButton.addEventListener('click', async () => {
        await api('/api/auth/logout', { method: 'POST' });
        window.location = '/login';
    });
}
