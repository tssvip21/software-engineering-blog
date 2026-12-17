/* Small actions retain one logical request through retries; no external analytics. */
(() => {
  'use strict';
  const body = document.body;
  const endpoint = body.dataset.actionEndpoint7;
  const csrf = () => document.querySelector('#flow-csrf7 [name=csrfmiddlewaretoken]')?.value || document.querySelector('[name=csrfmiddlewaretoken]')?.value || '';
  const pending = new Map(), busy = new Set(), gps = new Map();
  let memberTrigger = null;
  let memberGeneration = 0, memberController = null;
  const token = () => crypto.randomUUID();
  const storagePrefix = 'taily7:' + body.dataset.navigationContext + ':';
  const stored = key => { try { return JSON.parse(sessionStorage.getItem(storagePrefix + key)); } catch (_) { return null; } };
  const persist = (key, value) => { try { value === null ? sessionStorage.removeItem(storagePrefix + key) : sessionStorage.setItem(storagePrefix + key, JSON.stringify(value)); } catch (_) { /* In-memory idempotence remains available. */ } };
  const toast = document.querySelector('#flow-toast7');
  function announce(text, options = {}) {
    if (!toast) return;
    toast.hidden = false; toast.classList.toggle('is-error', Boolean(options.error));
    toast.querySelector('[data-toast-text7]').textContent = text;
    const link = toast.querySelector('[data-toast-link7]');
    link.hidden = !options.url; if (options.url) link.href = options.url;
    const undo = toast.querySelector('[data-toast-undo7]');
    undo.hidden = !options.undo;
    if (options.undo) { undo.dataset.url = options.undo; undo.dataset.version = String(options.version); }
  }
  async function post(url, data, asForm = false) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 20000);
    try {
      const response = await fetch(url, {method: 'POST', credentials: 'same-origin', signal: controller.signal,
        headers: {'X-CSRFToken': csrf(), 'X-Taily-UI': '1', ...(asForm ? {} : {'Content-Type': 'application/json'})},
        body: asForm ? data : JSON.stringify(data)});
      let payload;
      try { payload = await response.json(); } catch (_) { throw new Error('응답을 받지 못했어요. 다시 확인해 주세요.'); }
      if (!response.ok || !payload.ok) { const e = new Error(payload.message || '저장하지 못했어요. 입력을 확인한 뒤 다시 저장해 주세요.'); e.status = response.status; e.data=payload; throw e; }
      return payload;
    } finally { clearTimeout(timer); }
  }
  function feedback(button, text, error = false) {
    const scope = button.closest('.flow-actions,.schedule-item7,.flow-ongoing,[data-notice7]');
    const message = scope?.querySelector('[data-action-feedback7]');
    if (message) { message.hidden = false; message.textContent = text; message.classList.toggle('is-error', error); }
  }
  function actionKey(button) {
    return [endpoint, button.dataset.action7, button.dataset.module, button.dataset.preset || '', button.dataset.activity || '', button.dataset.routineItem || '', button.dataset.date || ''].join(':');
  }
  function markButtons(key, value) {
    document.querySelectorAll('[data-action7]').forEach(button => {
      if (actionKey(button) === key) { button.disabled = value; button.setAttribute('aria-busy', String(value)); }
    });
  }
  function captureBrowse() {
    const details=[...document.querySelectorAll('#main details')].filter(d=>!d.closest('[data-schedule-panel]'));
    return {search: document.querySelector('#workspace-search')?.value,
      filter: document.querySelector('[data-module-browser="workspace"] [data-module-filter][aria-pressed="true"]')?.dataset.moduleFilter,
      custom:document.querySelector('[data-custom-filter]')?.value,
      scroll:window.scrollY,
      agendaOpened:[...document.querySelectorAll('[data-schedule-disclosure][open]')].map(d=>d.dataset.scheduleDisclosure),
      agendaScroll:document.querySelector('.schedule-panel-content')?.scrollTop,
      opened:details.map((d,i)=>d.open?i:null).filter(i=>i!==null)};
  }
  function replaceMain(parsed, previous = captureBrowse()) {
    const next = parsed.querySelector('#main'), current = document.querySelector('#main');
    if (!next || !current) throw new Error('화면을 불러오지 못했어요. 저장된 기록은 기록 목록에서 볼 수 있어요.');
    current.replaceWith(next); document.title = parsed.title;
    if (next.dataset.revision) body.dataset.revision = next.dataset.revision;
    document.dispatchEvent(new Event('taily:refresh'));
    if (previous.filter) document.querySelector('[data-module-browser="workspace"] [data-module-filter="' + CSS.escape(previous.filter) + '"]')?.click();
    if (previous.search !== undefined) { const search = document.querySelector('#workspace-search'); if (search) { search.value = previous.search; search.dispatchEvent(new Event('input', {bubbles:true})); } }
    if(previous.custom!==undefined){const group=document.querySelector('[data-custom-filter]');if(group){group.value=previous.custom;group.dispatchEvent(new Event('change',{bubbles:true}));}}
    if(previous.opened){const details=[...document.querySelectorAll('#main details')].filter(d=>!d.closest('[data-schedule-panel]'));previous.opened.forEach(i=>{if(details[i])details[i].open=true;});}
    if(previous.agendaOpened){document.querySelectorAll('[data-schedule-disclosure]').forEach(d=>{d.open=previous.agendaOpened.includes(d.dataset.scheduleDisclosure);});}
    if(previous.agendaScroll!==undefined){const panel=document.querySelector('.schedule-panel-content');if(panel)panel.scrollTop=previous.agendaScroll;}
    if(previous.scroll!==undefined)requestAnimationFrame(()=>window.scrollTo({top:previous.scroll,behavior:'instant'}));
    return parsed;
  }
  let refreshSequence = 0, appliedSequence = 0;
  async function refreshSurface(stillEligible, signal) {
    const sequence = ++refreshSequence;
    const navigation = window.PetnoteNavigation?.snapshot();
    const url = location.href;
    const response = await fetch(url, {credentials:'same-origin',cache:'no-store',signal});
    if (!response.ok) throw new Error('저장했지만 화면을 새로 불러오지 못했어요. 새로고침해 주세요.');
    const html=await response.text();
    if (url !== location.href || (navigation && !window.PetnoteNavigation.isCurrent(navigation))) return;
    if (sequence < appliedSequence || (stillEligible && !stillEligible())) return;
    const parsed = new DOMParser().parseFromString(html, 'text/html');
    if (parsed.body.dataset.navigationContext !== body.dataset.navigationContext ||
        parsed.body.dataset.roomState !== body.dataset.roomState) {
      document.body.replaceChildren();
      location.reload();
      return;
    }
    const updated=replaceMain(parsed);
    appliedSequence = sequence;
    const sidebar=updated.querySelector('.sidebar-members'),current=document.querySelector('.sidebar-members');
    if(sidebar&&current)current.replaceWith(sidebar);
    for(const selector of ['.workspace-name','.topbar-role','.room-switch>.meta']){
      const source=updated.querySelector(selector),target=document.querySelector(selector);
      if(source&&target)target.textContent=source.textContent;
    }
    const newRooms=updated.querySelector('#room-switch'),oldRooms=document.querySelector('#room-switch');
    if(newRooms&&oldRooms){oldRooms.replaceChildren(...[...newRooms.children].map(x=>x.cloneNode(true)));oldRooms.value=newRooms.value;}
  }
  // Shared UI contract used by in-place forms; does not expose storage or permissions.
  function completedRoutine(result) {
    if(!result.routine_key)return;
    const group=document.querySelector('[data-schedule-disclosure="completed"]');
    if(group)group.open=true;
    const row=[...document.querySelectorAll('[data-schedule-key]')].find(el=>el.dataset.scheduleKey===result.routine_key);
    if(row){row.classList.add('just-completed');row.setAttribute('tabindex','-1');row.focus({preventScroll:true});
      const panel=row.closest('.schedule-panel-content');if(panel){const r=row.getBoundingClientRect(),p=panel.getBoundingClientRect();if(r.bottom>p.bottom||r.top<p.top)panel.scrollTop+=r.top-p.top-12;}}
    announce((result.routine_title||'일정')+' 완료 · 완료한 루틴에서 확인할 수 있어요.',{url:result.url,undo:result.undo_allowed?result.undo_url:null,version:result.version});
  }
  window.TailyUI=Object.freeze({refresh:refreshSurface,announce,completedRoutine});
  const walkRetry = '산책 저장 여부를 다시 확인해 주세요. 확인 전에는 거리를 바꿀 수 없어요.';
  function showWalkRequest(button, request, retry = false) {
    const scope = button.closest('[data-timer-id]');
    const distance = scope?.querySelector('[data-distance7]');
    if (!distance) return;
    const control = scope.querySelector('[data-gps-start7]');
    distance.readOnly = Boolean(request);
    if (control) control.disabled = Boolean(request);
    const gpsStatus = scope.querySelector('[data-gps-status7]');
    if (gpsStatus) gpsStatus.hidden = Boolean(request);
    button.textContent = retry ? '저장 결과 다시 확인' : '끝내고 저장';
    if (!request) return;
    // Retries resend the first snapshot. Do not offer edits that would be discarded.
    distance.value = request.fields?.distance ?? '';
    const id = request.activity_id, state = gps.get(id);
    if (state?.watch != null) {
      navigator.geolocation?.clearWatch(state.watch);
      state.watch = state.tracker = null;
      breakGpsSegment(id, state);
    }
    if (retry) feedback(button, walkRetry, true);
  }
  async function runAction(button) {
    if (!endpoint) return;
    const key = actionKey(button); if (busy.has(key)) return;
    let request = pending.get(key) || stored(key);
    let retryToken;
    if (request?.previousToken) {
      busy.add(key); markButtons(key, true);
      try {
        const previous = await post(endpoint, {check_saved:true, token:request.previousToken,
          operation:button.dataset.action7, module:button.dataset.module});
        if (previous.saved) {
          persist(key,null);
          announce('이전 요청이 이미 처리됐어요. 기록에서 확인할 수 있어요.');
          await refreshSurface();
          return;
        }
        if (!window.confirm('이전 요청의 저장 여부를 확인하지 못했어요. 기록을 확인하려면 취소해 주세요. 지금 표시된 내용으로 다시 요청할까요?')) return;
        retryToken = request.previousToken;
        request = null;
      } catch (_) {
        announce('이전 요청을 확인하지 못했어요. 연결이 돌아오면 다시 눌러 주세요.', {error:true});
        return;
      } finally {busy.delete(key);markButtons(key,false);}
    }
    if (!request) {
      request = {token:retryToken || token(),operation:button.dataset.action7,module:button.dataset.module};
      if (button.dataset.preset) { request.preset_id = button.dataset.preset; if (button.dataset.presetVersion) request.preset_version = Number(button.dataset.presetVersion); }
      else if (['quick', 'start'].includes(request.operation)) request.preset_id = null;
      if (button.dataset.activity) { request.activity_id = button.dataset.activity; request.version = Number(button.dataset.version); }
      if (button.dataset.routineItem) { request.routine_item = button.dataset.routineItem; request.date = button.dataset.date; }
      if (request.operation === 'finish' && request.module === 'walk') {
        const scope = button.closest('.flow-ongoing'), distance = scope?.querySelector('[data-distance7]');
        if (distance && distance.value !== '') request.fields = {distance:distance.value,distance_unit:'km'};
        const state = gps.get(request.activity_id);
        if (state && !state.manuallyEdited) request.gps = {samples:state.samples,gaps:state.gaps,screen_hidden:state.hidden,complete:state.samples>=2 && state.gaps===0 && !state.hidden && state.wholeSession};
      }
      pending.set(key, request); persist(key, request);
    }
    const finishingWalk = request.operation === 'finish' && request.module === 'walk';
    if (finishingWalk) showWalkRequest(button, request);
    busy.add(key); markButtons(key, true); feedback(button, '저장 중…');
    let result;
    try {
      result = await post(endpoint, request);
      pending.delete(key);persist(key,null);
      if (request.operation === 'finish') {
        const id = request.activity_id, state = gps.get(id);
        if (state?.watch != null) navigator.geolocation?.clearWatch(state.watch);
        gps.delete(id); persist('gps:' + id, null);
        manualDistances.delete(id); persist('walk-km:' + id, null);
      }
      announce(result.message,{url:result.url,undo:result.undo_allowed ? result.undo_url : null,version:result.version});
      try { await refreshSurface(); if(result.routine_key){completedRoutine(result);return;} const next=[...document.querySelectorAll('[data-action7]')].find(b=>actionKey(b)===key); if(next)next.focus({preventScroll:true}); else {const h=document.querySelector('#main h1');if(h){h.tabIndex=-1;h.focus({preventScroll:true});}} } catch (e) { announce(e.message,{url:result.url,error:true}); }
    } catch (e) {
      if(e.data?.requires_input&&e.data.form_url){
        pending.delete(key);persist(key,null);
        feedback(button,e.message);
        if(window.TailyInput?.open(e.data.form_url,button))return;
        const message=button.closest('.schedule-item7')?.querySelector('[data-action-feedback7]');
        if(message){const link=document.createElement('a');link.href=e.data.form_url;link.textContent='필요한 내용 입력';link.className='button secondary';message.append(' ',link);}
        return;
      }
      // A response-lost retry retains exactly the same token and body.
      const rejected = [400,403,404,409,422].includes(e.status);
      if (finishingWalk) {
        const current = [...document.querySelectorAll('[data-action7="finish"]')].find(b => actionKey(b) === key);
        showWalkRequest(current || button, rejected ? null : request, !rejected);
        if (!rejected) {
          announce(walkRetry, {error:true});
          return;
        }
      }
      feedback(button,e.name==='AbortError' ? '응답이 늦어지고 있어요. 같은 버튼을 다시 눌러 확인해 주세요.' : e.message,true);
      announce(e.name==='AbortError' ? '응답이 늦어지고 있어요. 다시 눌러도 두 번 저장되지 않아요.' : e.message,{error:true});
      if (rejected) {pending.delete(key);persist(key,null);}
    } finally {busy.delete(key);markButtons(key,false);}
  }
  function haversine(a,b) {
    const radians=x=>x*Math.PI/180, dlat=radians(b.lat-a.lat),dlon=radians(b.lon-a.lon);
    const x=Math.sin(dlat/2)**2+Math.cos(radians(a.lat))*Math.cos(radians(b.lat))*Math.sin(dlon/2)**2;
    return 6371000*2*Math.atan2(Math.sqrt(x),Math.sqrt(Math.max(0,1-x)));
  }
  function gpsDistance(metres) {
    const rounded = Math.round(metres);
    return rounded < 1000 ? rounded + 'm' : (rounded / 1000) + 'km';
  }
  function gpsNotice(id) {
    const state=gps.get(id),scope=document.querySelector('[data-timer-id="'+CSS.escape(id)+'"]');if(!state||!scope)return;
    const node=scope.querySelector('[data-gps-status7]'),input=scope.querySelector('[data-distance7]'),button=scope.querySelector('[data-gps-start7]');
    if(node)node.textContent=(state.error || '산책 거리 '+gpsDistance(state.metres)+' · 위치 '+state.samples+'개') + (state.gaps||state.hidden||!state.wholeSession?' · 일부 구간이 빠졌을 수 있어요.':' · 화면이 켜져 있던 동안 잰 거리예요.');
    if(input&&!input.readOnly&&!state.manuallyEdited&&state.samples>=2)input.value=(state.metres/1000).toFixed(3);
    if(button)button.textContent=state.watch!==null?'GPS 측정 멈추기':'GPS로 거리 재기';
  }
  function saveGpsProgress(id, state) {
    const {metres, samples, gaps, hidden} = state;
    persist('gps:' + id, {metres, samples, gaps, hidden});
  }
  function breakGpsSegment(id, state, reason = '') {
    state.last = null;
    state.gaps++;
    state.error = reason;
    saveGpsProgress(id, state);
    gpsNotice(id);
  }
  // The session key already includes the current membership. Store numeric
  // progress only, never a position or a live geolocation subscription.
  const manualDistances = new Map();
  // Switching memberships clears this tab's old drafts. Give the walker a
  // chance to finish first, including on a page without a running timer.
  function hasWalkDistance() {
    if ([...document.querySelectorAll('[data-distance7]')].some(input => input.value !== '')) return true;
    try {
      return Object.keys(sessionStorage).some(key => {
        if (!key.startsWith(storagePrefix)) return false;
        const draft = key.slice(storagePrefix.length);
        if (draft.startsWith('walk-km:')) return Boolean(stored(draft));
        if (!draft.startsWith('gps:')) return false;
        const manual = stored('walk-km:' + draft.slice(4));
        return manual === null && stored(draft)?.samples >= 2;
      });
    } catch (_) { return false; }
  }
  function cancelPetSwitch(destination) {
    const current = document.querySelector('#room-switch option[selected]')?.value;
    return destination && destination !== current && hasWalkDistance() &&
      !window.confirm('반려동물을 바꾸면 저장하지 않은 산책 거리가 지워져요. 그래도 전환할까요?');
  }
  document.addEventListener('change', event => {
    const menu = event.target;
    if (!menu.matches('#room-switch[data-navigate]') || !cancelPetSwitch(menu.value)) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    menu.value = menu.querySelector('option[selected]')?.value || '';
  }, true);
  document.addEventListener('click', event => {
    if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    const link = event.target.closest('.navigation-spaces a.navigation-link');
    if (!link || link.target === '_blank' || !cancelPetSwitch(link.getAttribute('href'))) return;
    event.preventDefault();
    event.stopImmediatePropagation();
  }, true);
  function gpsState(scope, saved) {
    return {
      metres: saved?.metres || 0, samples: saved?.samples || 0,
      gaps: saved ? saved.gaps + 1 : 0, hidden: Boolean(saved?.hidden),
      last: null, watch: null, foregroundSince: saved ? Date.now() : null, error: '',
      manuallyEdited: manualDistances.has(scope.dataset.timerId) || Boolean(scope.querySelector('[data-distance7]')?.value),
      wholeSession: !saved && Date.now() - Date.parse(scope.dataset.startedAt) < 60000
    };
  }
  function restoreDistance(scope) {
    const id = scope.dataset.timerId, input = scope.querySelector('[data-distance7]');
    if (!id || !input) return;
    if (!manualDistances.has(id)) {
      const amount = stored('walk-km:' + id);
      if (typeof amount === 'string') manualDistances.set(id, amount);
    }
    if (manualDistances.has(id)) input.value = manualDistances.get(id);
    if (!gps.has(id)) {
      const previous = stored('gps:' + id);
      if (previous && Number.isFinite(previous.metres) && Number.isInteger(previous.samples) &&
          Number.isInteger(previous.gaps)) gps.set(id, gpsState(scope, previous));
    }
    const finish = scope.querySelector('[data-action7="finish"]');
    if (finish) {
      const key = actionKey(finish), request = pending.get(key) || stored(key);
      if (request?.operation === 'finish' && request.activity_id === id) {
        showWalkRequest(finish, request, !busy.has(key));
      }
    }
  }
  function startGps(button) {
    const scope=button.closest('[data-timer-id]'),id=scope?.dataset.timerId;if(!id)return;
    if(!navigator.geolocation){announce('이 브라우저는 위치를 잴 수 없어요. 거리를 직접 입력해 주세요.',{error:true});return;}
    let state=gps.get(id);
    if (state && state.watch !== null) {
      navigator.geolocation.clearWatch(state.watch);
      state.watch = null;
      state.tracker = null;
      breakGpsSegment(id, state);
      return;
    }
    if (!state) {
      state = gpsState(scope, null);
      gps.set(id, state);
    }
    const tracker = Symbol();
    state.tracker = tracker;
    const currentWatch = () => gps.get(id) === state && state.tracker === tracker && !document.hidden;
    state.watch=navigator.geolocation.watchPosition(position=>{
      if (!currentWatch()) return;
      const point={lat:position.coords.latitude,lon:position.coords.longitude,at:position.timestamp,accuracy:position.coords.accuracy};
      // A queued or duplicate fix must not move the anchor backwards.
      // Remember the timestamp even when accuracy forces a segment break.
      if (!Number.isFinite(point.at) ||
          (state.foregroundSince !== null && point.at < state.foregroundSince) ||
          (state.latestFix != null && point.at <= state.latestFix)) return;
      state.latestFix = point.at;
      if(!Number.isFinite(point.accuracy)||point.accuracy>50){breakGpsSegment(id,state,'위치가 부정확한 구간은 거리에서 뺐어요.');return;}
      state.error='';state.samples++;
      if(state.last){const dt=(point.at-state.last.at)/1000,distance=haversine(state.last,point);if(dt>0&&dt<=120&&distance/dt<=15)state.metres+=distance;else{state.gaps++;}}
      state.last=point;saveGpsProgress(id,state);gpsNotice(id);
    },error=>{
      if (!currentWatch()) return;
      if (error.code === 1) {
        navigator.geolocation.clearWatch(state.watch);
        state.watch = null;
        state.tracker = null;
      }
      breakGpsSegment(id,state,error.code===1?'위치 권한이 없어요. 거리를 직접 입력해 주세요.':'위치를 받지 못했어요. 시간은 계속 재고 있어요.');
    },{enableHighAccuracy:true,maximumAge:0,timeout:15000});gpsNotice(id);
  }
  let timerNodes = [], timerHandle;
  function syncTimers() {
    clearInterval(timerHandle);
    if (document.hidden) return;
    timerNodes = document.querySelectorAll('[data-timer-id]');
    if (timerNodes.length) {
      timerNodes.forEach(restoreDistance);
      tick();
      timerHandle = setInterval(tick, 1000);
    }
  }
  function tick() {
    timerNodes.forEach(scope=>{
      const start=Date.parse(scope.dataset.startedAt);if(!Number.isFinite(start))return;
      const elapsed=Math.max(0,Math.floor((Date.now()-start)/1000)),minutes=Math.floor(elapsed/60),seconds=elapsed%60;
      const label=scope.querySelector('[data-elapsed7]');if(label)label.textContent=minutes+'분 '+String(seconds).padStart(2,'0')+'초';gpsNotice(scope.dataset.timerId);
    });
  }
  const memberDialog=document.querySelector('#member-dialog7');
  async function openMember(anchor) {
    if(!memberDialog){location.href=anchor.href;return;}
    memberTrigger=anchor;memberDialog.dataset.url=anchor.href;
    const generation=++memberGeneration;memberController?.abort();
    const controller=new AbortController();memberController=controller;
    const timeout=setTimeout(()=>controller.abort(),15000);
    const content=memberDialog.querySelector('[data-member-content7]');content.innerHTML='<h2 id="member-panel-title7">구성원 정보</h2><p role="status">불러오는 중이에요.</p>';
    memberDialog.showModal();body.classList.add('has-member-panel7');memberDialog.querySelector('[data-member-close7]').focus();
    try{const response=await fetch(anchor.href,{credentials:'same-origin',headers:{'X-Taily-Panel':'1'},signal:controller.signal});if(!response.ok)throw new Error('구성원 정보를 불러오지 못했어요.');const html=await response.text();if(generation===memberGeneration&&memberDialog.open){content.innerHTML=html;memberDialog.dataset.initial=memberFormState()||'';delete memberDialog.dataset.dirty;}}
    catch(e){if(generation!==memberGeneration||!memberDialog.open)return;content.innerHTML='';const h=document.createElement('h2');h.id='member-panel-title7';h.textContent='구성원 정보';const p=document.createElement('p');p.setAttribute('role','alert');p.textContent=e.name==='AbortError'?'응답이 늦어지고 있어요. 다시 열어 주세요.':e.message;const retry=document.createElement('a');retry.href=anchor.href;retry.className='button secondary';retry.textContent='전체 화면으로 다시 열기';content.append(h,p,retry);}
    finally{clearTimeout(timeout);if(memberController===controller)memberController=null;}
  }
  function memberFormState(form = memberDialog?.querySelector('[data-member-form7]')) {
    return form?JSON.stringify([...new FormData(form).entries()].sort(([a],[b])=>a.localeCompare(b))):null;
  }
  function mayCloseMember() { return !memberDialog?.dataset.dirty || window.confirm('저장하지 않은 입력이 있어요. 닫을까요?'); }
  memberDialog?.addEventListener('cancel',event=>{if(!mayCloseMember())event.preventDefault();});
  memberDialog?.addEventListener('input',()=>{
    if(memberFormState()===memberDialog.dataset.initial)delete memberDialog.dataset.dirty;
    else memberDialog.dataset.dirty='1';
  });
  memberDialog?.addEventListener('keydown',event=>{
    if(event.key==='Escape'){
      event.preventDefault();event.stopPropagation();
      if(mayCloseMember())memberDialog.close();
      return;
    }
    if(event.key!=='Tab') return;
    const elements=[...memberDialog.querySelectorAll('a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])')]
      .filter(el=>el.getClientRects().length>0&&el.tabIndex>=0);
    if(!elements.length){event.preventDefault();return;}
    const first=elements[0],last=elements[elements.length-1],active=document.activeElement;
    if(event.shiftKey&&(active===first||!memberDialog.contains(active))){event.preventDefault();last.focus();}
    else if(!event.shiftKey&&(active===last||!memberDialog.contains(active))){event.preventDefault();first.focus();}
  });
  memberDialog?.addEventListener('close',()=>{++memberGeneration;memberController?.abort();memberController=null;delete memberDialog.dataset.dirty;body.classList.remove('has-member-panel7');if(memberTrigger?.isConnected)memberTrigger.focus({preventScroll:true});else{const next=[...document.querySelectorAll('[data-member-open7]')].find(a=>a.href===memberDialog.dataset.url);next?.focus({preventScroll:true});}});
  document.addEventListener('visibilitychange', () => {
    syncTimers();
    if (document.hidden) {
      gps.forEach((state, id) => {
        if (state.watch !== null) {
          state.hidden = true;
          breakGpsSegment(id, state);
        }
      });
    } else {
      const resumedAt = Date.now();
      gps.forEach(state => {
        state.foregroundSince = resumedAt;
        state.last = null;
      });
    }
  });
  document.addEventListener('input', e => {
    if (!e.target.matches('[data-distance7]')) return;
    const id = e.target.closest('[data-timer-id]')?.dataset.timerId;
    if (!id) return;
    const state = gps.get(id);
    if (state) state.manuallyEdited = true;
    manualDistances.set(id, e.target.value); // Clearing the field is also an explicit edit.
    persist('walk-km:' + id, e.target.value);
  });
  document.addEventListener('click',async e=>{
    const action=e.target.closest('[data-action7]');if(action){e.preventDefault();runAction(action);return;}
    const gs=e.target.closest('[data-gps-start7]');if(gs){e.preventDefault();startGps(gs);return;}
    const link=e.target.closest('[data-member-open7]');if(link&&!e.ctrlKey&&!e.metaKey){e.preventDefault();openMember(link);return;}
    if(e.target.closest('[data-member-close7]')){if(mayCloseMember())memberDialog?.close();return;}
    if(e.target.closest('[data-toast-dismiss7]')){toast.hidden=true;return;}
    const undo=e.target.closest('[data-toast-undo7]');if(undo){undo.disabled=true;try{const data=new FormData();data.set('version',undo.dataset.version);const r=await post(undo.dataset.url,data,true);announce(r.message);await refreshSurface();}catch(err){announce(err.message,{error:true});}finally{undo.disabled=false;}return;}
    const notice=e.target.closest('[data-dismiss-notice7]');
    if (notice) {
      notice.disabled=true;
      try {
        const result=await post(body.dataset.noticeEndpoint7,{key:notice.dataset.key,stage:notice.dataset.stage});
        notice.closest('[data-notice7]').remove();
        announce(result.message);
        try { await refreshSurface(() => !window.PetnoteForms?.hasUnsavedChanges() && !document.querySelector("dialog[open]")); }
        catch (_) { announce('안내를 닫았어요. 최신 개수는 새로고침해서 확인해 주세요.'); }
      } catch (err) {feedback(notice,err.message,true);}
      finally {notice.disabled=false;}
      return;
    }
    const period=e.target.closest('.statistics-periods a,.date-shortcuts a');
    if(period&&!e.defaultPrevented&&e.button===0&&!e.ctrlKey&&!e.metaKey&&!e.shiftKey&&!e.altKey&&!period.target&&!period.hasAttribute('download')){
      e.preventDefault();
      if(!window.PetnoteNavigation?.navigate(period.href))location.assign(period.href);
    }
  });
  document.addEventListener('submit',async e=>{
    if (e.defaultPrevented) return;
    const memberForm=e.target.closest('[data-member-form7]');
    if(memberForm&&memberDialog?.open&&memberDialog.contains(memberForm)){
      e.preventDefault();
      if (memberDialog.querySelector('[data-member-form7][data-saving="1"]')) return;
      const generation = memberGeneration;
      const currentPanel = () => memberDialog.open && generation === memberGeneration;
      const ownsForm = () => currentPanel() && memberDialog.contains(memberForm);
      const sent = memberFormState(memberForm);
      const data = new FormData(memberForm);
      if (e.submitter?.name) data.set(e.submitter.name, e.submitter.value);
      memberForm.dataset.saving = '1';
      const buttons = [...memberDialog.querySelectorAll('[data-member-form7] button:enabled')];
      buttons.forEach(b => b.disabled = true);
      try {
        // A field named "action" masks the form's action property.
        const url = memberForm.getAttribute('action');
        const response = await fetch(url, {
          method:'POST', credentials:'same-origin', body:data,
          headers:{'X-CSRFToken':csrf(),'X-Taily-Panel':'1'}
        });
        if (!ownsForm()) return;
        if (response.redirected || (!response.ok && response.status !== 422)) {
          throw new Error('설정을 저장하지 못했어요. 구성원 목록을 새로고침한 뒤 다시 시도해 주세요.');
        }
        const html = await response.text();
        if (!ownsForm()) return;
        if (data.get('action') !== 'remove' && memberFormState(memberForm) !== sent) {
          if (response.ok) memberDialog.dataset.initial = sent;
          memberDialog.dataset.dirty = '1';
          announce(response.ok ? '이전 내용을 저장했어요. 지금 수정한 내용은 다시 저장해 주세요.'
            : '현재 입력을 유지했어요. 확인하고 다시 저장해 주세요.', {error: !response.ok});
          return;
        }
        memberDialog.querySelector('[data-member-content7]').innerHTML = html;
        if (response.ok) {
          memberDialog.dataset.initial = memberFormState() || '';
          delete memberDialog.dataset.dirty;
          announce('설정을 저장했어요.');
          await refreshSurface(currentPanel);
          if (!currentPanel() || memberDialog.dataset.dirty) return;
          const heading = memberDialog.querySelector('#member-panel-title7');
          if (heading) { heading.tabIndex = -1; heading.focus({preventScroll:true}); }
        }
      } catch (err) {
        if (currentPanel()) announce(err.message, {error:true});
      } finally {
        buttons.forEach(b => b.disabled = false);
        delete memberForm.dataset.saving;
      }
      return;
    }
    const form=e.target.closest('[data-safe-submit7]') || (e.target.querySelector('input[name="request_token"]') ? e.target : null);
    if(form){
      if(form.dataset.saving==='1'){e.preventDefault();return;}
      form.dataset.saving='1';
      form.dataset.nativeSubmitPending='';
      const state=form.querySelector('[data-submit-state7]');
      if(state){state.hidden=false;state.textContent='저장 중이에요.';}
      // Synchronous disabling of the submitter can cancel the browser's native form submission.
      // Let the current submit event commit first; subsequent submits are blocked above.
      setTimeout(() => {
        if (!form.isConnected || !form.hasAttribute('data-native-submit-pending')) return;
        form.querySelectorAll('button[type=submit]:enabled').forEach(button => {
          button.dataset.nativeSubmitLocked = '';
          button.disabled = true;
          button.setAttribute('aria-busy', 'true');
        });
      }, 0);
    }
  });
  window.addEventListener('pageshow', () => {
    document.querySelectorAll('form[data-native-submit-pending]').forEach(form => {
      delete form.dataset.nativeSubmitPending;
      delete form.dataset.saving;
      const status = form.querySelector('[data-submit-state7]');
      if (status) status.hidden = true;
      form.querySelectorAll('[data-native-submit-locked]').forEach(button => {
        delete button.dataset.nativeSubmitLocked;
        button.disabled = false;
        button.removeAttribute('aria-busy');
      });
    });
  });
  document.addEventListener('taily:refresh', syncTimers);
  syncTimers();
})();
