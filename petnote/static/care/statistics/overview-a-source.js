(() => {
// 다섯 카드의 그래프. 카드마다 한 가지 질문에만 답하고, 값에는 이름을 붙인다.
const KIND_COLORS = {water: '#278A9B', medication: '#3A72C4', hygiene: '#4C8DF0', cleaning: '#8FA9D6', environment_change: '#E0884F',
  food_change: '#C9803F', veterinary: '#836CB0', growth: '#A9759C', care_change: '#599A83'};
const WEEK = '일월화수목금토';

function render() {
  const node = document.querySelector('#source-chart-data');
  if (!node || node.dataset.ready) return;
  const data = JSON.parse(node.textContent);
  const N = data.days.length, boundary = Math.max(0, data.days.indexOf(data.start));
  const names = data.names || ['이전', '최근'];
  const esc = text => String(text).replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;');
  const fmt = v => {
    if (v === null || !Number.isFinite(v)) return '—';
    if (Number.isInteger(v)) return String(v);
    return String(+v.toFixed(Math.abs(v) < 10 ? 2 : 1));
  };
  const t = (x, y, s, cls = '', anchor = 'start') => `<text x="${x}" y="${y}" class="${cls}" text-anchor="${anchor}">${esc(s)}</text>`;
  const svg = (w, h, label, body) => `<svg viewBox="0 0 ${w} ${h}" role="img" aria-label="${esc(label)}">${body}</svg>`;
  function weightSvg(W, H) { // 체중만: 이번 기간은 회색 칸, 축 숫자는 왼쪽 밖에
    const points = data.weight.map((v, i) => [i, v]).filter(([, v]) => Number.isFinite(v));
    if (!points.length) return '';
    const inGrams = points.every(([, v]) => Math.abs(v) < 1);
    const weight = v => String(+(v * (inGrams ? 1000 : 1)).toFixed(3));
    const unit = inGrams ? "g" : "kg";
    const x0 = 52, x1 = W - 16, top = 52, bot = H - 34;
    const X = i => N > 1 ? x0 + (x1 - x0) * i / (N - 1) : (x0 + x1) / 2;
    const values = points.map(([, v]) => v), lo = Math.min(...values), hi = Math.max(...values), mid = (lo + hi) / 2;
    // 범위는 체중의 6% 이상: 89g 새와 30kg 개가 같은 비율로 보인다.
    const span = Math.max(hi - lo, Math.abs(mid) * .06, .001);
    // 눈금은 3~4줄: 간격을 넉넉히 잡고 값 둘레만 보인다.
    const step = [.001, .002, .005, .01, .02, .05, .1, .2, .5, 1, 2, 5, 10, 20].find(s => s >= span / 1.6) || 50;
    const d0 = Math.floor((mid - span * .7) / step) * step, d1 = Math.ceil((mid + span * .7) / step) * step;
    const Y = v => bot - (v - d0) / (d1 - d0) * (bot - top);
    let s = '';
    if (boundary > 0) {
      const bx = (X(boundary - 1) + X(boundary)) / 2;
      s += `<rect x="${bx}" y="4" width="${W - 4 - bx}" height="${H - 8}" rx="12" class="band"/>`;
      s += t((bx + W - 4) / 2, 26, names[1], 'band-on', 'middle') + t((x0 + bx) / 2, 26, names[0], 'band-off', 'middle');
    }
    for (let v = d0; v <= d1 + step / 2; v += step) {
      s += `<line x1="44" x2="${W - 8}" y1="${Y(v)}" y2="${Y(v)}" class="grid"/>` + t(38, Y(v) + 4, weight(v), 'tick', 'end');
    }
    s += t(38, top - 18, unit, 'tick', 'end');
    const path = points.map(([i, v], k) => (k ? 'L' : 'M') + X(i) + ',' + Y(v)).join(' ');
    s += `<path d="${path}" class="line"/>`;
    const dense = points.length > 20;
    points.forEach(([i, v], k) => {
      if (!dense || k === points.length - 1) s += `<circle cx="${X(i)}" cy="${Y(v)}" r="${k === points.length - 1 ? 6 : 5}" class="dot"/>`;
    });
    // 첫 값과 마지막 값만 숫자로. 둘이 같으면 그 사실이 바로 보인다.
    const [fi, fv] = points[0], [li, lv] = points[points.length - 1];
    const labelY = (v, i) => (Y(v) - 14 < top - 6 ? Y(v) + 22 : Y(v) - 14);
    if (points.length > 1 && X(li) - X(fi) > 60) s += t(X(fi), labelY(fv, fi), weight(fv), 'val-sub', 'middle');
    s += t(X(li) + 6, labelY(lv, li), weight(lv) + unit, 'val', 'end');
    const marks = N <= 14 ? data.days.map((_, i) => i) : [...new Set([0, boundary, N - 1])];
    marks.forEach(i => {
      const d = data.days[i], label = N <= 14 ? String(+d.slice(8)) : String(+d.slice(5,7)) + '/' + String(+d.slice(8));
      const anchor = N <= 14 ? 'middle' : i === 0 ? 'start' : i === N - 1 ? 'end' : 'middle';
      s += t(X(i), H - 12, label, i >= boundary ? 'day-on' : 'day', anchor);
    });
    return svg(W, H, `${data.days[0]}부터 ${data.days[N - 1]}까지 체중`, s);
  }

  function balanceSvg(W) { // 이름 · 이번 기간 막대 · 지난 기간 눈금 · 값
    const meta = data.balance_meta || [];
    const hasPrevious = data.balance.some(([, prev]) => prev.some(Number.isFinite));
    let s = '', y = 0;
    const step = data.balance.length > 2 ? 22 : 28;
    data.balance.forEach(([metric, prev, rec, , unit], g) => {
      const info = meta[g] || {}, parts = info.names || [];
      const peak = Math.max(1, ...prev.filter(Number.isFinite), ...rec.filter(Number.isFinite)) * 1.1;
      if (g === 0) {
        s += t(0, y + 12, '기록일 평균', 'head');
        // 범례는 값 열에 맞춰 오른쪽 끝에. 지난 기간 값이 없으면 눈금 설명은 뺀다.
        const width = text => [...text].reduce((sum, c) => sum + (/[가-힣]/.test(c) ? 11.5 : c === ' ' ? 3.5 : 7), 0);
        const prevX = W - width(names[0]) - 8, keyX = (hasPrevious ? prevX - 14 : W) - width(names[1]) - 18;
        s += `<rect x="${keyX}" y="${y + 4}" width="14" height="8" rx="4" class="bar"/>` + t(keyX + 18, y + 12, names[1], 'key');
        if (hasPrevious) s += `<rect x="${prevX}" y="${y + 2}" width="3" height="12" rx="1.5" class="tick-mark"/>` + t(prevX + 8, y + 12, names[0], 'key');
        y += 24;
      }
      parts.forEach((name, k) => {
        const before = prev[k], now = rec[k], cy = y + 9, x0 = 84, x1 = W - 136;
        const X = v => x0 + (x1 - x0) * Math.min(1, v / peak);
        const label = metric === '시간' ? name + ' 시간' :
          (metric === '급여량' || metric === '섭취량') ? name + ' ' + metric : name;
        s += t(0, cy + 4.5, label, 'name');
        s += `<rect x="${x0}" y="${cy - 5}" width="${x1 - x0}" height="10" rx="5" class="track"/>`;
        if (Number.isFinite(now) && now > 0) s += `<rect x="${x0}" y="${cy - 5}" width="${Math.max(10, X(now) - x0)}" height="10" rx="5" class="bar"/>`;
        if (Number.isFinite(before)) s += `<rect x="${X(before) - 1.5}" y="${cy - 10}" width="3" height="20" rx="1.5" class="tick-mark"/>`;
        const main = Number.isFinite(now) ? `<tspan class="val">${esc(fmt(now) + unit)}</tspan>` : `<tspan class="none">기록 없음</tspan>`;
        const sub = Number.isFinite(before) ? `<tspan class="sub" dx="6">${esc(names[0] + ' ' + fmt(before) + unit)}</tspan>` : '';
        s += `<text x="${W}" y="${cy + 4.5}" text-anchor="end">${main}${sub}</text>`;
        y += step;
      });
      y += 4;
    });
    return svg(W, y - 4, '두 기간의 기록일 평균 비교', s);
  }

  function patternSvg(W) {
    const rows = data.pattern_density, rh = 30, left = 68, width = W - left - 13;
    const x = minute => +(left + width * minute / 1440).toFixed(2);
    const clock = minute => [Math.floor(minute / 60), minute % 60].map(n => String(n).padStart(2, '0')).join(':');
    const height = rows.length * rh;
    let s = '';
    for (const hour of [0, 6, 12, 18, 24]) {
      const at = x(hour * 60);
      s += '<line x1="' + at + '" y1="2" x2="' + at + '" y2="' + height + '" class="grid"/>';
      s += t(at, height + 17, hour + '시', 'tick', 'middle');
    }
    const descriptions = [];
    rows.forEach(({label, density, peaks}, index) => {
      const cy = index * rh + rh / 2;
      const title = label + (peaks.length ? ' · ' + peaks.map(clock).join(', ') : ' · 뚜렷한 중심 시간 없음');
      descriptions.push(title);
      s += t(2, cy + 4, label, 'name') + '<g><title>' + esc(title) + '</title>';
      // Mirror the density across the row. Soft outer layers fade toward the tails.
      const step = 1440 / (density.length - 1);
      let path = '';
      for (let i = 0; i < density.length; i++) {
        if (!density[i]) continue;
        const first = Math.max(0, i - 1);
        while (i < density.length && density[i]) i++;
        const last = Math.min(i, density.length - 1);
        const scale = Math.min(.085, (last - first) * .004);
        const edge = j => x(j * step) + ',' + +(density[j] * scale).toFixed(2);
        path += 'M' + edge(first);
        for (let j = first + 1; j <= last; j++) path += 'L' + edge(j);
        for (let j = last; j >= first; j--) path += 'L' + x(j * step) + ',' + +(-density[j] * scale).toFixed(2);
        path += 'Z';
      }
      for (const [zoom, opacity] of [[1.28, .12], [1, .23], [.7, .32]]) {
        s += '<path d="' + path + '" transform="translate(0 ' + cy + ') scale(1 ' + zoom + ')" fill="#22a06b" fill-opacity="' + opacity + '"/>';
      }
      for (const minute of peaks) {
        s += '<circle cx="' + x(minute) + '" cy="' + cy + '" r="3.1" fill="#116644"><title>' + clock(minute) + '</title></circle>';
      }
      s += '</g>';
    });
    return svg(W, height + 23, descriptions.join('. '), s);
  }
  function careSvg(W) { // 날짜별 관리 기록, 최근 날짜부터
    const byDate = {};
    data.care.forEach(([d, k]) => { (byDate[d] = byDate[d] || []).includes(k) || byDate[d].push(k); });
    const dates = Object.keys(byDate).sort().reverse(), shown = dates.slice(0, 4), rh = 36;
    const careNames = data.care_names || {};
    let s = '';
    shown.forEach((d, r) => {
      const cy = r * rh + rh / 2, kinds = byDate[d];
      kinds.slice(0, 3).forEach((k, j) => { s += `<circle cx="${6 + j * 9}" cy="${cy}" r="5" fill="${KIND_COLORS[k] || '#8A939C'}" stroke="#fff" stroke-width="1.5"/>`; });
      const date = new Date(d + 'T00:00:00');
      s += t(40, cy + 4.5, `${String(+d.slice(5,7)) + '/' + String(+d.slice(8))} ${WEEK[date.getDay()]}`, 'date');
      s += t(104, cy + 4.5, kinds.map(k => careNames[k] || k).join(' · '), 'name strong');
      if (d === data.marker && data.window) s += t(W, cy + 4.5, '기준일', 'sub', 'end');
      if (r < shown.length - 1 || dates.length > shown.length) s += `<line x1="0" x2="${W}" y1="${(r + 1) * rh}" y2="${(r + 1) * rh}" class="grid"/>`;
    });
    let H = shown.length * rh;
    if (dates.length > shown.length) { s += t(0, H + 22, `이전 ${dates.length - shown.length}일 기록이 더 있어요`, 'sub'); H += 30; }
    return svg(W, H, '날짜별 병원·관리 기록', s);
  }

  const plots = {
    weight: () => data.weight.some(Number.isFinite) ? weightSvg(440, 236) : '',
    balance: () => data.balance.length ? balanceSvg(340) : '',
    pattern: () => data.pattern_density?.length ? patternSvg(340) : '',
    care: () => careSvg(340),
  };
  document.querySelectorAll('[data-source-chart]').forEach(el => { el.innerHTML = plots[el.dataset.sourceChart]() || '<p class="focus-empty">확인할 기록이 없어요.</p>'; });
  node.dataset.ready = '1';
}
render(); document.addEventListener('DOMContentLoaded', render); document.addEventListener('taily:refresh', render); document.addEventListener('petnote:navigated', render); document.addEventListener('pn:navigated', render);
})();
