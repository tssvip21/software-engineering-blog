/* Presentation-only affordances. Saves and permissions remain in the existing handlers. */
(() => {
  'use strict';
  function disclosureLabel(details) {
    if (!details.matches('.status-result')) return;
    const label = details.querySelector('.result-open');
    if (label) label.textContent = details.open ? '접기' : '날짜·값 보기';
  }
  function refreshLabels() {
    document.querySelectorAll('.status-result').forEach(disclosureLabel);
  }
  document.addEventListener('toggle', event => {
    if (event.target instanceof HTMLDetailsElement) disclosureLabel(event.target);
  }, true);
  document.addEventListener('taily:refresh', refreshLabels);
  refreshLabels();
})();
