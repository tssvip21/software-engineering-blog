for (const card of document.querySelectorAll('.guide-card')) {
  card.addEventListener('pointerenter', event => {
    if (event.pointerType === 'mouse') card.open = true;
  });
  card.addEventListener('pointerleave', event => {
    if (event.pointerType === 'mouse' && !card.matches(':has(:focus-visible)')) card.open = false;
  });
  card.querySelector('summary').addEventListener('click', event => {
    // Hover already opened this card. Keep native tap and keyboard toggles.
    if (event.pointerType === 'mouse' && card.open) event.preventDefault();
  });
}
