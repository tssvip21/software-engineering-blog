(() => {
  'use strict';
  let activeTrigger = null;
  let currentDialog = null;
  const initialize = () => {
    const report = document.querySelector('[data-integrated-report]');
    if (!report || report.dataset.integratedBound) return;
    report.dataset.integratedBound = 'true';
    const previous = currentDialog?.open && !currentDialog.isConnected ? currentDialog : null;
    const dialog = document.getElementById('integrated-dialog');
    currentDialog = dialog;
    const body = dialog?.querySelector('[data-integrated-dialog-body]');
    report.addEventListener('click', event => {
      const trigger = event.target.closest('[data-analysis-open]');
      if (trigger && dialog?.showModal && body) {
        const key = trigger.dataset.analysisOpen;
        const source = report.querySelector(`[data-analysis-detail="${CSS.escape(key)}"]`);
        if (!source) return;
        event.preventDefault();
        activeTrigger = trigger;
        body.replaceChildren(...Array.from(source.children, node => node.cloneNode(true)));
        // The cloned evidence gets unique ids; the original remains usable without JS.
        body.querySelectorAll('[id]').forEach(node => { node.id = `dialog-${node.id}`; });
        dialog.querySelector('#integrated-dialog-title').textContent = source.querySelector('h3')?.textContent || '기록 근거';
        dialog.showModal();
        dialog.querySelector('[data-integrated-close]')?.focus();
      }
      if (event.target.closest('[data-open-evidence]')) {
        const evidence = report.querySelector('#integrated-evidence');
        if (evidence) evidence.open = true;
      }
      if (event.target.closest('a[href="#module-details"]')) {
        const modules = report.querySelector('#module-details');
        if (modules) modules.open = true;
      }
      const toggle = event.target.closest('[data-modules-toggle]');
      if (toggle) {
        const sections = Array.from(report.querySelectorAll('[data-module-detail]'));
        const shouldOpen = sections.some(section => !section.open);
        sections.forEach(section => { section.open = shouldOpen; });
        toggle.textContent = shouldOpen ? '모두 접기' : '모두 펼치기';
      }
    });
    dialog?.querySelector('[data-integrated-close]')?.addEventListener('click', () => dialog.close());
    dialog?.addEventListener('close', () => { activeTrigger?.focus({preventScroll:true}); activeTrigger = null; });
    dialog?.addEventListener('click', event => {
      if (event.target !== dialog) return;
      const bounds = dialog.getBoundingClientRect();
      if (event.clientX < bounds.left || event.clientX > bounds.right || event.clientY < bounds.top || event.clientY > bounds.bottom) dialog.close();
    });
    report.addEventListener('toggle', event => {
      if (!event.target.matches('[data-module-detail]')) return;
      const button = report.querySelector('[data-modules-toggle]');
      if (button) button.textContent = [...report.querySelectorAll('[data-module-detail]')].some(item => !item.open) ? '모두 펼치기' : '모두 접기';
    }, true);
    if (previous && activeTrigger && dialog) {
      const key = activeTrigger.dataset.analysisOpen;
      const trigger = report.querySelector('[data-analysis-open="' + CSS.escape(key) + '"]');
      if (trigger) {
        trigger.click();
        for (const old of previous.querySelectorAll('details[open]')) {
          const selector = [...old.classList].map(name => '.' + CSS.escape(name)).join('');
          const next = selector && body.querySelector('details' + selector);
          if (next) next.open = true;
        }
        body.scrollTop = previous.querySelector('[data-integrated-dialog-body]').scrollTop;
        dialog.scrollTop = previous.scrollTop;
      }
    }
    if (location.hash.startsWith('#analysis-')) {
      const section = report.querySelector('#integrated-evidence');
      if (section) section.open = true;
    }
  };
  initialize();
  document.addEventListener('DOMContentLoaded', initialize, {once:true});
  document.addEventListener('taily:refresh', initialize);
  document.addEventListener('petnote:navigated', initialize);
  document.addEventListener('pn:navigated', initialize);
})();
