/* Dashboard charts: numbers checked per day (stacked columns) and share by service (ring). */
(function () {
  const data = JSON.parse(document.getElementById('activityData').textContent);
  const NS = 'http://www.w3.org/2000/svg';
  const css = getComputedStyle(document.documentElement);
  const color = s => css.getPropertyValue('--svc-' + s.key).trim();
  const ink = css.getPropertyValue('--text-muted').trim();
  const line = css.getPropertyValue('--border').trim();
  const num = n => n.toLocaleString('en-US');

  function svg(tag, attrs, parent, text) {
    const e = document.createElementNS(NS, tag);
    for (const k in attrs) e.setAttribute(k, attrs[k]);
    if (text !== undefined) e.textContent = text;
    if (parent) parent.append(e);
    return e;
  }

  /* 1, 2 or 5 times a power of ten, so that about four steps cover the maximum */
  function niceStep(max) {
    const raw = Math.max(max / 4, 1), p = 10 ** Math.floor(Math.log10(raw));
    return [1, 2, 5, 10].map(m => m * p).find(s => s >= raw);
  }
  const short = n => n >= 1e6 ? n / 1e6 + 'M' : n >= 1e3 ? n / 1e3 + 'K' : String(n);

  const box = document.getElementById('activityChart');
  const totals = data.days.map((_, i) => data.services.reduce((sum, s) => sum + s.values[i], 0));

  function drawActivity() {
    box.replaceChildren();
    const W = box.clientWidth, H = 270, left = 44, bottom = 26, top = 8;
    const step = niceStep(Math.max(...totals)), steps = Math.ceil(Math.max(...totals) / step);
    const y = v => top + (H - top - bottom) * (1 - v / (step * steps));
    const slot = (W - left) / data.days.length, bar = Math.min(18, slot * .62);
    const summary = data.services.map(s => s.name + ' ' + num(s.total)).join(', ');
    const root = svg('svg', { viewBox: `0 0 ${W} ${H}`, height: H, role: 'img',
      'aria-label': 'Numbers checked per day in the last 30 days. Totals: ' + summary }, box);

    for (let i = 0; i <= steps; i++) {
      svg('line', { x1: left, x2: W, y1: y(i * step), y2: y(i * step), stroke: line }, root);
      svg('text', { x: left - 10, y: y(i * step) + 4, 'text-anchor': 'end', 'font-size': 12, fill: ink }, root, short(i * step));
    }
    const every = Math.ceil(56 / slot);
    const tip = document.createElement('div');
    tip.className = 'chart-tip'; tip.hidden = true;

    data.days.forEach((day, i) => {
      const x = left + slot * i, mid = x + slot / 2;
      if ((data.days.length - 1 - i) % every === 0 && mid > left + 14) {
        svg('text', { x: Math.min(mid, W - 20), y: H - 6, 'text-anchor': 'middle', 'font-size': 12, fill: ink }, root, day);
      }
      const hover = svg('rect', { x, y: top, width: slot, height: H - top - bottom, fill: line, opacity: 0, rx: 4 }, root);
      const parts = data.services.filter(s => s.values[i]);
      let base = 0;
      parts.forEach((s, n) => {
        const y1 = y(base), y0 = y(base += s.values[i]);
        const last = n === parts.length - 1, h = Math.max(y1 - y0 - (n ? 2 : 0), 1), r = last ? Math.min(4, h, bar / 2) : 0;
        const x0 = mid - bar / 2, b = y0 + h;
        svg('path', { fill: color(s), 'pointer-events': 'none',
          d: `M${x0},${b}V${y0 + r}Q${x0},${y0} ${x0 + r},${y0}H${x0 + bar - r}Q${x0 + bar},${y0} ${x0 + bar},${y0 + r}V${b}Z` }, root);
      });
      hover.addEventListener('pointerenter', () => {
        hover.setAttribute('opacity', .55);
        tip.replaceChildren();
        const head = document.createElement('div');
        head.className = 'fw-semibold mb-1'; head.textContent = day;
        tip.append(head);
        data.services.forEach(s => {
          const row = document.createElement('div'), key = document.createElement('span'), val = document.createElement('span');
          row.className = 'd-flex align-items-center gap-2';
          key.className = 'key key-' + s.key;
          val.className = 'ms-auto'; val.textContent = num(s.values[i]);
          row.append(key, s.name, val);
          tip.append(row);
        });
        tip.hidden = false;
        const w = tip.offsetWidth;
        tip.style.left = (mid + w + 14 > W ? mid - w - 14 : mid + 14) + 'px';
      });
      hover.addEventListener('pointerleave', () => { hover.setAttribute('opacity', 0); tip.hidden = true; });
    });
    box.append(tip);
  }

  function drawShare() {
    const host = document.getElementById('shareChart');
    const total = data.services.reduce((sum, s) => sum + s.total, 0);
    const parts = data.services.filter(s => s.total);
    const R = 78, C = 2 * Math.PI * R, gap = parts.length > 1 ? 3 : 0;
    const top = parts.reduce((a, b) => (b.total > a.total ? b : a));
    const pct = s => { const p = s.total / total * 100; return (p > 99 && p < 100 ? '>99' : p > 0 && p < 1 ? '<1' : Math.round(p)) + '%'; };
    const root = svg('svg', { viewBox: '0 0 200 200', role: 'img',
      'aria-label': 'Share by check: ' + parts.map(s => s.name + ' ' + pct(s)).join(', ') }, host);
    let start = 0;
    parts.forEach(s => {
      const len = s.total / total * C;
      const arc = svg('circle', { cx: 100, cy: 100, r: R, fill: 'none', stroke: color(s), 'stroke-width': 26,
        'stroke-dasharray': `${Math.max(len - gap, 1)} ${C}`, 'stroke-dashoffset': -start, transform: 'rotate(-90 100 100)' }, root);
      svg('title', {}, arc, `${s.name}: ${num(s.total)} (${pct(s)})`);
      start += len;
    });
    svg('text', { x: 100, y: 95, 'text-anchor': 'middle', 'font-size': 14, fill: css.getPropertyValue('--text-2').trim() }, root, top.name);
    svg('text', { x: 100, y: 121, 'text-anchor': 'middle', 'font-size': 24, 'font-weight': 600, fill: css.getPropertyValue('--text').trim() }, root, pct(top));
  }

  drawShare();
  let width = 0;
  new ResizeObserver(() => { if (box.clientWidth !== width) { width = box.clientWidth; drawActivity(); } }).observe(box);
})();
