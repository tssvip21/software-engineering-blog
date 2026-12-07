(() => {
  'use strict';
  const story = document.querySelector('.cover-story');
  if (!story) return;
  const cover = story.querySelector('.hero');
  const destination = story.querySelector('.cover-destination');
  const win = destination.querySelector('.win');
  const title = cover.querySelector('.copy');
  const nav = cover.querySelector('.nav');
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  // Card positions are expressed in the dashboard's 1200px coordinate system.
  const parts = [
    ['.k-weight', -480, 130, 600], ['.k-balance', 1100, 320, 294],
    ['.k-pattern', -20, 600, 294], ['.ask', 660, 690, 400],
    ['#cat', -70, 670, 61], ['#dog', 780, 730, 54],
  ];
  const pairs = parts.map(([selector, x, y, width]) => {
    const find = root => selector.startsWith('#')
      ? root.querySelector('use[href="' + selector + '"]').closest('.cur')
      : root.querySelector(selector);
    return { start: find(cover), end: find(win), x, y, width };
  });

  const desktop = matchMedia('(min-width: 1024px) and (hover: hover) and (pointer: fine)');
  const clamp = value => Math.max(0, Math.min(1, value));
  const fade = value => { const t = clamp(value); return t * t * (3 - 2 * t); };
  const scrubMs = /^((?!chrome|android).)*safari/i.test(navigator.userAgent) ? 600 : 800;
  let progress = 0, frame = 0, measuring = 0, run = 1, enabled = false;
  let playhead = 0, target = 0, from = 0, started = 0, windowTravel = 0;

  function paint() {
    const scene = progress === 0 ? 'cover' : progress === 1 ? 'window' : 'moving';
    const windowScale = .8 + .2 * progress;
    const windowY = windowTravel * (1 - progress);
    win.style.transform = enabled && scene !== 'window'
      ? 'translateY(' + windowY + 'px) scale(' + windowScale + ')' : '';
    win.style.opacity = enabled && scene !== 'window' ? progress : '';
    story.dataset.scene = scene;
    cover.inert = scene !== 'cover';
    destination.inert = scene !== 'window';
    title.style.opacity = scene === 'moving' ? 1 - fade(progress / .55) : '';
    if (nav) nav.style.opacity = scene === 'moving' ? 1 - fade((progress - .2) / .6) : '';
    for (const pair of pairs) {
      const {start, end, dx, dy, sourceScale, endScale, offsetX, offsetY} = pair;
      if (!enabled || !sourceScale || scene === 'window') {
        start.style.transform = end.style.transform = '';
        start.style.opacity = end.style.opacity = '';
        continue;
      }
      // Both cards use the same center and width; each original scales uniformly.
      const scale = sourceScale + (endScale - sourceScale) * progress;
      start.style.transform = 'translate(' + (offsetX + dx * progress) + 'px,' +
        (offsetY + dy * progress) + 'px) scale(' + scale + ')';
      if (scene === 'cover') {
        end.style.transform = start.style.opacity = end.style.opacity = '';
        continue;
      }
      // The landing layer moves underneath the independent cover cards.
      // Express their common screen-space center in the moving parent's coordinates.
      const endX = (dx * (progress - 1) + pair.frameX * (1 - windowScale)) / windowScale;
      const endY = (dy * (progress - 1) + pair.frameY * (1 - windowScale) - windowY) / windowScale;
      end.style.transform = 'translate(' + endX + 'px,' + endY + 'px) scale(' + scale / (endScale * windowScale) + ')';
      start.style.opacity = 1 - fade((progress - .37) / .45);
      end.style.opacity = fade((progress - .19) / .24);
    }
  }

  function measure() {
    measuring = 0;
    if (!enabled) return;
    win.style.transform = '';
    for (const {start,end} of pairs) start.style.transform = end.style.transform = '';
    const inset = parseFloat(getComputedStyle(document.body).marginTop) || 0;
    story.style.setProperty('--cover-inset', inset + 'px');
    const width = document.documentElement.clientWidth;
    const scale = width >= 1360 ? 1 : Math.max(.5, (width - 160) / 1200);
    run = Math.round(0.85 * 1.2 * 1480 * scale);
    story.style.setProperty('--cover-run', run + 'px');
    const viewport = story.querySelector('.cover-viewport').getBoundingClientRect();
    const stage = cover.querySelector('.stage').getBoundingClientRect();
    const restingWindow = win.getBoundingClientRect();
    windowTravel = (800 - 200) * restingWindow.width / 1200;
    // Fit the scattered composition as a unit so its leftmost card stays visible.
    const unit = Math.min(viewport.width * .46 / 1080, viewport.height / 800);
    const originX = viewport.left + viewport.width / 2 - 600 * unit;
    const rise = 200 * clamp((viewport.height / unit - 800) / 400);
    const originY = viewport.top + rise * unit;
    title.style.top = (originY + 218 * unit - stage.top) + 'px';
    for (const pair of pairs) {
      const a = pair.start.getBoundingClientRect(), b = pair.end.getBoundingClientRect();
      if (!a.width || !b.width) { pair.sourceScale = 0; continue; }
      pair.sourceScale = pair.width * unit / a.width;
      pair.endScale = b.width / a.width;
      const x = originX + pair.x * unit + a.width * pair.sourceScale / 2;
      const y = originY + pair.y * unit + a.height * pair.sourceScale / 2;
      pair.offsetX = x - a.x - a.width / 2;
      pair.offsetY = y - a.y - a.height / 2;
      pair.dx = b.x + b.width / 2 - x;
      pair.dy = b.y + b.height / 2 - y;
      pair.frameX = b.x + b.width / 2 - restingWindow.x - restingWindow.width / 2;
      pair.frameY = b.y + b.height / 2 - restingWindow.y - restingWindow.height / 2;
    }
    paint();
    onScroll();
  }

  function positionAt(now) {
    const elapsed = clamp((now - started) / scrubMs);
    return elapsed === 1 ? target : target + (from - target) * 2 ** (-10 * elapsed);
  }

  function update(now) {
    frame = 0;
    playhead = positionAt(now);
    progress = 1 - (1 - playhead) ** 2;
    paint();
    if (playhead !== target) frame = requestAnimationFrame(update);
  }

  function onScroll() {
    if (!enabled) return;
    const next = clamp(window.scrollY / run);
    if (next === target) return;
    const now = performance.now();
    from = positionAt(now);
    target = next;
    started = now;
    if (!frame) frame = requestAnimationFrame(update);
  }

  function queueMeasure() {
    if (enabled && !measuring) measuring = requestAnimationFrame(measure);
  }
  const sizes = new ResizeObserver(queueMeasure);
  function configure() {
    enabled = desktop.matches && !reduced.matches;
    cancelAnimationFrame(frame);
    cancelAnimationFrame(measuring);
    frame = measuring = 0;
    playhead = target = progress = 0;
    sizes.disconnect();
    if (!enabled) {
      progress = 0;
      paint();
      title.style.top = '';
      cover.inert = destination.inert = false;
      story.classList.remove('is-pinned');
      delete story.dataset.scene;
      return;
    }
    story.classList.add('is-pinned');
    measure();
    sizes.observe(cover);
    sizes.observe(destination);
  }
  window.addEventListener('scroll', onScroll, {passive:true});
  window.addEventListener('resize', queueMeasure);
  window.addEventListener('pageshow', queueMeasure);
  reduced.addEventListener('change', configure);
  desktop.addEventListener('change', configure);
  document.fonts.ready.then(queueMeasure);
  configure();
})();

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
