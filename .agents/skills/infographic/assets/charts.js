/* charts.js: a small dependency-free library for single-file infographic pages, exposed as window.IG.
   It reads the tokens in house.css, so a brand or dark mode needs no change here.

   Data and labels
     IG.data()                              parsed JSON from <script id="ig-data" type="application/json">
     IG.label(kind, id)                     plain name from data.labels[kind][id]; falls back to the id
     IG.stats.sum|mean|median|quantile(values[, q]) and IG.stats.extent(values); nulls are skipped

   Formatting (locale from data.meta.locale, then <html lang>, then en-US; missing values print "n/a")
     IG.fmt.num(v, dp = 0)                  1,234
     IG.fmt.pct(fraction, dp = 0)           41%
     IG.fmt.money(v, {currency, dp})        $4.55, $1,200
     IG.fmt.compact(v, dp = 1)              1.2K, 3.4M
     IG.fmt.delta(v, {pct, dp, unit})       +12%, -3 (true minus sign), 0
     IG.fmt.date(d, style = "short")        "Mar 3"; styles short, long, month, monthYear, iso
     IG.fmt.week(d, style = "short")        "Week of Mar 3"
     IG.fmt.ord(n)                          1st, 2nd, 3rd (English)

   Scales and axes
     IG.ticks(lo, hi, count = 5)            nice round tick values covering lo..hi
     IG.scale.linear(domain, range)         fn(v); .invert(px), .ticks(n), .nice(n), .domain(), .range()
     IG.scale.band(keys, range, {padding})  fn(key) = band start; .bandwidth, .step, .keys
     IG.scale.time(domain, range)           fn(date); .invert(px), .ticks(n) as Dates (days, weeks or months)
     IG.toDate(d)                           Date from a Date, epoch ms or "YYYY-MM-DD" (UTC)
     IG.axis.left(parent, y, {x0, x1, ticks, format, title, base})   y ticks and gridlines
     IG.axis.bottom(parent, x, {y, y0, ticks, format, title})        x ticks, skipping labels that collide

   DOM
     IG.svg(tag, attrs, parent)             SVG element; attrs.text sets its text
     IG.el(tag, attrs, children)            HTML element; on* functions become listeners, children may nest
     IG.frame(host, height, label)          clears host, appends an svg.ig-chart sized to the host; returns svg
     IG.boxOf(node)                         {x, y, w, h} of an SVG node, for collision lists
     IG.esc(text)                           HTML-escaped text
     IG.redraw(fn)                          runs fn on width changes and theme changes; returns fn

   Theme and color
     IG.theme.init(root)                    wires [data-ig-theme="auto|light|dark"] buttons (done on load)
     IG.theme.get() / set(mode) / isDark()  mode is auto, light or dark; sets html[data-theme]; memory only
     IG.theme.onChange(fn)                  fn(isDark) after any change, system or manual; returns unsubscribe
     IG.color.cat(i)                        "var(--ig-cat-N)" for slot i (0-based); slots past 8 get --ig-neutral
     IG.color.seq(t)                        color for t in 0..1 on the sequential ramp (0 worst, 1 best)
     IG.color.div(t)                        color for t in -1..1 on the diverging ramp
     IG.color.token(name)                   resolved "rgb(...)" of a token such as "--ig-ink"
     IG.color.onFill(color)                 the text token that reads best on a fill
     IG.color.gradient(dir = "90deg")       CSS gradient of the sequential ramp, for legends

   State and filters
     IG.state.init(defaults, {hash = true}) linked-view store, optionally mirrored to location.hash
     IG.state.get(key) / set(key, v | patch) / toggle(key, v) / reset() / isDefault()
     IG.state.subscribe(fn)                 fn(state, changedKeys); returns unsubscribe
     IG.showing(el, parts, onClear, opts)   renders "Showing: ... · Clear"; opts {count, empty, dirty}

   Marks and helpers
     IG.tiles(el, tiles, {onClick, selected})          fact tiles from [{id, value, label, note}]
     IG.tooltip.show(evt, content) / hide() / bind(node, fn)   content: text, Node or {title, rows, foot}
     IG.hit(parent, shape, {tip, onClick, label})      transparent hit target at least 24 px across
     IG.crosshair(svg, opts)                           vertical readout across line series; returns {hide, at}
     IG.annotate(svg, {x, y, text, dx, dy, width, avoid, notes})   note with leader, or numbered marker
     IG.endLabels(svg, items, {x, gap, top, bottom, maxShift})    direct labels at line ends, nudged apart
     IG.sparkline(parent, values, {width, height, color, dot})    small inline line
     IG.brush(svg, {x, n, range, top, bottom, values, minLen, onChange, label})  range strip; returns {set, get}

   Tables
     IG.table(el, {columns, rows, sort, onRow, isOn})   sortable table; returns {update(rows), sort(key, dir)}
     IG.tableView(details, columns, rows)               fills a "Show these numbers as a table" disclosure

   Grids and scores
     IG.normalize(values, {better = "higher"})          0..1 with 1 always the best value shown
     IG.heat.t(v, min, max, better)                     one value on that scale
     IG.heat.blend(rows, metrics)                       average of normalized metrics per row
     IG.heat.cell(parent, {x, y, width, height, t, text, tip, onClick, label})
     IG.heat.legend(el, {low, high})                    ramp key from the worst to the best label

   Story, panels, notes
     IG.steps({root, nav, staticBox, onStep, drawStatic})  scroll-step controller; returns {go, current}
     IG.panel({onClose})                    side panel; returns {open(content, {title, kicker}), close, isOpen}
     IG.simNote(meta)                       fills [data-ig="simulated-note"] when meta.simulated, else hides it
     IG.errors.list() / add(text)           errors collected into a hidden <pre id="ig-page-errors">
     IG.reducedMotion()                     true for prefers-reduced-motion or a ?static query
*/
(function () {
  'use strict';
  const IG = (window.IG = window.IG || {});
  const NS = 'http://www.w3.org/2000/svg';
  const MINUS = '−';
  const root = document.documentElement;
  const isNum = (v) => v !== null && v !== undefined && v !== '' && Number.isFinite(+v);
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

  /* ---------------------------------------------------------------- errors */

  const errs = [];
  function errBox() {
    let p = document.getElementById('ig-page-errors');
    if (!p && document.body) document.body.appendChild((p = Object.assign(document.createElement('pre'), { id: 'ig-page-errors', hidden: true })));
    if (p) p.textContent = errs.join('\n');
    return p;
  }
  function addError(text) { errs.push(String(text)); errBox(); }
  window.addEventListener('error', (e) => { if (!e.target || e.target === window) addError('error: ' + e.message + (e.lineno ? ' at line ' + e.lineno : '')); });
  window.addEventListener('unhandledrejection', (e) => addError('unhandled rejection: ' + ((e.reason && e.reason.message) || e.reason)));
  IG.errors = { list: () => errs.slice(), add: addError };

  /* ---------------------------------------------------------------- data and stats */

  let DATA;
  IG.data = function () {
    if (DATA === undefined) {
      const n = document.getElementById('ig-data');
      DATA = n && n.textContent.trim() ? JSON.parse(n.textContent) : {};
    }
    return DATA;
  };
  IG.label = function (kind, id) {
    const labels = IG.data().labels || {};
    const map = labels[kind];
    if (map && typeof map === 'object' && map[id] !== undefined) return map[id];
    return id === undefined ? String(kind) : String(id);
  };
  const clean = (a) => a.filter(isNum).map(Number);
  IG.stats = {
    sum: (a) => clean(a).reduce((s, v) => s + v, 0),
    mean: (a) => { const b = clean(a); return b.length ? b.reduce((s, v) => s + v, 0) / b.length : null; },
    quantile(a, q) {
      const s = clean(a).sort((x, y) => x - y);
      if (!s.length) return null;
      const p = (s.length - 1) * q, lo = Math.floor(p), hi = Math.ceil(p);
      return s[lo] + (s[hi] - s[lo]) * (p - lo);
    },
    median: (a) => IG.stats.quantile(a, 0.5),
    extent: (a) => { const b = clean(a); return b.length ? [Math.min(...b), Math.max(...b)] : [0, 0]; },
  };

  /* ---------------------------------------------------------------- formatting */

  const nfCache = {};
  function locale() {
    const m = IG.data().meta;
    return (m && m.locale) || root.lang || 'en-US';
  }
  function nf(opts) {
    const k = locale() + JSON.stringify(opts);
    return nfCache[k] || (nfCache[k] = new Intl.NumberFormat(locale(), opts));
  }
  const MISSING = 'n/a';
  IG.toDate = function (d) {
    if (d instanceof Date) return d;
    if (typeof d === 'number') return new Date(d);
    const m = /^(\d{4})-(\d{2})(?:-(\d{2}))?/.exec(String(d));
    return m ? new Date(Date.UTC(+m[1], +m[2] - 1, m[3] ? +m[3] : 1)) : new Date(d);
  };
  const DATE_STYLES = {
    short: { month: 'short', day: 'numeric' },
    long: { month: 'long', day: 'numeric', year: 'numeric' },
    month: { month: 'short' },
    monthYear: { month: 'short', year: 'numeric' },
  };
  IG.fmt = {
    num: (v, dp = 0) => (isNum(v) ? nf({ minimumFractionDigits: dp, maximumFractionDigits: dp }).format(+v).replace('-', MINUS) : MISSING),
    pct: (v, dp = 0) => (isNum(v) ? nf({ style: 'percent', minimumFractionDigits: dp, maximumFractionDigits: dp }).format(+v).replace('-', MINUS) : MISSING),
    money(v, o = {}) {
      if (!isNum(v)) return MISSING;
      const dp = o.dp !== undefined ? o.dp : Math.abs(v) < 100 ? 2 : 0;
      return nf({ style: 'currency', currency: o.currency || 'USD', minimumFractionDigits: dp, maximumFractionDigits: dp }).format(+v).replace('-', MINUS);
    },
    compact: (v, dp = 1) => (isNum(v) ? nf({ notation: 'compact', maximumFractionDigits: dp }).format(+v).replace('-', MINUS) : MISSING),
    delta(v, o = {}) {
      if (!isNum(v)) return MISSING;
      const dp = o.dp || 0;
      const r = +(+v * (o.pct ? 100 : 1)).toFixed(dp);
      const body = nf({ minimumFractionDigits: dp, maximumFractionDigits: dp }).format(Math.abs(r));
      return (r > 0 ? '+' : r < 0 ? MINUS : '') + body + (o.pct ? '%' : o.unit || '');
    },
    date(d, style = 'short') {
      if (d === null || d === undefined || d === '') return MISSING;
      const dt = IG.toDate(d);
      if (style === 'iso') return dt.toISOString().slice(0, 10);
      return new Intl.DateTimeFormat(locale(), Object.assign({ timeZone: 'UTC' }, DATE_STYLES[style] || DATE_STYLES.short)).format(dt);
    },
    week: (d, style = 'short') => 'Week of ' + IG.fmt.date(d, style),
    ord(n) {
      const t = n % 100;
      return n + (t >= 11 && t <= 13 ? 'th' : { 1: 'st', 2: 'nd', 3: 'rd' }[n % 10] || 'th');
    },
  };

  /* ---------------------------------------------------------------- scales and axes */

  IG.ticks = function (lo, hi, count = 5) {
    if (!isNum(lo) || !isNum(hi)) return [0, 1];
    if (lo > hi) [lo, hi] = [hi, lo];
    const span = hi - lo || Math.abs(hi) || 1, raw = span / Math.max(1, count);
    const mag = Math.pow(10, Math.floor(Math.log10(raw)));
    const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw);
    const a = Math.floor(lo / step) * step, b = Math.ceil(hi / step) * step;
    const out = [];
    for (let v = a; v <= b + step / 2; v += step) out.push(+v.toFixed(10));
    return out.length > 1 ? out : [a, a + step];
  };
  function linear(domain, range) {
    const [d0, d1] = domain, [r0, r1] = range;
    const f = (v) => r0 + (d1 === d0 ? 0.5 : (v - d0) / (d1 - d0)) * (r1 - r0);
    f.invert = (p) => d0 + (r1 === r0 ? 0 : (p - r0) / (r1 - r0)) * (d1 - d0);
    f.domain = () => [d0, d1];
    f.range = () => [r0, r1];
    f.ticks = (n = 5) => IG.ticks(d0, d1, n).filter((t) => t >= Math.min(d0, d1) - 1e-9 && t <= Math.max(d0, d1) + 1e-9);
    f.nice = (n = 5) => { const t = IG.ticks(d0, d1, n); return linear(d0 <= d1 ? [t[0], t[t.length - 1]] : [t[t.length - 1], t[0]], [r0, r1]); };
    return f;
  }
  function band(keys, range, o = {}) {
    const pad = o.padding !== undefined ? o.padding : 0.2, n = keys.length;
    const [r0, r1] = range;
    const step = (r1 - r0) / Math.max(1, n + pad);
    const idx = new Map(keys.map((k, i) => [k, i]));
    const f = (k) => r0 + step * pad + step * (idx.has(k) ? idx.get(k) : 0);
    f.bandwidth = step * (1 - pad);
    f.step = step;
    f.keys = keys.slice();
    return f;
  }
  function time(domain, range) {
    const t0 = +IG.toDate(domain[0]), t1 = +IG.toDate(domain[1]);
    const lin = linear([t0, t1], range);
    const f = (d) => lin(+IG.toDate(d));
    f.invert = (p) => new Date(lin.invert(p));
    f.domain = () => [new Date(t0), new Date(t1)];
    f.range = lin.range;
    f.ticks = (n = 6) => {
      const days = (t1 - t0) / 864e5, out = [];
      const d = new Date(t0);
      if (days > 120) {
        const every = Math.max(1, Math.ceil(days / 30.4 / n));
        let m = new Date(Date.UTC(d.getUTCFullYear(), d.getUTCMonth() + (d.getUTCDate() > 1 ? 1 : 0), 1));
        while (+m <= t1) {
          if (m.getUTCMonth() % every === 0 || every === 1) out.push(m);
          m = new Date(Date.UTC(m.getUTCFullYear(), m.getUTCMonth() + 1, 1));
        }
      } else {
        const stepDays = days > 21 ? 7 * Math.max(1, Math.ceil(days / 7 / n)) : Math.max(1, Math.ceil(days / n));
        for (let t = t0; t <= t1; t += stepDays * 864e5) out.push(new Date(t));
      }
      return out;
    };
    return f;
  }
  IG.scale = { linear, band, time };

  const estWidth = (s, px = 6.6) => String(s).length * px;
  IG.axis = {
    left(parent, y, o = {}) {
      const g = IG.svg('g', { class: 'ig-axis' }, parent);
      const ticks = Array.isArray(o.ticks) ? o.ticks : y.ticks(o.ticks || 5);
      const fmt = o.format || ((v) => IG.fmt.num(v, Math.abs(v) < 10 && v % 1 ? 1 : 0));
      const x0 = o.x0 || 0, x1 = o.x1 !== undefined ? o.x1 : x0;
      const base = o.base !== undefined ? o.base : 0;
      ticks.forEach((v) => {
        if (x1 > x0) IG.svg('line', { x1: x0, x2: x1, y1: y(v), y2: y(v), class: v === base ? 'ig-axis-line' : 'ig-grid' }, g);
        IG.svg('text', { x: x0 - 7, y: y(v) + 4, 'text-anchor': 'end', class: 'ig-tick', text: fmt(v) }, g);
      });
      if (o.title) IG.svg('text', { x: x0 - 7, y: Math.min(...y.range()) - 10, class: 'ig-axis-title', text: o.title }, g);
      return g;
    },
    bottom(parent, x, o = {}) {
      const g = IG.svg('g', { class: 'ig-axis' }, parent);
      const ticks = Array.isArray(o.ticks) ? o.ticks : x.ticks(o.ticks || 6);
      const fmt = o.format || ((v) => (v instanceof Date ? IG.fmt.date(v, 'month') : IG.fmt.num(v)));
      const y = o.y || 0;
      const [r0, r1] = x.range();
      IG.svg('line', { x1: Math.min(r0, r1), x2: Math.max(r0, r1), y1: y, y2: y, class: 'ig-axis-line' }, g);
      let lastRight = -Infinity;
      ticks.forEach((v) => {
        const px = x(v), label = fmt(v), w = estWidth(label);
        if (o.y0 !== undefined) IG.svg('line', { x1: px, x2: px, y1: o.y0, y2: y, class: 'ig-grid' }, g);
        IG.svg('line', { x1: px, x2: px, y1: y, y2: y + 5, class: 'ig-axis-line' }, g);
        if (px - w / 2 < lastRight + 6) return;
        IG.svg('text', { x: px, y: y + 18, 'text-anchor': 'middle', class: 'ig-tick', text: label }, g);
        lastRight = px + w / 2;
      });
      if (o.title) IG.svg('text', { x: Math.max(r0, r1), y: y + 34, 'text-anchor': 'end', class: 'ig-axis-title', text: o.title }, g);
      return g;
    },
  };

  /* ---------------------------------------------------------------- DOM helpers */

  IG.svg = function (tag, attrs, parent) {
    const n = document.createElementNS(NS, tag);
    for (const k in attrs || {}) {
      const v = attrs[k];
      if (v === undefined || v === null || v === false) continue;
      if (k === 'text') n.textContent = v;
      else n.setAttribute(k, v);
    }
    if (parent) parent.appendChild(n);
    return n;
  };
  function append(n, kids) {
    if (kids === undefined || kids === null || kids === false) return;
    if (Array.isArray(kids)) kids.forEach((k) => append(n, k));
    else n.appendChild(kids instanceof Node ? kids : document.createTextNode(String(kids)));
  }
  IG.el = function (tag, attrs, children) {
    const n = document.createElement(tag);
    for (const k in attrs || {}) {
      const v = attrs[k];
      if (v === undefined || v === null || v === false) continue;
      if (k === 'class') n.className = v;
      else if (k === 'text') n.textContent = v;
      else if (k === 'style' && typeof v === 'object') Object.assign(n.style, v);
      else if (k === 'dataset') Object.assign(n.dataset, v);
      else if (k.startsWith('on') && typeof v === 'function') n.addEventListener(k.slice(2).toLowerCase(), v);
      else n.setAttribute(k, v === true ? '' : v);
    }
    append(n, children);
    return n;
  };
  IG.esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  IG.frame = function (host, height, label) {
    host.textContent = '';
    const w = Math.max(280, Math.round(host.clientWidth || 900));
    return IG.svg('svg', { class: 'ig-chart', width: w, height, viewBox: `0 0 ${w} ${height}`, role: 'img', 'aria-label': label }, host);
  };
  IG.boxOf = function (node) {
    try { const b = node.getBBox(); return { x: b.x, y: b.y, w: b.width, h: b.height }; } catch (e) { return { x: 0, y: 0, w: 0, h: 0 }; }
  };
  function viewSize(svg) {
    const vb = svg.viewBox && svg.viewBox.baseVal;
    if (vb && vb.width) return { x: vb.x, y: vb.y, w: vb.width, h: vb.height };
    return { x: 0, y: 0, w: +svg.getAttribute('width') || svg.clientWidth, h: +svg.getAttribute('height') || svg.clientHeight };
  }
  function svgPoint(svg, e) {
    const b = svg.getBoundingClientRect(), v = viewSize(svg);
    return { x: v.x + (e.clientX - b.left) * (v.w / (b.width || 1)), y: v.y + (e.clientY - b.top) * (v.h / (b.height || 1)) };
  }

  const redraws = new Set();
  let lastW = window.innerWidth, rt = 0;
  window.addEventListener('resize', () => {
    if (window.innerWidth === lastW) return;
    lastW = window.innerWidth;
    clearTimeout(rt);
    rt = setTimeout(() => redraws.forEach((fn) => fn()), 120);
  });
  IG.redraw = (fn) => { redraws.add(fn); return fn; };

  /* ---------------------------------------------------------------- theme and color */

  const darkMq = window.matchMedia('(prefers-color-scheme: dark)');
  const themeFns = new Set();
  let colorCache = {};
  IG.theme = {
    get: () => root.getAttribute('data-theme') || 'auto',
    isDark() { const t = IG.theme.get(); return t === 'dark' || (t !== 'light' && darkMq.matches); },
    set(mode) {
      if (mode === 'light' || mode === 'dark') root.setAttribute('data-theme', mode);
      else root.removeAttribute('data-theme');
    },
    onChange: (fn) => { themeFns.add(fn); return () => themeFns.delete(fn); },
    init(scope) {
      (scope || document).querySelectorAll('[data-ig-theme]').forEach((b) => {
        if (b.__igTheme) return;
        b.__igTheme = true;
        b.addEventListener('click', () => IG.theme.set(b.dataset.igTheme));
      });
      syncThemeButtons();
    },
  };
  function syncThemeButtons() {
    const t = IG.theme.get();
    document.querySelectorAll('[data-ig-theme]').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.igTheme === t)));
  }
  let lastTheme = IG.theme.get() + IG.theme.isDark();
  function themeChanged() {
    const key = IG.theme.get() + IG.theme.isDark();
    if (key === lastTheme) return;
    lastTheme = key;
    colorCache = {};
    syncThemeButtons();
    const dark = IG.theme.isDark();
    themeFns.forEach((fn) => fn(dark));
    redraws.forEach((fn) => fn());
  }
  darkMq.addEventListener('change', themeChanged);
  new MutationObserver(themeChanged).observe(root, { attributes: true, attributeFilter: ['data-theme'] });

  let probe = null;
  function parseColor(str) {
    const m = /^#([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(str);
    if (m) {
      const h = m[1].length === 3 ? m[1].replace(/./g, '$&$&') : m[1];
      return [0, 2, 4].map((i) => parseInt(h.slice(i, i + 2), 16));
    }
    // Any other CSS color: paint one pixel and read it back as sRGB.
    if (!probe) probe = document.createElement('canvas').getContext('2d', { willReadFrequently: true });
    probe.clearRect(0, 0, 1, 1);
    probe.fillStyle = '#000';
    probe.fillStyle = str;
    probe.fillRect(0, 0, 1, 1);
    return Array.from(probe.getImageData(0, 0, 1, 1).data.slice(0, 3));
  }
  function tokenRgb(name) {
    name = name.startsWith('--') ? name : '--' + name;
    if (!colorCache[name]) {
      const raw = getComputedStyle(root).getPropertyValue(name).trim();
      colorCache[name] = parseColor(raw || '#808080');
    }
    return colorCache[name];
  }
  function anyRgb(c) {
    const v = /^var\((--[\w-]+)\)$/.exec(String(c).trim());
    return v ? tokenRgb(v[1]) : parseColor(String(c));
  }
  const rgbStr = (c) => `rgb(${c.map(Math.round).join(',')})`;
  const mixRgb = (a, b, t) => a.map((x, i) => x + (b[i] - x) * t);
  function lum(c) {
    const l = c.map((v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); });
    return 0.2126 * l[0] + 0.7152 * l[1] + 0.0722 * l[2];
  }
  const contrast = (a, b) => { const x = lum(a), y = lum(b); return (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05); };
  function ramp(names, t) {
    t = clamp(t, 0, 1) * (names.length - 1);
    const i = Math.min(names.length - 2, Math.floor(t));
    return rgbStr(mixRgb(tokenRgb(names[i]), tokenRgb(names[i + 1]), t - i));
  }
  const SEQ = [0, 1, 2, 3, 4, 5, 6].map((i) => '--ig-seq-' + i);
  IG.color = {
    cat: (i) => (i >= 0 && i < 8 ? `var(--ig-cat-${i + 1})` : 'var(--ig-neutral)'),
    seq: (t) => (isNum(t) ? ramp(SEQ, +t) : rgbStr(tokenRgb('--ig-sunk'))),
    div: (t) => (isNum(t) ? (t < 0 ? ramp(['--ig-div-mid', '--ig-div-neg'], -t) : ramp(['--ig-div-mid', '--ig-div-pos'], +t)) : rgbStr(tokenRgb('--ig-sunk'))),
    token: (name) => rgbStr(tokenRgb(name)),
    onFill(color) {
      const c = anyRgb(color);
      return contrast(c, tokenRgb('--ig-ink')) >= contrast(c, tokenRgb('--ig-sheet')) ? 'var(--ig-ink)' : 'var(--ig-sheet)';
    },
    gradient: (dir = '90deg') => `linear-gradient(${dir}, ${SEQ.map((n) => `var(${n})`).join(', ')})`,
  };

  /* ---------------------------------------------------------------- state */

  IG.state = (function () {
    let defaults = {}, cur = {}, useHash = false;
    const subs = new Set();
    const copy = (o) => JSON.parse(JSON.stringify(o));
    const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
    function coerce(v, d) {
      if (Array.isArray(d)) {
        if (v === '') return [];
        const parts = v.split(',');
        return d.length && typeof d[0] === 'number' ? parts.map(Number) : parts;
      }
      if (typeof d === 'number') return isNum(v) ? +v : d;
      if (typeof d === 'boolean') return v === '1' || v === 'true';
      return v === '' && d === null ? null : v;
    }
    const encode = (v) => (Array.isArray(v) ? v.join(',') : typeof v === 'boolean' ? (v ? '1' : '0') : v === null ? '' : String(v));
    function parse(str) {
      const s = String(str || '').replace(/^[#?]/, '');
      if (s.indexOf('=') < 0) return null;
      const out = {};
      s.split('&').forEach((p) => {
        const i = p.indexOf('=');
        if (i < 0) return;
        const k = decodeURIComponent(p.slice(0, i));
        if (k in defaults) out[k] = coerce(decodeURIComponent(p.slice(i + 1)), defaults[k]);
      });
      return out;
    }
    function write() {
      if (!useHash) return;
      const h = location.hash;
      if (h && h.indexOf('=') < 0) return; // leave other hashes, such as #step-3, alone
      const parts = Object.keys(defaults).filter((k) => !same(cur[k], defaults[k]))
        .map((k) => encodeURIComponent(k) + '=' + encodeURIComponent(encode(cur[k])).replace(/%2C/g, ','));
      const next = parts.length ? '#' + parts.join('&') : '';
      if (next === h) return;
      try { history.replaceState(history.state, '', next || location.pathname + location.search); } catch (e) { /* some file: URLs refuse */ }
    }
    function apply(patch) {
      const changed = Object.keys(patch).filter((k) => k in defaults && !same(cur[k], patch[k]));
      if (!changed.length) return;
      changed.forEach((k) => { cur[k] = copy(patch[k]); });
      write();
      const snap = copy(cur);
      subs.forEach((fn) => fn(snap, changed));
    }
    function fromUrl(str) {
      const p = parse(str);
      if (p) apply(Object.assign(copy(defaults), p));
    }
    const api = {
      init(defs, o = {}) {
        defaults = copy(defs);
        cur = copy(defs);
        useHash = o.hash !== false;
        Object.assign(cur, parse(location.search) || {}, parse(location.hash) || {});
        return api;
      },
      get: (k) => (k === undefined ? copy(cur) : copy(cur[k])),
      set(k, v) { apply(typeof k === 'object' ? k : { [k]: v }); },
      toggle(k, v) {
        const a = (cur[k] || []).slice(), i = a.indexOf(v);
        if (i >= 0) a.splice(i, 1); else a.push(v);
        apply({ [k]: a });
      },
      reset: () => apply(copy(defaults)),
      isDefault: () => same(cur, defaults),
      subscribe: (fn) => { subs.add(fn); return () => subs.delete(fn); },
    };
    window.addEventListener('hashchange', () => fromUrl(location.hash));
    window.addEventListener('ig:state', (e) => fromUrl(e.detail));
    return api;
  })();

  IG.showing = function (el, parts, onClear, o = {}) {
    el.textContent = '';
    el.classList.add('ig-showing');
    if (o.count) { el.appendChild(IG.el('b', {}, o.count)); el.appendChild(document.createTextNode('. ')); }
    el.appendChild(document.createTextNode('Showing: '));
    if (!parts || !parts.length) el.appendChild(IG.el('b', {}, o.empty || 'everything'));
    else parts.forEach((p, i) => {
      if (i) el.appendChild(document.createTextNode(', '));
      if (typeof p === 'string') el.appendChild(IG.el('b', {}, p));
      else el.appendChild(IG.el('span', {}, [p.label ? p.label + ': ' : '', IG.el('b', {}, p.value)]));
    });
    el.appendChild(IG.el('span', { class: 'ig-sep', 'aria-hidden': 'true' }, '·'));
    const clear = onClear || (() => IG.state.reset());
    const dirty = o.dirty !== undefined ? o.dirty : onClear ? !!(parts && parts.length) : !IG.state.isDefault();
    el.appendChild(IG.el('button', { type: 'button', class: 'ig-linkbtn', disabled: !dirty, onclick: clear }, 'Clear'));
  };

  /* ---------------------------------------------------------------- tiles */

  IG.tiles = function (el, tiles, o = {}) {
    el.textContent = '';
    el.classList.add('ig-tiles');
    (tiles || []).forEach((t) => {
      const tag = o.onClick ? 'button' : 'div';
      const kids = [IG.el('span', { class: 'ig-tile-k' }, t.label), IG.el('span', { class: 'ig-tile-v' }, t.value)];
      if (t.note) kids.push(IG.el('span', { class: 'ig-tile-l' }, t.note));
      el.appendChild(IG.el(tag, {
        class: 'ig-tile', type: o.onClick ? 'button' : null,
        'aria-pressed': o.onClick ? String(o.selected === t.id) : null,
        onclick: o.onClick ? () => o.onClick(t) : null,
      }, kids));
    });
  };

  /* ---------------------------------------------------------------- tooltip and hit targets */

  let tipEl = null;
  function tipNode() {
    if (!tipEl) {
      tipEl = IG.el('div', { class: 'ig-tip', role: 'tooltip', hidden: true });
      document.body.appendChild(tipEl);
    }
    return tipEl;
  }
  function fillTip(t, c) {
    t.textContent = '';
    if (c instanceof Node) { t.appendChild(c); return; }
    if (typeof c !== 'object' || c === null) { t.textContent = String(c); return; }
    if (c.title) t.appendChild(IG.el('div', { class: 'ig-tip-title' }, c.title));
    if (c.rows && c.rows.length) {
      const tb = IG.el('table');
      c.rows.forEach((r) => {
        const sw = r[2] ? IG.el('span', { class: 'ig-sw ig-sw-line', style: { background: r[2], marginRight: '6px' } }) : null;
        tb.appendChild(IG.el('tr', {}, [IG.el('td', { class: 'ig-tip-v' }, r[1]), IG.el('td', {}, [sw, r[0]]),
          r[3] ? IG.el('td', { class: 'ig-tip-x' }, r[3]) : null]));
      });
      t.appendChild(tb);
    }
    if (c.foot) t.appendChild(IG.el('div', { class: 'ig-tip-foot' }, c.foot));
  }
  IG.tooltip = {
    show(ev, content) {
      const t = tipNode();
      fillTip(t, content);
      t.hidden = false;
      const r = t.getBoundingClientRect();
      let x, y;
      if (ev && ev.clientX !== undefined) { x = ev.clientX + 16; y = ev.clientY + 14; }
      else { const b = ev.target.getBoundingClientRect(); x = b.left; y = b.bottom + 8; }
      if (x + r.width > innerWidth - 8) x = Math.max(8, (ev.clientX !== undefined ? ev.clientX - 16 : innerWidth) - r.width);
      if (y + r.height > innerHeight - 8) y = Math.max(8, (ev.clientY !== undefined ? ev.clientY - 14 : innerHeight - 8) - r.height);
      t.style.left = x + 'px';
      t.style.top = y + 'px';
    },
    hide() { if (tipEl) tipEl.hidden = true; },
    bind(node, fn) {
      node.addEventListener('pointermove', (e) => IG.tooltip.show(e, fn(e)));
      node.addEventListener('pointerleave', IG.tooltip.hide);
      node.addEventListener('focus', (e) => IG.tooltip.show({ target: node }, fn(e)));
      node.addEventListener('blur', IG.tooltip.hide);
      return node;
    },
  };
  window.addEventListener('scroll', () => IG.tooltip.hide(), { passive: true });

  // Makes an SVG or HTML node act as a button: focusable, Enter and Space click it.
  function press(n, fn) {
    n.setAttribute('tabindex', '0');
    n.setAttribute('role', 'button');
    n.addEventListener('click', fn);
    n.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); fn(e); } });
  }
  IG.hit = function (parent, shape, o = {}) {
    let n;
    if (shape.r !== undefined) n = IG.svg('circle', { cx: shape.cx, cy: shape.cy, r: Math.max(12, shape.r + 4), class: 'ig-hit' }, parent);
    else {
      const w = Math.max(24, shape.width), h = Math.max(24, shape.height);
      n = IG.svg('rect', { x: shape.x - (w - shape.width) / 2, y: shape.y - (h - shape.height) / 2, width: w, height: h, class: 'ig-hit' }, parent);
    }
    if (o.label) n.setAttribute('aria-label', o.label);
    if (o.tip) IG.tooltip.bind(n, o.tip);
    if (o.onClick) press(n, o.onClick);
    return n;
  };

  /* ---------------------------------------------------------------- crosshair */

  // opts: {x(i) -> px, y(v) -> px, range: [a, b] of indices, top, bottom, series: [{name, color, values}],
  //        format(v), title(i), foot(i), onMove(i), onClick(i, nearestSeriesOrNull)}
  IG.crosshair = function (svg, o) {
    const [a, b] = o.range;
    const g = IG.svg('g', { class: 'ig-crosshair', opacity: 0, 'pointer-events': 'none' }, svg);
    const line = IG.svg('line', { y1: o.top, y2: o.bottom }, g);
    const dots = o.series.map((s) => IG.svg('circle', { r: 4, fill: s.color }, g));
    const fmt = o.format || ((v) => IG.fmt.num(v));
    const step = b > a ? o.x(a + 1) - o.x(a) : 1;
    const indexAt = (px) => clamp(Math.round(a + (px - o.x(a)) / step), a, b);
    function at(i) {
      g.setAttribute('opacity', 1);
      line.setAttribute('x1', o.x(i));
      line.setAttribute('x2', o.x(i));
      o.series.forEach((s, k) => { const v = s.values[i]; dots[k].setAttribute('cx', o.x(i)); dots[k].setAttribute('cy', isNum(v) ? o.y(v) : -99); });
    }
    function hide() { g.setAttribute('opacity', 0); IG.tooltip.hide(); if (o.onMove) o.onMove(null); }
    svg.addEventListener('pointermove', (e) => {
      const p = svgPoint(svg, e);
      if (p.x < o.x(a) - step / 2 - 4 || p.x > o.x(b) + step / 2 + 4) { hide(); return; }
      const i = indexAt(p.x);
      at(i);
      const rows = o.series.filter((s) => isNum(s.values[i])).sort((p1, p2) => p2.values[i] - p1.values[i]).map((s) => [s.name, fmt(s.values[i]), s.color]);
      IG.tooltip.show(e, { title: o.title ? o.title(i) : String(i), rows, foot: o.foot ? o.foot(i) : '' });
      if (o.onMove) o.onMove(i);
    });
    svg.addEventListener('pointerleave', hide);
    if (o.onClick) svg.addEventListener('click', (e) => {
      const p = svgPoint(svg, e), i = indexAt(p.x);
      let best = null, bd = 22;
      o.series.forEach((s) => { const v = s.values[i]; if (isNum(v) && Math.abs(o.y(v) - p.y) < bd) { bd = Math.abs(o.y(v) - p.y); best = s; } });
      o.onClick(i, best);
    });
    return { at, hide };
  };

  /* ---------------------------------------------------------------- annotations */

  const overlaps = (p, q) => p.x < q.x + q.w && q.x < p.x + p.w && p.y < q.y + q.h && q.y < p.y + p.h;
  // Avoid entries: boxes {x, y, w, h}, points [x, y], or polylines [[x, y], ...] (sampled every 6 px).
  function asBoxes(b) {
    if (!Array.isArray(b)) return [b];
    if (!Array.isArray(b[0])) return [{ x: b[0] - 3, y: b[1] - 3, w: 6, h: 6 }];
    const out = [];
    b.forEach((p, i) => {
      const q = b[i + 1] || p, steps = Math.max(1, Math.ceil(Math.hypot(q[0] - p[0], q[1] - p[1]) / 6));
      for (let k = 0; k < steps; k++) out.push({ x: p[0] + (q[0] - p[0]) * k / steps - 2, y: p[1] + (q[1] - p[1]) * k / steps - 2, w: 4, h: 4 });
    });
    return out;
  }
  function wrapLines(svg, text, width, cls) {
    if (Array.isArray(text)) return text;
    const t = IG.svg('text', { class: cls, x: -9999, y: -9999 }, svg);
    const measure = (s) => { t.textContent = s; return t.getComputedTextLength() || estWidth(s); };
    const lines = [];
    let line = '';
    String(text).split(/\s+/).forEach((w) => {
      const next = line ? line + ' ' + w : w;
      if (line && measure(next) > width) { lines.push(line); line = w; } else line = next;
    });
    if (line) lines.push(line);
    t.remove();
    return lines;
  }
  function notesList(svg) {
    if (svg.__igNotes && svg.__igNotes.isConnected) return svg.__igNotes;
    const ol = IG.el('ol', { class: 'ig-ann-list' });
    if (svg.parentNode) svg.parentNode.insertBefore(ol, svg.nextSibling);
    svg.__igNotes = ol;
    return ol;
  }
  IG.annotate = function (svg, o) {
    const LH = 15, x = o.x, y = o.y;
    const bounds = o.bounds || (() => { const v = viewSize(svg); return { x0: v.x, y0: v.y, x1: v.x + v.w, y1: v.y + v.h }; })();
    const lines = wrapLines(svg, o.text, o.width || 190, 'ig-ann ig-ann-b');
    const probeText = IG.svg('text', { class: 'ig-ann ig-ann-b', x: -9999, y: -9999 }, svg);
    const w = Math.max(...lines.map((l) => { probeText.textContent = l; return probeText.getComputedTextLength() || estWidth(l); }));
    probeText.remove();
    const h = lines.length * LH;
    const avoid = (o.avoid || []).flatMap(asBoxes).concat(svg.__igBoxes || []);
    const dy = o.dy !== undefined ? o.dy : -28, dx = o.dx || 0;
    const tries = [];
    [dy, -dy, dy * 2, -dy * 2, dy * 3, -dy * 3, dy * 4, -dy * 4].forEach((off) => tries.push({ dx, off }));
    tries.push({ side: 1 }, { side: -1 });
    let box = null;
    for (const c of tries) {
      let b;
      if (c.side) b = { x: c.side > 0 ? x + 12 : x - 12 - w, y: y - h / 2, w, h };
      else {
        const top = c.off < 0 ? y + c.off + 4 - h : y + c.off - 11;
        b = { x: clamp(x + c.dx - w / 2, bounds.x0 + 2, bounds.x1 - 2 - w), y: top, w, h };
      }
      const pad = { x: b.x - 3, y: b.y - 2, w: b.w + 6, h: b.h + 4 };
      const inside = b.x >= bounds.x0 && b.x + b.w <= bounds.x1 && b.y >= bounds.y0 && b.y + b.h <= bounds.y1;
      if (inside && !avoid.some((q) => overlaps(pad, q))) { box = b; break; }
    }
    if (!box) {
      // No room: number the mark and list the note under the chart.
      const ol = o.notes || notesList(svg);
      const n = ol.children.length + 1;
      const g = IG.svg('g', { class: 'ig-marker' }, svg);
      IG.svg('circle', { cx: x, cy: y, r: 8 }, g);
      IG.svg('text', { x, y: y + 4, 'text-anchor': 'middle', text: String(n) }, g);
      ol.appendChild(IG.el('li', {}, lines.join(' ')));
      return { placed: false, n };
    }
    const g = IG.svg('g', { class: 'ig-annotation' }, svg);
    // Leader from the nearest edge of the note to the mark.
    const ex = clamp(x, box.x, box.x + box.w), ey = clamp(y, box.y - 3, box.y + box.h + 1);
    const dist = Math.hypot(x - ex, y - ey) || 1;
    if (dist > 10) IG.svg('line', { x1: ex, y1: ey, x2: x - ((x - ex) / dist) * 5, y2: y - ((y - ey) / dist) * 5, class: 'ig-leader' }, g);
    if (o.ring !== false) IG.svg('circle', { cx: x, cy: y, r: 3.5, fill: 'none', class: 'ig-leader' }, g);
    lines.forEach((l, i) => IG.svg('text', { x: box.x, y: box.y + 11 + i * LH, class: 'ig-ann ig-halo' + (i === 0 && o.bold !== false ? ' ig-ann-b' : ''), text: l }, g));
    (svg.__igBoxes = svg.__igBoxes || []).push(box);
    if (Array.isArray(o.avoid)) o.avoid.push(box);
    return { placed: true, box };
  };

  /* ---------------------------------------------------------------- end labels */

  // items: [{y, text, value, color}]; labels move apart by at least gap and get a leader when moved.
  // A label that would move more than maxShift is skipped and returned, so the legend carries it.
  IG.endLabels = function (svg, items, o = {}) {
    const gap = o.gap || 15, maxShift = o.maxShift || 34, x = o.x;
    const top = o.top !== undefined ? o.top : -Infinity, bottom = o.bottom !== undefined ? o.bottom : Infinity;
    const list = items.filter((d) => isNum(d.y)).map((d) => Object.assign({}, d, { ly: d.y })).sort((p, q) => p.y - q.y);
    list.forEach((d, i) => { d.ly = Math.max(top, i ? Math.max(d.y, list[i - 1].ly + gap) : d.y); });
    for (let i = list.length - 1; i >= 0; i--) {
      const lim = i === list.length - 1 ? bottom : list[i + 1].ly - gap;
      if (list[i].ly > lim) list[i].ly = lim;
    }
    const g = IG.svg('g', { class: 'ig-end-labels' }, svg), placed = [], skipped = [];
    list.forEach((it) => {
      if (o.dot !== false) IG.svg('circle', { cx: x, cy: it.y, r: 4, fill: it.color, stroke: 'var(--ig-sheet)', 'stroke-width': 2 }, g);
      if (Math.abs(it.ly - it.y) > maxShift) { skipped.push(it); return; }
      if (Math.abs(it.ly - it.y) > 2) IG.svg('path', { d: `M${x + 6},${it.y}L${x + 12},${it.ly}L${x + 15},${it.ly}`, class: 'ig-leader', opacity: 0.6 }, g);
      const t = IG.svg('text', { x: x + 17, y: it.ly + 4, class: 'ig-end-label', text: it.text + (it.value !== undefined ? ' ' : '') }, g);
      if (it.value !== undefined) IG.svg('tspan', { class: 'ig-end-value', text: it.value }, t);
      placed.push(it);
    });
    return { placed, skipped };
  };

  /* ---------------------------------------------------------------- sparkline */

  IG.sparkline = function (parent, values, o = {}) {
    const w = o.width || 120, h = o.height || 26, color = o.color || 'var(--ig-ink)';
    const s = IG.svg('svg', { width: w, height: h, viewBox: `0 0 ${w} ${h}`, class: 'ig-spark', 'aria-hidden': 'true' }, parent);
    const ok = values.filter(isNum);
    if (!ok.length) return s;
    const lo = o.min !== undefined ? o.min : Math.min(...ok), hi = o.max !== undefined ? o.max : Math.max(...ok);
    const x = linear([0, Math.max(1, values.length - 1)], [2, w - 3]), y = linear([lo, hi === lo ? lo + 1 : hi], [h - 3, 3]);
    let d = '', pen = false, last = -1;
    values.forEach((v, i) => {
      if (!isNum(v)) { pen = false; return; }
      d += `${pen ? 'L' : 'M'}${x(i).toFixed(1)},${y(v).toFixed(1)}`;
      pen = true;
      last = i;
    });
    IG.svg('path', { d, fill: 'none', stroke: color, 'stroke-width': 1.5, 'stroke-linejoin': 'round' }, s);
    if (o.dot !== false && last >= 0) IG.svg('circle', { cx: x(last), cy: y(values[last]), r: 2.5, fill: color }, s);
    return s;
  };

  /* ---------------------------------------------------------------- brush */

  // opts: {x(i) -> px for index i, n: number of indices, range: [a, b], top, bottom, values (optional overview
  //        series drawn as an area), minLen (indices, default 1), onChange([a, b]), label(a, b) -> aria text}
  IG.brush = function (svg, o) {
    const n = o.n, minLen = o.minLen || 1, top = o.top, bottom = o.bottom;
    const half = n > 1 ? (o.x(1) - o.x(0)) / 2 : 10;
    const L = o.x(0) - half, R = o.x(n - 1) + half, H = bottom - top;
    const g = IG.svg('g', { class: 'ig-brush' }, svg);
    if (o.values) {
      const ok = o.values.filter(isNum), y = linear([0, Math.max(1, ...ok)], [bottom, top + 2]);
      const pts = o.values.map((v, i) => `${o.x(i).toFixed(1)},${y(isNum(v) ? v : 0).toFixed(1)}`);
      IG.svg('path', { d: `M${o.x(0)},${bottom}L${pts.join('L')}L${o.x(n - 1)},${bottom}Z`, class: 'ig-brush-area' }, g);
      IG.svg('path', { d: 'M' + pts.join('L'), class: 'ig-brush-line' }, g);
    }
    IG.svg('line', { x1: L, x2: R, y1: bottom, y2: bottom, class: 'ig-axis-line' }, g);
    const dimL = IG.svg('rect', { y: top, height: H, class: 'ig-brush-dim' }, g);
    const dimR = IG.svg('rect', { y: top, height: H, class: 'ig-brush-dim' }, g);
    const capture = IG.svg('rect', { x: L, y: top - 14, width: R - L, height: H + 14, fill: 'transparent', style: 'cursor:crosshair' }, g);
    const win = IG.svg('rect', { y: top, height: H, class: 'ig-brush-win', tabindex: 0, role: 'slider', 'aria-valuemin': 0, 'aria-valuemax': n - 1,
      'aria-label': 'Selected range. Arrow keys move it; Shift with an arrow key changes its end; Home and End jump.' }, g);
    const hy = top + H / 2 - 11;
    const hL = IG.svg('rect', { y: hy, width: 8, height: 22, rx: 3, class: 'ig-brush-handle' }, g);
    const hR = IG.svg('rect', { y: hy, width: 8, height: 22, rx: 3, class: 'ig-brush-handle' }, g);
    let range = o.range.slice();
    function draw() {
      const x0 = o.x(range[0]) - half, x1 = o.x(range[1]) + half;
      dimL.setAttribute('x', L); dimL.setAttribute('width', Math.max(0, x0 - L));
      dimR.setAttribute('x', x1); dimR.setAttribute('width', Math.max(0, R - x1));
      win.setAttribute('x', x0); win.setAttribute('width', Math.max(1, x1 - x0));
      hL.setAttribute('x', x0 - 4); hR.setAttribute('x', x1 - 4);
      win.setAttribute('aria-valuenow', range[0]);
      if (o.label) win.setAttribute('aria-valuetext', o.label(range[0], range[1]));
    }
    function set(a, b, notify) {
      a = clamp(Math.round(a), 0, n - 1); b = clamp(Math.round(b), 0, n - 1);
      if (a > b) [a, b] = [b, a];
      if (b - a < minLen) { if (a + minLen <= n - 1) b = a + minLen; else a = b - minLen; }
      if (a === range[0] && b === range[1]) return;
      range = [a, b];
      draw();
      if (notify && o.onChange) o.onChange(range.slice());
    }
    const indexAt = (e) => (svgPoint(svg, e).x - o.x(0)) / (n > 1 ? o.x(1) - o.x(0) : 1);
    const start = (mode) => (e) => {
      e.preventDefault(); e.stopPropagation();
      const w0 = indexAt(e), r0 = range.slice(), anchor = Math.round(w0);
      const move = (ev) => {
        const w = indexAt(ev);
        if (mode === 'move') { const len = r0[1] - r0[0], a = clamp(r0[0] + Math.round(w - w0), 0, n - 1 - len); set(a, a + len, true); }
        else if (mode === 'a') set(Math.min(Math.round(w), r0[1] - minLen), r0[1], true);
        else if (mode === 'b') set(r0[0], Math.max(Math.round(w), r0[0] + minLen), true);
        else set(Math.min(anchor, Math.round(w)), Math.max(anchor, Math.round(w)), true);
      };
      const up = () => { window.removeEventListener('pointermove', move); window.removeEventListener('pointerup', up); };
      window.addEventListener('pointermove', move);
      window.addEventListener('pointerup', up);
    };
    capture.addEventListener('pointerdown', start('new'));
    win.addEventListener('pointerdown', start('move'));
    hL.addEventListener('pointerdown', start('a'));
    hR.addEventListener('pointerdown', start('b'));
    win.addEventListener('keydown', (e) => {
      const [a, b] = range, len = b - a;
      const keys = {
        ArrowLeft: () => (e.shiftKey ? set(a, b - 1, true) : a > 0 && set(a - 1, b - 1, true)),
        ArrowRight: () => (e.shiftKey ? set(a, b + 1, true) : b < n - 1 && set(a + 1, b + 1, true)),
        Home: () => set(0, len, true),
        End: () => set(n - 1 - len, n - 1, true),
      };
      if (keys[e.key]) { e.preventDefault(); keys[e.key](); }
    });
    draw();
    return { set: (r) => set(r[0], r[1], false), get: () => range.slice() };
  };

  /* ---------------------------------------------------------------- tables */

  function cellContent(col, row) {
    const v = col.value ? col.value(row) : row[col.key];
    if (col.cell) return col.cell(row, v);
    const text = col.format ? col.format(v, row) : isNum(v) && col.num ? IG.fmt.num(v) : v === null || v === undefined ? '' : String(v);
    const kids = [];
    if (col.bar) kids.push(IG.el('span', { class: 'ig-track' }, IG.el('i', { style: { width: (100 * Math.abs(+v || 0) / (col.__max || 1)).toFixed(1) + '%', background: col.bar.color ? col.bar.color(row) : null } })));
    kids.push(text);
    if (col.delta) { const d = col.delta(row); if (d) kids.push(IG.el('span', { class: 'ig-delta' }, d)); }
    return col.bar ? IG.el('span', { class: 'ig-inline-bar' }, kids) : kids;
  }
  IG.table = function (el, o) {
    const cols = o.columns.map((c, i) => (typeof c === 'string' ? { key: i, label: c } : c));
    let rows = o.rows.slice();
    let sort = o.sort ? Object.assign({}, o.sort) : null;
    const sortable = o.sortable !== false;
    function render() {
      const val = (c, r) => (c.sort ? c.sort(r) : c.value ? c.value(r) : r[c.key]);
      const list = rows.slice();
      if (sort) {
        const c = cols.find((x) => x.key === sort.key);
        if (c) list.sort((p, q) => {
          const a = val(c, p), b = val(c, q);
          if (!isNum(a) || !isNum(b)) {
            if (isNum(a) !== isNum(b)) return isNum(a) ? -1 : 1;
            return String(a).localeCompare(String(b)) * sort.dir;
          }
          return (a - b) * sort.dir;
        });
      }
      cols.forEach((c) => { if (c.bar) c.__max = c.bar.max || Math.max(1e-9, ...list.map((r) => Math.abs(+(c.value ? c.value(r) : r[c.key]) || 0))); });
      const head = IG.el('tr', {}, cols.map((c) => {
        const on = sort && sort.key === c.key, can = sortable && !c.nosort && !c.spark;
        const th = IG.el('th', { scope: 'col', class: c.num ? 'ig-num' : null, title: c.title,
          'aria-sort': can ? (on ? (sort.dir > 0 ? 'ascending' : 'descending') : 'none') : null, tabindex: can ? 0 : null },
          [c.label, can && on ? IG.el('span', { class: 'ig-sort-arrow' }, sort.dir > 0 ? '↑' : '↓') : null, c.sub ? IG.el('span', { class: 'ig-th-sub' }, c.sub) : null]);
        if (can) {
          const go = (keyboard) => {
            sort = on ? { key: c.key, dir: -sort.dir } : { key: c.key, dir: c.num ? -1 : 1 };
            render();
            const again = keyboard && el.querySelector(`th[data-k="${String(c.key)}"]`);
            if (again) again.focus();
          };
          th.dataset.k = String(c.key);
          th.addEventListener('click', () => go(false));
          th.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); go(true); } });
        }
        return th;
      }));
      const body = IG.el('tbody', {}, list.map((r) => {
        const tr = IG.el('tr', { class: [o.onRow ? 'ig-clickable' : '', o.isOn && o.isOn(r) ? 'ig-on' : ''].join(' ').trim() || null, tabindex: o.onRow ? 0 : null },
          cols.map((c) => {
            if (c.spark) {
              const td = IG.el('td', { class: 'ig-spark-cell' });
              IG.sparkline(td, c.spark.values(r), { width: c.spark.width || 100, height: c.spark.height || 22, color: c.spark.color ? c.spark.color(r) : undefined });
              return td;
            }
            return IG.el('td', { class: c.num ? 'ig-num' : null }, cellContent(c, r));
          }));
        if (o.onRow) {
          tr.addEventListener('click', () => o.onRow(r));
          tr.addEventListener('keydown', (e) => { if (e.key === 'Enter') o.onRow(r); });
        }
        return tr;
      }));
      el.textContent = '';
      el.appendChild(IG.el('div', { class: 'ig-table-wrap' }, IG.el('table', { class: 'ig-table' }, [IG.el('thead', {}, head), body])));
    }
    render();
    return {
      update(next) { rows = next.slice(); render(); },
      sort(key, dir) { sort = { key, dir: dir || 1 }; render(); },
    };
  };
  IG.tableView = function (details, columns, rows, o = {}) {
    details.dataset.ig = 'table-view';
    details.classList.add('ig-table-view');
    let sum = details.querySelector('summary');
    if (!sum) { sum = IG.el('summary'); details.prepend(sum); }
    sum.textContent = o.summary || 'Show these numbers as a table';
    let body = details.querySelector('.ig-table-view-body');
    if (!body) { body = IG.el('div', { class: 'ig-table-view-body' }); details.appendChild(body); }
    return IG.table(body, Object.assign({ columns, rows }, o));
  };

  /* ---------------------------------------------------------------- normalizing and heat grids */

  IG.normalize = function (values, o = {}) {
    const ok = values.filter(isNum).map(Number);
    const lo = o.min !== undefined ? o.min : Math.min(...ok), hi = o.max !== undefined ? o.max : Math.max(...ok);
    const lower = o.better === 'lower';
    return values.map((v) => {
      if (!isNum(v)) return null;
      if (hi === lo) return 1;
      const t = (v - lo) / (hi - lo);
      return clamp(lower ? 1 - t : t, 0, 1);
    });
  };
  IG.heat = {
    t: (v, min, max, better) => IG.normalize([v], { min, max, better })[0],
    color: (t) => IG.color.seq(t),
    // metrics: [{key or value(row), better: "higher" | "lower"}]; each is rescaled across the rows given.
    blend(rows, metrics) {
      const cols = metrics.map((m) => IG.normalize(rows.map((r) => (m.value ? m.value(r) : r[m.key])), { better: m.better }));
      return rows.map((_, i) => IG.stats.mean(cols.map((c) => c[i])));
    },
    cell(parent, o) {
      const g = IG.svg('g', { class: 'ig-cell' + (isNum(o.t) ? '' : ' ig-empty') }, parent);
      const fill = IG.color.seq(o.t);
      IG.svg('rect', { x: o.x, y: o.y, width: Math.max(1, o.width), height: o.height, fill: isNum(o.t) ? fill : null }, g);
      if (o.text !== undefined && o.text !== null) {
        IG.svg('text', { x: o.x + o.width / 2, y: o.y + o.height / 2 + 4, 'text-anchor': 'middle', fill: isNum(o.t) ? IG.color.onFill(fill) : 'var(--ig-muted)', text: o.text }, g);
      }
      if (o.label) g.setAttribute('aria-label', o.label);
      if (o.tip) IG.tooltip.bind(g, o.tip);
      if (o.onClick) press(g, o.onClick);
      return g;
    },
    legend(el, o = {}) {
      el.textContent = '';
      el.classList.add('ig-ramp');
      el.appendChild(IG.el('span', {}, o.low || 'worst'));
      el.appendChild(IG.el('i', { style: { background: IG.color.gradient() }, 'aria-hidden': 'true' }));
      el.appendChild(IG.el('span', {}, o.high || 'best'));
    },
  };

  /* ---------------------------------------------------------------- story steps */

  IG.reducedMotion = () => window.matchMedia('(prefers-reduced-motion: reduce)').matches || /[?&]static\b/.test(location.search);

  // opts: {root: the .ig-scrolly section, nav: element for the step buttons, staticBox: element for the
  //        reduced-motion layout, onStep(i): draw step i on the pinned chart, drawStatic(i, host): draw step i
  //        into its own host when motion is reduced}
  IG.steps = function (o) {
    const cards = Array.from((o.root || document).querySelectorAll('.ig-step'));
    const N = cards.length, reduced = IG.reducedMotion();
    const titles = cards.map((c, i) => { const h = c.querySelector('h3'); return h ? h.textContent.replace(/^\d+\s*/, '') : 'Step ' + (i + 1); });
    let cur = -1, lockUntil = 0, statics = [];
    const navBtns = (nav) => Array.from(nav.querySelectorAll('.ig-step-n'));
    function mark(i) {
      if (o.nav) {
        navBtns(o.nav).forEach((b, k) => (k === i ? b.setAttribute('aria-current', 'step') : b.removeAttribute('aria-current')));
        const pn = o.nav.querySelectorAll('.ig-step-pn');
        if (pn.length === 2) { pn[0].disabled = i === 0; pn[1].disabled = i === N - 1; }
      }
      cards.forEach((c, k) => c.classList.toggle('ig-on', k === i));
    }
    function go(i, opt = {}) {
      i = clamp(i, 0, N - 1);
      if (reduced) {
        cur = i;
        if (opt.scroll && statics[i]) statics[i].scrollIntoView({ block: 'start' });
        return;
      }
      if (i !== cur) { cur = i; mark(i); if (o.onStep) o.onStep(i); }
      if (opt.scroll) { lockUntil = Date.now() + 900; cards[i].scrollIntoView({ behavior: 'smooth', block: 'center' }); }
      if (opt.focus && o.nav) navBtns(o.nav)[i].focus();
    }
    function buildNav(nav, withArrows) {
      nav.textContent = '';
      nav.classList.add('ig-stepnav');
      nav.setAttribute('role', 'group');
      nav.setAttribute('aria-label', 'Story steps');
      if (withArrows) nav.appendChild(IG.el('button', { type: 'button', class: 'ig-step-pn', 'data-d': '-1', 'aria-label': 'Previous step' }, 'Previous'));
      titles.forEach((t, i) => nav.appendChild(IG.el('button', { type: 'button', class: 'ig-step-n', 'data-i': i, title: t, 'aria-label': `Step ${i + 1}: ${t}` }, String(i + 1))));
      if (withArrows) nav.appendChild(IG.el('button', { type: 'button', class: 'ig-step-pn', 'data-d': '1', 'aria-label': 'Next step' }, 'Next'));
      nav.appendChild(IG.el('span', { class: 'ig-muted' }, withArrows ? 'or use the arrow keys' : 'Motion is reduced, so every step is shown as its own chart.'));
      nav.addEventListener('click', (e) => {
        const b = e.target.closest('button');
        if (!b) return;
        go(b.dataset.i !== undefined ? +b.dataset.i : Math.max(cur, 0) + +b.dataset.d, { scroll: true });
      });
      nav.addEventListener('keydown', (e) => {
        const d = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key];
        if (d) { e.preventDefault(); go(Math.max(cur, 0) + d, { scroll: true, focus: true }); }
      });
    }
    if (reduced) {
      root.classList.add('ig-reduced');
      const box = o.staticBox;
      if (box) {
        box.textContent = '';
        const nav = IG.el('div');
        box.appendChild(nav);
        buildNav(nav, false);
        cards.forEach((card, i) => {
          const c = card.cloneNode(true);
          c.removeAttribute('tabindex');
          const host = IG.el('div', { class: 'ig-sbox' });
          const wrap = IG.el('div', { class: 'ig-sstep', id: 'step-' + (i + 1) }, [IG.el('div', {}, c), IG.el('div', {}, host)]);
          box.appendChild(wrap);
          statics.push(wrap);
          if (o.drawStatic) o.drawStatic(i, host);
        });
      }
    } else {
      if (o.nav) buildNav(o.nav, true);
      if ('IntersectionObserver' in window) {
        const io = new IntersectionObserver((es) => es.forEach((e) => {
          if (e.isIntersecting && Date.now() > lockUntil) go(+e.target.dataset.step);
        }), { rootMargin: '-45% 0px -45% 0px' });
        cards.forEach((c, i) => { c.dataset.step = i; io.observe(c); });
      }
      cards.forEach((c, i) => {
        if (!c.hasAttribute('tabindex')) c.setAttribute('tabindex', '0');
        c.addEventListener('focus', () => go(i));
      });
      go(0);
    }
    function fromHash(h) {
      const m = /^#step-(\d+)$/.exec(h || '');
      if (m) go(+m[1] - 1, { scroll: true });
    }
    window.addEventListener('hashchange', () => fromHash(location.hash));
    window.addEventListener('ig:state', (e) => fromHash(e.detail));
    fromHash(location.hash);
    return { go, current: () => cur, reduced };
  };

  /* ---------------------------------------------------------------- side panel */

  IG.panel = function (o = {}) {
    const close = IG.el('button', { type: 'button', class: 'ig-panel-close', 'aria-label': 'Close details' }, 'Close');
    const kicker = IG.el('div', { class: 'ig-panel-kicker' });
    const title = IG.el('h3');
    const body = IG.el('div', { class: 'ig-panel-body' });
    const el = IG.el('aside', { class: 'ig-panel', role: 'dialog', 'aria-hidden': 'true', 'aria-label': o.label || 'Details' }, [close, kicker, title, body]);
    document.body.appendChild(el);
    let back = null;
    const api = {
      el, body,
      open(content, opt = {}) {
        kicker.textContent = opt.kicker || '';
        title.textContent = opt.title || '';
        body.textContent = '';
        if (typeof content === 'function') content(body);
        else append(body, content);
        if (!api.isOpen()) { back = document.activeElement; setTimeout(() => close.focus({ preventScroll: true }), 0); }
        el.classList.add('ig-open');
        el.setAttribute('aria-hidden', 'false');
      },
      close() {
        if (!api.isOpen()) return;
        el.classList.remove('ig-open');
        el.setAttribute('aria-hidden', 'true');
        if (back && back.focus) back.focus({ preventScroll: true });
        if (o.onClose) o.onClose();
      },
      isOpen: () => el.classList.contains('ig-open'),
    };
    close.addEventListener('click', api.close);
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape') api.close(); });
    return api;
  };

  /* ---------------------------------------------------------------- dummy-data note */

  IG.simNote = function (meta) {
    meta = meta || IG.data().meta || {};
    const text = meta.simulatedNote || 'Dummy data for layout review. Not real.';
    document.querySelectorAll('[data-ig="simulated-note"]').forEach((n) => {
      n.hidden = !meta.simulated;
      if (meta.simulated && !n.textContent.trim()) n.textContent = text;
    });
    return !!meta.simulated;
  };

  /* ---------------------------------------------------------------- startup */

  function ready() { errBox(); IG.theme.init(); }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', ready);
  else ready();
})();
