/* Per-card list of today's records on the module board, with cancel (delete) for each record. */
(() => {
  'use strict';
  const opened = new Set();
  const pending = new WeakMap();
  const csrf = () => document.querySelector('#flow-csrf7 [name=csrfmiddlewaretoken]')?.value || document.querySelector('[name=csrfmiddlewaretoken]')?.value || '';
  const root = () => document.querySelector('[data-today-records]');
  const panelFor = key => document.querySelector(`[data-today-log-panel="${CSS.escape(key)}"]`);
  const toggleFor = key => document.querySelector(`[data-today-log="${CSS.escape(key)}"]`);

  function timeLabels(timeZone) {
    try {
      const clock = new Intl.DateTimeFormat('ko-KR', {hour: '2-digit', minute: '2-digit', hourCycle: 'h23', timeZone});
      return iso => clock.format(new Date(iso));
    } catch (_) { return iso => iso.slice(11, 16); }
  }
  function message(panel, text) {
    panel.replaceChildren();
    const p = document.createElement('p');
    p.className = 'today-log-empty';
    p.textContent = text;
    panel.append(p);
  }
  const uncertainDelete = '삭제 결과를 확인하지 못했어요. 오늘 기록을 다시 열어 확인해 주세요.';
  async function request(url, options = {}) {
    const fallback = options.method === 'POST' ? uncertainDelete :
      '오늘 기록을 불러오지 못했어요. 연결을 확인하고 목록을 다시 열어 주세요.';
    let response, body;
    try {
      response = await fetch(url, {credentials: 'same-origin', cache: 'no-store', ...options,
        headers: {Accept: 'application/json', ...(options.headers || {})}});
      body = await response.json();
    } catch {
      throw new Error(fallback);
    }
    if (!response.ok || !body || typeof body !== 'object' || !('data' in body)) {
      const reason = response.status >= 400 && response.status < 500 && body?.error?.message;
      const error = new Error(reason || fallback);
      error.code = body?.error?.code;
      throw error;
    }
    return {data: body.data, zone: response.headers.get('X-Petnote-Zone')};
  }
  async function load(key, canRetry = true) {
    const board = root(), panel = panelFor(key);
    if (!board || !panel || panel.hidden) return;
    pending.get(panel)?.abort();
    const controller = new AbortController();
    pending.set(panel, controller);
    message(panel, '불러오는 중…');
    const query = new URLSearchParams({module: key, start: 'today', end: 'today', limit: '100'});
    const aliases = toggleFor(key)?.dataset.todayAliases;
    if (aliases) for (const alias of aliases.split(',')) query.append('module', alias);
    const records = [], ids = new Set(), cursors = new Set();
    let timeZone = board.dataset.timezone;
    try {
      while (true) {
        const {data: page, zone} = await request(board.dataset.recordsApi + '?' + query, {signal: controller.signal});
        if (zone) timeZone = zone;
        if (!panel.isConnected || controller.signal.aborted) return;
        if (!Array.isArray(page?.records)) throw new Error('기록 목록을 확인하지 못했어요. 다시 시도해 주세요.');
        for (const record of page.records) {
          if (!record?.id || !Number.isFinite(Date.parse(record.occurred_at))) {
            throw new Error('기록 시각을 확인하지 못했어요. 다시 시도해 주세요.');
          }
          if (ids.has(record.id)) throw new Error('조회 중에 기록이 바뀌었어요. 목록을 다시 열어 주세요.');
          ids.add(record.id);
          records.push(record);
        }
        if (!page.next_cursor) break;
        if (!page.records.length || cursors.has(page.next_cursor)) throw new Error('다음 기록을 불러오지 못했어요. 다시 시도해 주세요.');
        cursors.add(page.next_cursor);
        query.set('cursor', page.next_cursor);
      }
    } catch (error) {
      if (!panel.isConnected || controller.signal.aborted) return;
      // Discard old pages and retry one read, never a delete.
      if (canRetry && records.length && ['invalid_cursor', 'list_changed'].includes(error.code)) {
        return load(key, false);
      }
      message(panel, error.message);
      return;
    } finally {
      if (pending.get(panel) === controller) pending.delete(panel);
    }
    if (!records.length) { message(panel, '오늘 남긴 기록이 없어요.'); return; }
    const list = document.createElement('ul');
    list.className = 'today-log-list';
    const timeLabel = timeLabels(timeZone);
    // The API orders by timestamp, creation time and id, newest first.
    // Reversing preserves ties and sub-millisecond precision across pages.
    records.reverse();
    for (const record of records) {
      const item = document.createElement('li');
      const time = document.createElement('time');
      time.dateTime = record.occurred_at;
      time.textContent = timeLabel(record.occurred_at);
      const text = document.createElement('span');
      text.className = 'today-log-text';
      text.textContent = record.summary || record.module_label;
      if (record.status === 'active') text.textContent += ' · 진행 중';
      item.append(time, text);
      if (record.can_edit) {
        const remove = document.createElement('button');
        remove.type = 'button';
        remove.className = 'today-log-delete';
        remove.textContent = '삭제';
        remove.dataset.todayLogDelete = record.url;
        remove.dataset.recordId = String(record.id);
        remove.dataset.version = String(record.version);
        remove.dataset.label = `${time.textContent} ${text.textContent}`;
        remove.setAttribute('aria-label', `${time.textContent} ${text.textContent} 기록 삭제`);
        item.append(remove);
      }
      list.append(item);
    }
    panel.replaceChildren(list);
  }
  function setOpen(key, open) {
    const panel = panelFor(key), toggle = toggleFor(key);
    if (!panel || !toggle) return;
    panel.hidden = !open;
    toggle.setAttribute('aria-expanded', String(open));
    toggle.classList.toggle('is-open', open);
    if (open) {
      opened.add(key);
      load(key);
    } else {
      opened.delete(key);
      pending.get(panel)?.abort();
    }
  }
  async function remove(button) {
    if (!confirm(`${button.dataset.label} 기록을 삭제할까요?`)) return;
    const key = button.closest('[data-today-log-panel]')?.dataset.todayLogPanel;
    button.disabled = true;
    let deleted = false;
    try {
      const version = Number(button.dataset.version);
      const {data} = await request(button.dataset.todayLogDelete + 'cancel/', {method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf()},
        body: JSON.stringify({request_token: crypto.randomUUID(), version, reason: '오늘 기록 목록에서 삭제'})});
      const record = data?.record;
      if (record?.cancelled !== true || record.id !== button.dataset.recordId ||
          record.url !== button.dataset.todayLogDelete || record.version !== version + 1) {
        throw new Error(uncertainDelete);
      }
      deleted = true;
      window.TailyUI?.announce('기록을 삭제했어요.');
      if (window.TailyUI?.refresh) await window.TailyUI.refresh(); else if (key) load(key);
    } catch (error) {
      button.disabled = deleted;
      const text = deleted ? '기록은 삭제했지만 화면을 새로 불러오지 못했어요. 새로고침해 주세요.' : error.message;
      window.TailyUI?.announce(text, {error: true});
      if (key) load(key);
    }
  }
  document.addEventListener('click', event => {
    const toggle = event.target.closest('[data-today-log]');
    if (toggle) { setOpen(toggle.dataset.todayLog, toggle.getAttribute('aria-expanded') !== 'true'); return; }
    const button = event.target.closest('[data-today-log-delete]');
    if (button) remove(button);
  });
  // Keep a list left open across midnight aligned with the room, not the device.
  document.addEventListener('taily:room-clock', ({detail: {day, zone}}) => {
    const board = root();
    if (!board || (board.dataset.today === day && board.dataset.timezone === zone)) return;
    board.dataset.today = day;
    board.dataset.timezone = zone;
    for (const key of opened) load(key);
  });
  // The board is re-rendered after any record change; keep open lists open and fresh.
  document.addEventListener('taily:refresh', () => { for (const key of [...opened]) { if (panelFor(key)) setOpen(key, true); else opened.delete(key); } });
})();
