/* Shared panel and form behaviour. Existing save services remain authoritative. */
(() => {
  'use strict';
  const wide = matchMedia('(min-width: 1200px)');
  const choices = new Map();
  let scheduleFrame=0;
  function fitScheduleNow() {
    const rail=document.querySelector('.schedule-rail');
    const box=rail?.querySelector('[data-schedule-panel]');
    if(!box)return;
    if(!wide.matches){
      box.classList.remove('is-fixed');
      for(const key of ['top','left','width','height','heading'])box.style.removeProperty('--schedule-'+key);
      rail.style.removeProperty('min-height');
      return;
    }
    const workspace=rail.closest('.care-workspace').getBoundingClientRect();
    const bounds=rail.getBoundingClientRect();
    const header=document.querySelector('.workspace-topbar')?.getBoundingClientRect();
    const top=Math.max(workspace.top,(header?.bottom||0)+16);
    box.style.setProperty('--schedule-top',top+'px');
    box.style.setProperty('--schedule-left',bounds.left+'px');
    box.style.setProperty('--schedule-width',bounds.width+'px');
    box.style.setProperty('--schedule-height',Math.max(80,innerHeight-top-16)+'px');
    box.classList.add('is-fixed');
    const heading=box.querySelector('summary').getBoundingClientRect().height;
    box.style.setProperty('--schedule-heading',heading+'px');
    rail.style.minHeight=(heading+2)+'px';
  }
  function fitSchedule() {
    cancelAnimationFrame(scheduleFrame);
    scheduleFrame=requestAnimationFrame(fitScheduleNow);
  }
  const scheduleObserver=new ResizeObserver(fitSchedule);
  window.addEventListener('scroll',fitSchedule,{passive:true});
  window.addEventListener('resize',fitSchedule);
  function panel() {
    const node=document.querySelector('[data-schedule-panel]');
    if(!node){scheduleObserver.disconnect();return;}
    if(node.dataset.initialized)return;
    node.dataset.initialized='1';
    scheduleObserver.disconnect();
    scheduleObserver.observe(node.closest('.care-workspace'));
    const header=document.querySelector('.workspace-topbar');if(header)scheduleObserver.observe(header);
    fitSchedule();
    const remembered=choices.get(location.pathname+':'+wide.matches);
    node.open=remembered===undefined ? (wide.matches || !!node.closest('.today-board')) : remembered;
    node.addEventListener('toggle',()=>{choices.set(location.pathname+':'+wide.matches,node.open);fitSchedule();});
  }
  wide.addEventListener('change',()=>{
    const node=document.querySelector('[data-schedule-panel]');if(!node)return;
    node.open=choices.get(location.pathname+':'+wide.matches) ?? (wide.matches || !!node.closest('.today-board'));
    fitSchedule();
  });
  function petForm(form) {
    if(form.dataset.petReady)return;form.dataset.petReady='1';
    const data=form.querySelector('#pet-breeds-data, #breed-catalog');if(!data)return;
    let breeds;try{breeds=JSON.parse(data.textContent);}catch(_){return;}
    const get=name=>form.querySelector('[name="'+name+'"]');
    const species=get('species'),breed=get('breed_key'),sex=get('sex'),maturity=get('maturity'),size=get('size'),source=get('size_origin'),custom=get('subspecies');
    if(!species||!breed||!size||!source)return;
    const hint = form.querySelector('[data-size-suggestion]');
    const applySize = form.querySelector('[data-apply-size]');
    const sizeSpecies = get('size_species');
    const thumbnail = form.querySelector('[data-species-art]');
    const field = input => input?.closest('.field');
    const filter = form.querySelector('[data-breed-filter]');
    const search = form.querySelector('[data-breed-query]');
    const count = form.querySelector('[data-breed-count]');
    const byKey = new Map(breeds.map(item => [item.key, item]));
    const options = Array.from(breed.options, option => ({
      key: option.value,
      label: option.text,
      breed: byKey.get(option.value),
    }));
    const normalize = name => name.normalize('NFKC').toLocaleLowerCase('ko').replace(/[\s·-]/g, '');
    const names = {small: '소형', medium: '중형', large: '대형'};
    if (hint) size.setAttribute('aria-describedby', [size.getAttribute('aria-describedby'), hint.id].filter(Boolean).join(' '));
    const hasFrame = () => ['dog', 'cat'].includes(species.value);
    let previousBreed = breed.value;
    let manual = source.value === 'manual';

    function renderOptions() {
      const selected = breed.value;
      const query = normalize(search?.value || '');
      let matches = 0;
      const visible = [];
      for (const option of options) {
        if (option.breed && option.breed.species !== species.value) continue;
        const words = [option.label, ...(option.breed?.aliases || [])];
        const matched = !query || words.some(word => normalize(word).includes(query));
        if (matched) matches++;
        // Searching does not replace the saved selection until a result is chosen.
        if (matched || option.key === selected) visible.push(new Option(option.label, option.key));
      }
      breed.replaceChildren(...visible);
      breed.value = selected;
      if (count) count.textContent = !query ? '' : matches ? '검색 결과 ' + matches + '개. 품종 목록에서 선택해 주세요.' : '일치하는 품종이 없어요. 검색어를 지우면 전체 목록이 보여요.';
    }
    function suggestedSize() {
      const chosen = byKey.get(breed.value);
      return hasFrame() && chosen?.species === species.value && maturity?.value === 'adult'
        ? chosen.sizes[sex?.value || ''] || '' : '';
    }
    function sizing(changed = false) {
      const supported = hasFrame();
      const suggestion = suggestedSize();
      field(size).hidden = !supported;
      if (field(source)) field(source).hidden = !supported;
      if (!supported) {
        size.value = '';
        source.value = 'manual';
      } else if (!manual && changed) {
        size.value = suggestion;
        source.value = suggestion ? 'auto' : 'manual';
      }
      if (applySize) applySize.hidden = !suggestion || !manual;
      if (hint) {
        if (!supported || (size.disabled && !suggestion)) hint.textContent = '';
        else if (size.disabled) hint.textContent = '품종 자료의 제안은 ' + names[suggestion] + '이에요.';
        else if (suggestion) hint.textContent = source.value === 'auto'
          ? '품종 자료에서 제안한 체격은 ' + names[suggestion] + '이에요. 직접 바꿀 수 있어요.'
          : '품종 자료의 제안은 ' + names[suggestion] + '이에요.';
        else hint.textContent = maturity?.value === 'adult'
          ? '적용할 품종 제안이 없어요. 체격을 직접 고르거나 비워 두세요.'
          : '지금 아는 체격을 직접 고르거나 비워 두세요.';
      }
      if (field(custom)) field(custom).hidden = byKey.has(breed.value);
    }
    function kinds(changed = false) {
      if (thumbnail) {
        thumbnail.hidden = !species.value || species.value === 'other';
        const use = thumbnail.querySelector('use');
        if (thumbnail.hidden) use.removeAttribute('href');
        else use.setAttribute('href', thumbnail.dataset.speciesArt + '#' + species.value);
      }
      if (changed) {
        breed.value = '';
        size.value = '';
        source.value = 'auto';
        manual = false;
        if (sizeSpecies) sizeSpecies.value = '';
        if (custom) custom.value = '';
        if (search) search.value = '';
      }
      renderOptions();
      field(breed).hidden = !hasFrame();
      if (filter) filter.hidden = !hasFrame();
      previousBreed = breed.value;
      sizing(changed);
    }
    species.addEventListener('change', () => kinds(true));
    breed.addEventListener('change', () => {
      const previous = byKey.get(previousBreed);
      if (custom && previous && [previous.ko, ...(previous.former_ko || [])].includes(custom.value)) custom.value = '';
      previousBreed = breed.value;
      if (search) search.value = '';
      renderOptions();
      sizing(true);
    });
    search?.addEventListener('input', renderOptions);
    search?.addEventListener('keydown', event => {
      if (event.key === 'Enter' && !event.isComposing) {
        event.preventDefault();
        breed.focus();
      }
    });
    sex?.addEventListener('change', () => sizing(true));
    maturity?.addEventListener('change', () => sizing(true));
    source.addEventListener('change', () => {
      manual = source.value === 'manual';
      sizing(true);
    });
    size.addEventListener('change', () => {
      manual = true;
      source.value = 'manual';
      if (sizeSpecies) sizeSpecies.value = species.value;
      sizing();
    });
    applySize?.addEventListener('click', () => {
      manual = false;
      if (sizeSpecies) sizeSpecies.value = '';
      size.focus();
      sizing(true);
      size.dispatchEvent(new Event('input', {bubbles: true}));
    });
    kinds();
  }
  function suppliesForm(form) {
    if(form.dataset.supplyReady)return;form.dataset.supplyReady='1';
    const kind=form.querySelector('[name="category"]'),track=form.querySelector('[name="track_stock"]');if(!kind||!track)return;
    const nutrition=['energy','energy_basis','grams_per_piece','protein','protein_kind','fat','fat_kind','source'];
    function toggle(){
      const food=['meal','treat','both'].includes(kind.value);
      nutrition.forEach(key=>{const f=form.querySelector('[data-field="'+key+'"]');if(!f)return;f.hidden=!food;f.querySelectorAll('input,select,textarea').forEach(e=>{e.disabled=!food;});});
      const header=form.querySelector('[data-nutrition-section]');if(header)header.hidden=!food;
      ['stock_item','stock_unit'].forEach(key=>{const f=form.querySelector('[data-field="'+key+'"]');if(f){f.hidden=!track.checked;f.querySelectorAll('input,select').forEach(e=>e.disabled=!track.checked);}});
      if(track.checked){const unit=form.querySelector('[name="stock_unit"]');if(unit&&!unit.value)unit.value=food?'g':'piece';}
    }
    kind.addEventListener('change',toggle);track.addEventListener('change',toggle);toggle();
  }
  function recordProduct(select) {
    if(select.dataset.productReady)return;select.dataset.productReady='1';
    const form=select.closest('form');if(!form)return;
    let options;try{options=JSON.parse(select.dataset.supplyOptions);}catch(_){return;}
    let lastName='';
    function choose(changed=false){
      const product=options.find(x=>x.id===select.value);
      if(select.dataset.supplyModule==='inventory'){
        const item=form.querySelector('[name="item"]'),quantity=form.querySelector('[name="quantity"]'),unit=form.querySelector('[name="unit"]');
        const pack=product?.package,version=form.querySelector('[name="package_version"]');
        if(version&&changed)version.value=pack?.version||'';
        const option=unit?.querySelector('option[value="package"]');
        if(option){
          const amountUnit=pack?.unit==='piece' ? '개' : pack?.unit==='l' ? 'L' : pack?.unit;
          const capacity=pack?.amount && amountUnit ? Number(pack.amount)+' '+amountUnit : '';
          option.textContent=pack ? pack.label+(capacity ? ' (1'+pack.label+'당 '+capacity+')' : '')
            : product ? '포장 개수 (용량 등록 필요)' : '포장 개수 (물품 선택 필요)';
          option.disabled=!pack;
        }
        if(!product)return;
        if(item&&(changed||!item.value))item.value=product.stock_item;
        if(unit&&quantity&&!quantity.value&&product.stock_unit)unit.value=product.stock_unit;
      } else {
        if(!product){lastName='';return;}
        const title=form.querySelector('[name="routine_title"]'),amount=form.querySelector('[name="used_quantity"]'),unit=form.querySelector('[name="used_unit"]');
        if(title&&(!title.value||title.value===lastName))title.value=product.name;
        if(unit&&amount&&!amount.value&&product.stock_unit)unit.value=product.stock_unit;
        const countOption=unit?.querySelector('option[value="piece"]');if(countOption)countOption.textContent=product.package?.unit==='piece'?'개':product.package?.label||'개';
      }
      lastName=product.name;
    }
    select.addEventListener('change',()=>choose(true));choose(false);
  }
  function forms(root=document) {
    root.querySelectorAll('[data-pet-profile]').forEach(petForm);
    root.querySelectorAll('#breed-catalog').forEach(data => petForm(data.closest('form')));
    root.querySelectorAll('[data-supply-editor]').forEach(suppliesForm);
    root.querySelectorAll('select[data-supply-options]').forEach(recordProduct);
  }
  let viewportFrame=0;
  function fitDialogNow() {
    const d=document.querySelector('#input-dialog[open]');if(!d)return;
    const v=window.visualViewport;
    const h=v&&v.scale===1?v.height:window.innerHeight;
    const top=v&&v.scale===1?v.offsetTop:0;
    const available=Math.max(180,h-20);
    d.style.setProperty('--available-dialog-height',available+'px');
    // Measure after constraining the new form; do not retain the previous form's vertical offset.
    const box=d.getBoundingClientRect();
    d.style.setProperty('--dialog-top',top+Math.max(8,(h-box.height)/2)+'px');
  }
  function fitDialog() {
    fitDialogNow();
    cancelAnimationFrame(viewportFrame);
    viewportFrame=requestAnimationFrame(fitDialogNow);
  }
  const dialog=document.querySelector('#input-dialog');
  if(dialog){
    new ResizeObserver(fitDialog).observe(dialog);
    new MutationObserver(fitDialog).observe(dialog,{attributes:true,attributeFilter:['open']});
  }
  window.visualViewport?.addEventListener('resize',fitDialog);
  window.visualViewport?.addEventListener('scroll',fitDialog);
  window.addEventListener('resize',fitDialog);
  document.addEventListener('taily:input-ready',event=>{forms(event.target);fitDialog();});
  document.addEventListener('taily:refresh',()=>{panel();forms();});
  panel();forms();fitDialog();
})();
