/* Same-origin API helpers for the AI islands. Mirrors app.js error shapes. */
'use strict';

export class ApiError extends Error {
  constructor(message, status, code) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
  }
}

/* Same as app.js relUrl(): the API paths callers pass are absolute ("/v1/..."),
   but requests must be relative to the document, so the AI islands work both at
   "/" and behind a prefix (BASE_PATH, e.g. https://host/polarbear/). */
function relUrl(path) {
  const value = String(path || '');
  return value.indexOf('/v1/') === 0 ? value.slice(1) : value;
}

function buildUrl(path, params) {
  if (!params) return path;
  const search = new URLSearchParams();
  Object.keys(params).forEach((key) => {
    const value = params[key];
    if (value !== undefined && value !== null && value !== '') search.set(key, String(value));
  });
  const query = search.toString();
  return query ? `${path}?${query}` : path;
}

async function parseError(res) {
  let message = `请求失败（HTTP ${res.status}）`;
  try {
    const body = await res.json();
    const payload = body && (body.error || body.detail || body);
    if (payload && payload.message) message = String(payload.message);
  } catch (err) { /* non-JSON error body */ }
  return message;
}

async function request(method, path, body) {
  const init = { method, headers: { Accept: 'application/json' }, cache: 'no-store' };
  if (body !== undefined) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body);
  }
  let res;
  try {
    res = await fetch(relUrl(path), init);
  } catch (err) {
    throw new ApiError('无法连接到服务器，请检查网络或服务是否在运行。', 0, 'NETWORK');
  }
  if (!res.ok) throw new ApiError(await parseError(res), res.status, 'HTTP_ERROR');
  if (res.status === 204) return null;
  return res.json();
}

export const apiGet = (path, params) => request('GET', buildUrl(path, params));
export const apiPost = (path, body) => request('POST', path, body);
export const apiPut = (path, body) => request('PUT', path, body);
export const apiDelete = (path, body) => request('DELETE', path, body);
