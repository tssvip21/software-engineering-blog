/** Same-origin, cookie-authenticated data client for PetNote UI v1. */
export class PetnoteApiError extends Error {
  constructor(status, detail) {
    super(detail.message);
    this.name = 'PetnoteApiError';
    this.status = status;
    this.code = detail.code;
    this.fields = detail.fields || {};
  }
}

const base = '/api/v1/';

export function createPetnoteClient() {
  let discovery;
  let csrf;

  async function read(path, options = {}) {
    const url = new URL(path, globalThis.location.origin);
    if (url.origin !== globalThis.location.origin || !url.pathname.startsWith(base)) {
      throw new TypeError('펫노트 API 주소를 사용해 주세요.');
    }
    const response = await fetch(url, {
      ...options, credentials: 'same-origin', redirect: 'error', cache: 'no-store',
      headers: {Accept: 'application/json', ...options.headers},
    });
    const body = await response.json().catch(() => null);
    if (body?.api_version !== 1 || !(response.ok ? 'data' in body : body.error?.code)) {
      throw new PetnoteApiError(response.status, {code: 'invalid_response', message: '서버 응답을 확인할 수 없어요.'});
    }
    if (!response.ok) throw new PetnoteApiError(response.status, body.error);
    return body.data;
  }

  async function href(name, parameters = {}, query = {}) {
    discovery ||= read(base).catch(error => { discovery = undefined; throw error; });
    const index = await discovery;
    const route = index.routes.find(item => item.name === name);
    if (!route) throw new TypeError('등록된 API 경로 이름을 사용해 주세요.');
    let path = index.base + route.template;
    for (const field of route.parameters) {
      const value = parameters[field.name];
      if (typeof value !== 'string' || !value || value === '.' || value === '..' || /[/\\?#]/.test(value)) {
        throw new TypeError('주소 항목을 확인해 주세요: ' + field.name);
      }
      path = path.replace('{' + field.name + '}', encodeURIComponent(value));
    }
    const search = new URLSearchParams();
    for (const [key, value] of Object.entries(query)) {
      for (const item of Array.isArray(value) ? value : [value]) {
        if (item != null) search.append(key, String(item));
      }
    }
    return path + (search.size ? '?' + search.toString() : '');
  }

  async function session() {
    const data = await read(base + 'session/');
    csrf = data.csrf_token;
    return data;
  }

  async function post(path, value, {signal} = {}) {
    // Serialize once so a CSRF refresh cannot change the operation or its request token.
    const body = JSON.stringify(value);
    if (!csrf) await session();
    const send = () => read(path, {method: 'POST', body, signal,
      headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf}});
    try {
      return await send();
    } catch (error) {
      if (error.status !== 403 || error.code !== 'csrf_failed') throw error;
      await session();
      return send();
    }
  }

  return {href, session, get: (path, {signal} = {}) => read(path, {signal}), post};
}
