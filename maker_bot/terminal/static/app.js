(() => {
  'use strict';

  // ---------------------------------------------------------------- helpers
  const $ = (id) => document.getElementById(id);
  const TOKEN = document.querySelector('meta[name=terminal-token]').content;
  const css = getComputedStyle(document.documentElement);
  const C = {};
  for (const k of ['surface', 'line', 'axis', 'text', 'muted', 'faint', 's1', 's2', 's3', 'crit']) C[k] = css.getPropertyValue('--' + k).trim();
  C.loss = '#eb6263';

  function el(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = String(text);
    return n;
  }
  const n = (v) => (v === null || v === undefined || v === '' ? NaN : Number(v));
  function fmt(v, d = 2) {
    const x = n(v);
    return Number.isFinite(x) ? x.toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d }) : '-';
  }
  function signed(v, d = 2) {
    const x = n(v);
    if (!Number.isFinite(x)) return '-';
    return (x > 0 ? '+' : x < 0 ? '−' : '') + fmt(Math.abs(x), d);
  }
  const signCls = (v) => (n(v) > 0 ? 'pos' : n(v) < 0 ? 'neg' : '');
  const px = (v) => { const x = n(v); return Number.isFinite(x) ? x.toFixed(Math.round(x * 1000) % 10 ? 3 : 2) : '-'; };
  const qty = (v) => { const x = n(v); return Number.isFinite(x) ? (Math.abs(x - Math.round(x)) < 1e-6 ? String(Math.round(x)) : x.toFixed(2)) : '-'; };
  function clock(ts, withSeconds = true) {
    if (!ts) return '-';
    const d = new Date(ts * 1000);
    const p = (x) => String(x).padStart(2, '0');
    return p(d.getHours()) + ':' + p(d.getMinutes()) + (withSeconds ? ':' + p(d.getSeconds()) : '');
  }
  function dur(seconds) {
    if (!Number.isFinite(seconds)) return '-';
    const s = Math.max(0, Math.floor(seconds));
    if (s < 3600) return Math.floor(s / 60) + 'm ' + (s % 60) + 's';
    return Math.floor(s / 3600) + 'h ' + Math.floor((s % 3600) / 60) + 'm';
  }

  // ---------------------------------------------------------------- state
  const S = {
    f: {}, status: {}, account: {}, config: null, controls: true,
    closed: new Map(), fills: [], logs: [], cycles: [], marks: [], equity: [],
    tab: 'orders', logLevel: 'info', logText: '', connected: false, lastFrame: 0,
    hist: null, histHours: 0, histAt: 0, sig: {}, dirty: {}, cfgBuilt: '',
  };
  const CAPS = { fills: 1500, logs: 3000, cycles: 5000, marks: 900, equity: 6000 };

  function merge(frame) {
    for (const key of Object.keys(CAPS)) {
      const add = frame[key];
      if (add && add.length) {
        S[key] = S[key].concat(add);
        if (S[key].length > CAPS[key]) S[key] = S[key].slice(-CAPS[key]);
      }
    }
    for (const row of frame.closed_orders || []) {
      S.closed.delete(row.client_id);
      S.closed.set(row.client_id, row);
    }
    while (S.closed.size > 600) S.closed.delete(S.closed.keys().next().value);
    S.f = frame;
    if (frame.status) S.status = frame.status;
    if (frame.account) S.account = frame.account;
    if (frame.config) S.config = frame.config;
    S.controls = frame.controls !== false;
    S.lastFrame = Date.now();
  }

  // ---------------------------------------------------------------- tooltip + modal
  const tipEl = $('tooltip');
  function showTip(x, y, title, rows) {
    tipEl.replaceChildren();
    tipEl.appendChild(el('div', 't', title));
    for (const r of rows) {
      const line = el('div', 'r');
      const name = el('span');
      if (r.color) { const key = el('i'); key.style.background = r.color; name.appendChild(key); }
      name.appendChild(document.createTextNode(r.name));
      line.appendChild(name);
      line.appendChild(el('b', '', r.value));
      tipEl.appendChild(line);
    }
    tipEl.hidden = false;
    const box = tipEl.getBoundingClientRect();
    tipEl.style.left = Math.max(4, Math.min(x + 14, window.innerWidth - box.width - 6)) + 'px';
    tipEl.style.top = Math.max(4, Math.min(y + 14, window.innerHeight - box.height - 6)) + 'px';
  }
  const hideTip = () => { tipEl.hidden = true; };

  function ask(title, text, opts = {}) {
    return new Promise((resolve) => {
      $('m-title').textContent = title;
      $('m-text').textContent = text;
      const input = $('m-input');
      input.hidden = !opts.input;
      input.value = '';
      input.placeholder = opts.input || '';
      $('m-ok').textContent = opts.ok || 'Confirm';
      $('modal').hidden = false;
      (opts.input ? input : $('m-cancel')).focus();
      const done = (value) => {
        $('modal').hidden = true;
        $('m-ok').onclick = $('m-cancel').onclick = input.onkeydown = null;
        resolve(value);
      };
      $('m-ok').onclick = () => done(opts.input ? input.value : true);
      $('m-cancel').onclick = () => done(null);
      input.onkeydown = (e) => { if (e.key === 'Enter') done(input.value); if (e.key === 'Escape') done(null); };
    });
  }

  let noticeUntil = 0, notice = null;
  function flash(text, kind = 'bad') { notice = { text, kind }; noticeUntil = Date.now() + 8000; renderAlert(); }

  async function control(action, extra = {}) {
    try {
      const res = await fetch('/api/control', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Terminal-Token': TOKEN },
        body: JSON.stringify({ action, ...extra }),
      });
      const body = await res.json();
      if (!res.ok) { flash(body.error || 'The bot refused that action.'); return null; }
      return body;
    } catch (err) {
      flash('Could not reach the bot: ' + err.message);
      return null;
    }
  }

  // ---------------------------------------------------------------- charts
  function niceTicks(lo, hi, count) {
    const span = hi - lo || 1;
    const raw = span / Math.max(1, count);
    const mag = Math.pow(10, Math.floor(Math.log10(raw)));
    const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw) || raw;
    const out = [];
    for (let v = Math.ceil(lo / step) * step; v <= hi + step * 1e-6; v += step) out.push(Math.abs(v) < step * 1e-6 ? 0 : v);
    return out;
  }

  class Chart {
    constructor(host, o) {
      this.host = host; this.o = o; this.rows = []; this.extra = {}; this.hover = null;
      this.cv = document.createElement('canvas');
      host.appendChild(this.cv);
      new ResizeObserver(() => this.draw()).observe(host);
      this.cv.addEventListener('pointermove', (e) => { this.hover = { x: e.offsetX, cx: e.clientX, cy: e.clientY }; this.draw(); });
      this.cv.addEventListener('pointerleave', () => { this.hover = null; hideTip(); this.draw(); });
    }
    set(rows, extra) { this.rows = rows; this.extra = extra || {}; this.draw(); }
    frame() {
      const w = this.host.clientWidth, h = this.host.clientHeight, dpr = window.devicePixelRatio || 1;
      if (this.cv.width !== Math.round(w * dpr) || this.cv.height !== Math.round(h * dpr)) {
        this.cv.width = Math.round(w * dpr); this.cv.height = Math.round(h * dpr);
      }
      const g = this.cv.getContext('2d');
      g.setTransform(dpr, 0, 0, dpr, 0, 0);
      g.clearRect(0, 0, w, h);
      g.font = '11px system-ui, -apple-system, "Segoe UI", sans-serif';
      return { g, w, h, l: 6, r: w - 58, t: 8, b: h - 20 };
    }
    empty(g, w, h) {
      g.fillStyle = C.faint; g.textAlign = 'center'; g.textBaseline = 'middle';
      g.fillText(this.o.empty || 'Waiting for data', w / 2, h / 2);
    }
    yAxis(F, lo, hi, Y) {
      const { g, l, r } = F;
      g.textAlign = 'left'; g.textBaseline = 'middle';
      for (const v of niceTicks(lo, hi, 4)) {
        const y = Math.round(Y(v)) + 0.5;
        g.strokeStyle = v === 0 && this.o.zero ? C.axis : C.line; g.lineWidth = 1;
        g.beginPath(); g.moveTo(l, y); g.lineTo(r, y); g.stroke();
        g.fillStyle = C.muted; g.fillText(this.o.yFmt(v), r + 6, y);
      }
    }
    draw() {
      const F = this.frame();
      const { g, w, h, l, r, t, b } = F;
      const o = this.o, rows = this.rows;
      if (!rows.length) { this.empty(g, w, h); return; }
      let [x0, x1] = this.extra.xDomain || [rows[0].x, rows[rows.length - 1].x];
      if (x1 <= x0) x1 = x0 + 1;
      let lo = Infinity, hi = -Infinity;
      const see = (v) => { if (Number.isFinite(v)) { lo = Math.min(lo, v); hi = Math.max(hi, v); } };
      const keys = o.series.map((s) => s.key).concat(o.band ? [o.band.lo, o.band.hi] : []);
      for (const row of rows) for (const k of keys) see(row[k]);
      for (const ref of this.extra.refs || []) see(ref.y);
      for (const d of this.extra.dots || []) see(d.y);
      if (o.zero) see(0);
      if (!Number.isFinite(lo)) { this.empty(g, w, h); return; }
      const pad = Math.max((hi - lo) * 0.1, o.minPad || 1e-9);
      lo -= pad; hi += pad;
      if (o.clamp) { lo = Math.max(o.clamp[0], lo); hi = Math.min(o.clamp[1], hi); }
      const X = (v) => l + ((v - x0) / (x1 - x0)) * (r - l);
      const Y = (v) => b - ((v - lo) / (hi - lo)) * (b - t);
      this.yAxis(F, lo, hi, Y);
      g.textAlign = 'center'; g.textBaseline = 'top'; g.fillStyle = C.muted;
      const span = x1 - x0, step = [15, 30, 60, 300, 900, 1800, 3600, 7200, 21600, 86400].find((s) => span / s <= 6) || 86400;
      for (let v = Math.ceil(x0 / step) * step; v <= x1; v += step) {
        const x = X(v);
        if (x > l + 20 && x < r - 16) g.fillText(clock(v, step < 60), x, b + 5);
      }
      g.save(); g.beginPath(); g.rect(l, t - 4, r - l, b - t + 8); g.clip();
      if (o.band) {
        g.fillStyle = o.band.color; g.globalAlpha = 0.14;
        let run = [];
        const flush = () => {
          if (run.length > 1) {
            g.beginPath();
            run.forEach((p, i) => (i ? g.lineTo(X(p.x), Y(p[o.band.hi])) : g.moveTo(X(p.x), Y(p[o.band.hi]))));
            for (let i = run.length - 1; i >= 0; i--) g.lineTo(X(run[i].x), Y(run[i][o.band.lo]));
            g.closePath(); g.fill();
          }
          run = [];
        };
        for (const row of rows) (Number.isFinite(row[o.band.lo]) && Number.isFinite(row[o.band.hi])) ? run.push(row) : flush();
        flush(); g.globalAlpha = 1;
      }
      for (const ref of this.extra.refs || []) {
        if (!Number.isFinite(ref.y)) continue;
        const y = Y(ref.y);
        g.strokeStyle = C.muted; g.lineWidth = 1.5; g.setLineDash([6, 4]);
        g.beginPath(); g.moveTo(l, y); g.lineTo(r, y); g.stroke(); g.setLineDash([]);
        g.fillStyle = C.muted; g.textAlign = 'left'; g.textBaseline = 'bottom'; g.fillText(ref.label, l + 4, y - 3);
      }
      for (const s of o.series) {
        g.strokeStyle = s.color; g.lineWidth = 2; g.lineJoin = 'round'; g.lineCap = 'round';
        g.beginPath();
        let pen = false, prevY = 0;
        for (const row of rows) {
          const v = row[s.key];
          if (!Number.isFinite(v)) { pen = false; continue; }
          const x = X(row.x), y = Y(v);
          if (!pen) { g.moveTo(x, y); pen = true; } else { if (s.step) g.lineTo(x, prevY); g.lineTo(x, y); }
          prevY = y;
        }
        g.stroke();
        const only = rows.filter((row) => Number.isFinite(row[s.key]));
        if (only.length === 1) { g.beginPath(); g.arc(X(only[0].x), Y(only[0][s.key]), 4, 0, Math.PI * 2); g.fillStyle = s.color; g.fill(); }
      }
      for (const d of this.extra.dots || []) {
        g.beginPath(); g.arc(X(d.x), Y(d.y), 6, 0, Math.PI * 2); g.fillStyle = C.surface; g.fill();
        g.beginPath(); g.arc(X(d.x), Y(d.y), 4, 0, Math.PI * 2); g.fillStyle = d.color; g.fill();
      }
      g.restore();
      if (this.hover) {
        const target = x0 + ((this.hover.x - l) / (r - l)) * (x1 - x0);
        let a = 0, z = rows.length - 1;
        while (z - a > 1) { const m = (a + z) >> 1; rows[m].x < target ? (a = m) : (z = m); }
        const row = Math.abs(rows[a].x - target) <= Math.abs(rows[z].x - target) ? rows[a] : rows[z];
        const x = Math.round(X(row.x)) + 0.5;
        g.strokeStyle = C.axis; g.lineWidth = 1; g.beginPath(); g.moveTo(x, t); g.lineTo(x, b); g.stroke();
        const lines = [];
        for (const s of o.series) {
          const v = row[s.key];
          if (!Number.isFinite(v)) continue;
          g.beginPath(); g.arc(x, Y(v), 5, 0, Math.PI * 2); g.fillStyle = C.surface; g.fill();
          g.beginPath(); g.arc(x, Y(v), 3.5, 0, Math.PI * 2); g.fillStyle = s.color; g.fill();
          lines.push({ color: s.color, name: s.name, value: o.yFmt(v) });
        }
        for (const extra of (o.tipExtra ? o.tipExtra(row, this.extra) : [])) lines.push(extra);
        showTip(this.hover.cx, this.hover.cy, o.xTip ? o.xTip(row) : clock(row.x), lines);
      }
    }
  }

  class Bars extends Chart {
    draw() {
      const F = this.frame();
      const { g, w, h, l, r, t, b } = F;
      const rows = this.rows;
      if (!rows.length) { this.empty(g, w, h); return; }
      let lo = 0, hi = 0;
      for (const row of rows) { lo = Math.min(lo, row.v); hi = Math.max(hi, row.v); }
      const pad = Math.max((hi - lo) * 0.1, 0.05); lo -= lo < 0 ? pad : 0; hi += hi > 0 ? pad : 0;
      if (hi === lo) hi = lo + 1;
      const Y = (v) => b - ((v - lo) / (hi - lo)) * (b - t);
      this.yAxis(F, lo, hi, Y);
      const slot = (r - l) / rows.length, bw = Math.max(1, Math.min(24, slot - 2)), zero = Y(0);
      let hit = -1;
      if (this.hover) hit = Math.max(0, Math.min(rows.length - 1, Math.floor((this.hover.x - l) / slot)));
      rows.forEach((row, i) => {
        const x = l + i * slot + (slot - bw) / 2, y = Y(row.v), rad = Math.min(4, bw / 2, Math.abs(y - zero));
        g.fillStyle = row.v >= 0 ? C.s1 : C.loss;
        g.globalAlpha = hit === -1 || hit === i ? 1 : 0.55;
        g.beginPath();
        if (row.v >= 0) g.roundRect(x, y, bw, zero - y, [rad, rad, 0, 0]); else g.roundRect(x, zero, bw, y - zero, [0, 0, rad, rad]);
        g.fill();
      });
      g.globalAlpha = 1;
      g.strokeStyle = C.axis; g.lineWidth = 1; g.beginPath(); g.moveTo(l, Math.round(zero) + 0.5); g.lineTo(r, Math.round(zero) + 0.5); g.stroke();
      g.fillStyle = C.muted; g.textBaseline = 'top'; g.textAlign = 'left'; g.fillText(rows[0].label, l, b + 5);
      g.textAlign = 'right'; g.fillText(rows[rows.length - 1].label, r, b + 5);
      if (hit >= 0) showTip(this.hover.cx, this.hover.cy, rows[hit].title, rows[hit].tip);
    }
  }

  const priceFmt = (v) => v.toFixed(3);
  const charts = {
    price: new Chart($('c-price'), {
      series: [
        { key: 'mid', name: 'Market mid', color: C.s1 },
        { key: 'fair', name: 'Fair value', color: C.s3 },
        { key: 'myUp', name: 'Our Up ask', color: C.s2, step: true },
        { key: 'myDn', name: 'Our Down ask, as 1 − price', color: C.s2, step: true },
      ],
      band: { lo: 'bid', hi: 'ask', color: C.s1 }, yFmt: priceFmt, clamp: [0, 1], minPad: 0.01,
      tipExtra: (row) => [{ name: 'Bid / ask', value: priceFmt(row.bid ?? NaN) + ' / ' + priceFmt(row.ask ?? NaN) }],
    }),
    btc: new Chart($('c-btc'), { series: [{ key: 'btc', name: 'BTC spot', color: C.s1 }], yFmt: (v) => fmt(v, 0), minPad: 5 }),
    pnl: new Chart($('c-pnl'), {
      series: [{ key: 'total', name: 'Total, open positions marked', color: C.s1 }, { key: 'realized', name: 'Realized', color: C.s2, step: true }],
      yFmt: (v) => signed(v, 2), zero: true, minPad: 0.5, empty: 'PnL appears once the bot has run for a few seconds',
    }),
  };
  function legend(host, items) {
    host.replaceChildren();
    for (const [color, text, kind] of items) {
      const span = el('span'); const key = el('i', kind || ''); key.style.background = color;
      span.appendChild(key); span.appendChild(document.createTextNode(text)); host.appendChild(span);
    }
  }
  legend($('lg-price'), [[C.s1, 'Market mid'], [C.s1, 'Bid to ask', 'band'], [C.s3, 'Fair value'], [C.s2, 'Our asks (Down as 1 − price)'], [C.s2, 'Our fills', 'dot']]);
  legend($('lg-pnl'), [[C.s1, 'Total, open positions marked'], [C.s2, 'Realized']]);

  function renderCharts() {
    const m = S.f.market || {};
    const start = m.window_start, len = m.window_seconds || 300;
    const rows = [];
    for (const k of S.marks) {
      if (k[1] !== start) continue;
      const bid = k[2], ask = k[3];
      rows.push({
        x: k[0], bid: bid ?? NaN, ask: ask ?? NaN, mid: bid != null && ask != null ? (bid + ask) / 2 : NaN, fair: k[6] ?? NaN,
        btc: k[7] ?? NaN, myUp: k[9] ?? NaN, myDn: k[10] != null ? 1 - k[10] : NaN,
      });
    }
    const dots = S.fills.filter((f) => f.slug === m.slug)
      .map((f) => ({ x: n(f.ts), y: f.outcome === 'Up' ? n(f.price) : 1 - n(f.price), color: C.s2 }));
    const domain = start ? [start, start + len] : undefined;
    charts.price.set(rows, { xDomain: domain, dots });
    const beat = n(m.beat);
    charts.btc.set(rows, { xDomain: domain, refs: Number.isFinite(beat) ? [{ y: beat, label: 'Price to beat ' + fmt(beat, 2) }] : [] });
    const stride = Math.ceil(S.equity.length / 1500) || 1;
    const eq = [];
    for (let i = 0; i < S.equity.length; i += stride) eq.push({ x: S.equity[i][0], total: S.equity[i][1], realized: S.equity[i][2] });
    if (stride > 1 && S.equity.length) { const z = S.equity[S.equity.length - 1]; eq.push({ x: z[0], total: z[1], realized: z[2] }); }
    charts.pnl.set(eq);
  }

  // ---------------------------------------------------------------- header
  function dot(host, cls, text, title) { const s = el('span', cls, text); if (title) s.title = title; host.appendChild(s); }

  function renderHeader() {
    const st = S.status, m = S.f.market || {}, md = m.md || {};
    const live = st.mode === 'LIVE';
    document.documentElement.dataset.mode = live ? 'LIVE' : 'SIMULATION';
    document.title = (live ? 'LIVE' : 'SIM') + ' ' + signed((S.f.pnl || {}).total) + ' terminal';
    $('mode').textContent = live ? (st.live_armed ? 'LIVE' : 'LIVE, DISARMED') : 'SIMULATION';
    const banner = $('livebanner');
    banner.hidden = !live;
    banner.className = st.live_armed ? '' : 'disarmed';
    banner.textContent = st.live_armed ? 'LIVE TRADING: REAL ORDERS, REAL MONEY' : 'LIVE MODE CONFIGURED, DISARMED: NOTHING IS BEING SENT';

    const stale = Date.now() - S.lastFrame > 3000;
    let label = st.status || 'CONNECTING', cls = 'warn';
    if (!S.connected || stale) { label = 'TERMINAL DISCONNECTED'; cls = 'bad'; }
    else if (st.emergency) { label = 'EMERGENCY STOP'; cls = 'bad'; }
    else if (st.status === 'ERROR' || st.status === 'STOPPED') cls = 'bad';
    else if (st.status === 'RUNNING' && st.paused) label = 'PAUSED';
    else if (st.status === 'RUNNING') cls = 'ok';
    const pill = $('status'); pill.textContent = label; pill.className = 'pill ' + cls;

    $('win').textContent = m.window_start ? clock(m.window_start, false) + ' to ' + clock(m.window_start + (m.window_seconds || 300), false) : '-';
    const left = n(m.seconds_left);
    $('left').textContent = Number.isFinite(left) ? Math.floor(left / 60) + ':' + String(left % 60).padStart(2, '0') : '-:--';
    $('leftbar').style.width = Number.isFinite(left) ? (100 * (1 - left / (m.window_seconds || 300))) + '%' : '0';
    $('btc').textContent = fmt(m.btc, 2);
    $('beat').textContent = fmt(m.beat, 2);
    const d = n(m.btc) - n(m.beat), de = $('delta');
    de.textContent = Number.isFinite(d) ? signed(d, 2) : '-'; de.className = 'num ' + signCls(d);
    $('fair').textContent = m.fair_up != null ? n(m.fair_up).toFixed(3) : '-';

    const conn = $('conn'); conn.replaceChildren();
    dot(conn, S.connected && !stale ? 'ok' : 'bad', 'Terminal', 'Stream from the bot to this page');
    const src = md.book_source;
    dot(conn, src === 'clob' && md.md_fresh ? 'ok' : src === 'clob-rest' || src === 'clob' ? 'warn' : 'bad',
      src === 'clob' ? 'Book WS' : src === 'clob-rest' ? 'Book REST' : 'Book down',
      'Polymarket order book. Age ' + (md.book_age_s ?? '-') + ' s, reconnects ' + (md.md_reconnects ?? 0) + ', gaps ' + (md.md_gaps ?? 0) + (md.book_error ? ', ' + md.book_error : ''));
    const age = n(m.btc_age_s);
    dot(conn, age < 3 ? 'ok' : age < 10 ? 'warn' : 'bad', 'Spot ' + (Number.isFinite(age) ? age.toFixed(1) + 's' : 'down'), (m.spot_source || '') + (m.spot_error ? ' ' + m.spot_error : ''));
    dot(conn, m.chainlink_error ? 'warn' : (m.chainlink || m.chainlink_beat) ? 'ok' : 'warn', 'Chainlink', m.chainlink_error || 'Settlement price source');
    if (st.status === 'RUNNING') {
      const lag = (S.f.server_time || 0) - (m.tick_at || 0);
      dot(conn, lag < 4 ? 'ok' : 'bad', 'Loop ' + (m.tick_ms ?? '-') + ' ms', 'Engine tick. Last ran ' + (Number.isFinite(lag) ? lag.toFixed(0) : '-') + ' s ago');
    }
    const mism = (S.f.health || {}).position_mismatches;
    if (mism) dot(conn, 'bad', 'Position mismatch', 'Engine and venue disagree on inventory');

    const running = st.status === 'RUNNING';
    const bp = $('b-pause');
    bp.textContent = st.paused ? 'Resume quoting' : 'Pause quoting';
    bp.classList.toggle('on', !!st.paused);
    bp.disabled = !S.controls;
    $('b-cancel').disabled = !S.controls || !running;
    $('b-clear').disabled = !S.controls || (live && st.live_armed);
    const bs = $('b-stop');
    bs.textContent = st.emergency ? 'Clear emergency stop' : 'Emergency stop';
    bs.classList.toggle('on', !!st.emergency);
    const arm = $('b-arm');
    arm.hidden = !live || !S.controls;
    arm.textContent = st.live_armed ? 'Disarm live' : 'Arm live';
    $('booksrc').textContent = (m.depth && m.depth.tick ? 'tick ' + m.depth.tick + ', ' : '') + (md.md_events ?? 0).toLocaleString() + ' events';
    $('tradecount').textContent = (md.prints ?? 0).toLocaleString() + ' this window';
  }

  function renderAlert() {
    const box = $('alert'), st = S.status, m = S.f.market || {}, md = m.md || {};
    let text = '', kind = 'bad';
    if (notice && Date.now() < noticeUntil) { text = notice.text; kind = notice.kind; }
    else if (st.error) text = 'Bot error: ' + st.error;
    else if (st.emergency) text = 'Emergency stop is set. Every open market is halted and nothing new is placed until you clear it.';
    else if ((st.preflight || []).length) text = 'Live preflight failed: ' + st.preflight.join('; ');
    else if (st.status === 'RUNNING' && md.book_source === 'none') text = 'No order book data. Quotes are withheld until the feed returns.';
    else if (S.f.last_error && (S.f.server_time || 0) - S.f.last_error.ts < 120) { text = 'Latest error (' + clock(S.f.last_error.ts) + '): ' + S.f.last_error.text; kind = 'warn'; }
    box.hidden = !text; box.textContent = text; box.className = 'alert' + (kind === 'warn' ? ' warn' : '');
  }

  // ---------------------------------------------------------------- account cards
  // Polymarket-style: Portfolio | Profit/Loss with ranges | this bot's own figures.
  // LIVE reads the wallet from Polymarket's public API (frame.polymarket);
  // SIMULATION shows the paper account in the same layout.
  const RANGES = [['1d', '1D'], ['1w', '1W'], ['1m', '1M'], ['all', 'ALL']];
  S.pnlRange = localStorage.getItem('pnlRange') || '1d';
  const money = (v) => { const x = n(v); return Number.isFinite(x) ? '$' + fmt(x) : '-'; };
  const smoney = (v) => { const x = n(v); return Number.isFinite(x) ? (x > 0 ? '+' : x < 0 ? '−' : '') + '$' + fmt(Math.abs(x)) : '-'; };
  function stamp(ts, range) {
    const d = new Date(ts * 1000), p = (x) => String(x).padStart(2, '0');
    const day = d.toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
    return range === '1d' || range === 'session' ? day + ' ' + p(d.getHours()) + ':' + p(d.getMinutes()) : day;
  }

  function sparkline(host, series, range) {
    const W = 360, H = 64, pad = 3, NS = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(NS, 'svg');
    svg.setAttribute('viewBox', `0 0 ${W} ${H}`); svg.setAttribute('preserveAspectRatio', 'none'); svg.classList.add('spark');
    host.appendChild(svg);
    if (series.length < 2) { host.appendChild(el('div', 'spark-empty', 'no trades in this range')); return; }
    const xs = series.map((q) => q[0]), ys = series.map((q) => q[1]);
    const x0 = xs[0], x1 = xs[xs.length - 1] || x0 + 1, lo = Math.min(0, ...ys), hi = Math.max(0, ...ys);
    const sx = (x) => pad + (W - 2 * pad) * (x - x0) / Math.max(1, x1 - x0);
    const sy = (y) => H - pad - (H - 2 * pad) * (y - lo) / Math.max(1e-9, hi - lo);
    const mk = (tag, attrs) => { const e = document.createElementNS(NS, tag); for (const k in attrs) e.setAttribute(k, attrs[k]); svg.appendChild(e); return e; };
    mk('line', { x1: 0, x2: W, y1: sy(0), y2: sy(0), class: 'spark-zero' });
    const d = series.map((q, i) => (i ? 'L' : 'M') + sx(q[0]).toFixed(1) + ' ' + sy(q[1]).toFixed(1)).join(' ');
    mk('path', { d: d + ` L${sx(x1)} ${sy(0)} L${sx(x0)} ${sy(0)} Z`, class: 'spark-area' });
    mk('path', { d, class: 'spark-line', 'vector-effect': 'non-scaling-stroke' });
    const cross = mk('line', { y1: 0, y2: H, class: 'spark-cross', visibility: 'hidden' });
    const hit = mk('rect', { x: 0, y: 0, width: W, height: H, fill: 'transparent' });
    hit.addEventListener('mousemove', (e) => {
      const box = svg.getBoundingClientRect(), x = x0 + (x1 - x0) * Math.max(0, Math.min(1, (e.clientX - box.left) / box.width));
      let i = 0; while (i < xs.length - 1 && Math.abs(xs[i + 1] - x) <= Math.abs(xs[i] - x)) i++;
      cross.setAttribute('x1', sx(xs[i])); cross.setAttribute('x2', sx(xs[i])); cross.setAttribute('visibility', 'visible');
      showTip(e.clientX, e.clientY, stamp(xs[i], range), [{ name: 'P/L', value: smoney(ys[i]) }]);
    });
    hit.addEventListener('mouseleave', () => { cross.setAttribute('visibility', 'hidden'); hideTip(); });
  }

  function card(host, cls) { const c = el('div', 'acard ' + (cls || '')); host.appendChild(c); return c; }
  function line(host, k, v, cls) { const r = el('div', 'arow'); r.appendChild(el('span', 'k', k)); r.appendChild(el('span', 'v ' + (cls || ''), v)); host.appendChild(r); }

  function renderTiles() {
    const host = $('tiles'), p = S.f.pnl || {}, a = S.account || {}, risk = (S.config || {}).risk || {}, pm = S.f.polymarket;
    const sig = JSON.stringify([p, a, S.f.exposure, S.cycles.length, pm && [pm.updated, pm.cash, pm.positions, pm.error],
      S.pnlRange, pm ? 0 : S.equity.length]);
    if (S.sig.tiles === sig) return; S.sig.tiles = sig;
    host.replaceChildren();
    const live = !!pm;

    // Portfolio
    const pf = card(host, 'portfolio');
    const head = el('div', 'ahead'); head.appendChild(el('span', 'atitle', live ? 'Portfolio' : 'Paper portfolio'));
    const avail = el('div', 'avail'); avail.appendChild(el('span', 'k', 'Available to trade'));
    head.appendChild(avail); pf.appendChild(head);
    let value, cash, day, sub;
    if (live) {
        value = pm.portfolio; cash = pm.cash; day = ((pm.ranges || {})['1d'] || {}).pnl;
      sub = 'positions ' + money(pm.positions) + ' · ' + (pm.wallet ? pm.wallet.slice(0, 6) + '…' + pm.wallet.slice(-4) : '');
    } else if (a.kind === 'simulated') {
      value = n(a.starting_balance) + n(p.total); cash = a.usdc; day = p.total;
      sub = 'started with ' + money(a.starting_balance) + (a.locked != null ? ' · ' + money(a.locked) + ' in minted sets' : '');
    } else {
      value = a.usdc; cash = a.usdc; day = null; sub = a.kind === 'live' ? 'Polymarket data unavailable' : 'not connected';
    }
    avail.appendChild(el('span', 'v', money(cash)));
    pf.appendChild(el('div', 'hero', money(value)));
    const base = n(value) - n(day);
    const pctTxt = Number.isFinite(base) && base > 0 ? ' (' + fmt(Math.abs(100 * n(day) / base)) + '%)' : '';
    pf.appendChild(el('div', 'chg ' + signCls(day), Number.isFinite(n(day)) ? smoney(day) + pctTxt + (live ? ' past day' : ' this session') : ' '));
    pf.appendChild(el('div', 'asub', sub));
    if (live && pm.error) pf.appendChild(el('div', 'asub warn', 'partial data: ' + pm.error));

    // Profit / Loss
    const pl = card(host, 'pnl');
    const h2 = el('div', 'ahead'); h2.appendChild(el('span', 'atitle', 'Profit/Loss'));
    const pills = el('div', 'ranges');
    const ranges = live ? RANGES : [['session', 'SESSION']];
    const sel = live ? S.pnlRange : 'session';
    for (const [key, label] of ranges) {
      const b = el('button', 'range' + (key === sel ? ' on' : ''), label);
      if (live) b.onclick = () => { S.pnlRange = key; localStorage.setItem('pnlRange', key); S.sig.tiles = null; renderTiles(); };
      pills.appendChild(b);
    }
    h2.appendChild(pills); pl.appendChild(h2);
    let r;
    if (live) r = (pm.ranges || {})[sel] || { series: [], pnl: null };
    else {
      const eq = S.equity.map((q) => [q[0], q[1]]);
      r = { series: eq, pnl: p.total, realized: p.realized, unrealized: p.unrealized, volume: p.volume, trades: S.fills.length };
    }
    pl.appendChild(el('div', 'hero ' + signCls(r.pnl), smoney(r.pnl)));
    if (live) pl.appendChild(el('div', 'chg ' + signCls(r.net), smoney(r.net) + ' after fees'));
    const chart = el('div', 'sparkhost'); pl.appendChild(chart);
    sparkline(chart, r.series || [], sel);
    const br = el('div', 'breakdown');
    if (live) {
      line(br, 'Fees', smoney(r.fees), signCls(r.fees));
      line(br, 'Rebates', smoney(r.rebates), signCls(r.rebates));
      line(br, 'Volume', money(r.volume));
      line(br, 'Trades', Number.isFinite(n(r.trades)) ? String(Math.round(n(r.trades))) : '-');
    } else {
      line(br, 'Realized', smoney(r.realized), signCls(r.realized));
      line(br, 'Open, marked', smoney(r.unrealized), signCls(r.unrealized));
      line(br, 'Sold notional', money(r.volume));
      line(br, 'Fills', String(r.trades));
    }
    pl.appendChild(br);

    // This bot
    const bt = card(host, 'botcard');
    bt.appendChild(el('div', 'ahead')).appendChild(el('span', 'atitle', 'This bot'));
    const wins = S.cycles.filter((c) => c.pnl > 0).length;
    line(bt, 'Realized, session', smoney(p.realized), signCls(p.realized));
    line(bt, 'Today (UTC) / loss limit', smoney(p.today) + ' / ' + money(risk.max_daily_loss), signCls(p.today));
    line(bt, 'Exposure / limit', money(S.f.exposure) + ' / ' + money(risk.max_total_exposure));
    line(bt, 'Win rate', (S.cycles.length ? Math.round(100 * wins / S.cycles.length) + '%' : '-') + ' of ' + S.cycles.length + ' windows');
    if (a.capital) {
      const c = a.capital;
      line(bt, 'Trading capital', c.stopped ? 'drawdown stop: not trading' : money(c.equity) + ', next split ' + fmt(c.next_split, 0), c.stopped ? 'neg' : '');
    }
  }

  // ---------------------------------------------------------------- book, tape, positions, risk
  function renderBook(outcome) {
    const host = $('book-' + outcome), m = S.f.market || {}, side = (m.depth || {})[outcome];
    host.replaceChildren();
    if (!side) { host.appendChild(el('div', 'empty', 'No book yet')); return; }
    const mine = new Map();
    for (const o of S.f.open_orders || []) {
      if (o.slug === m.slug && o.outcome === outcome) mine.set(n(o.price), (mine.get(n(o.price)) || 0) + n(o.size) - n(o.filled));
    }
    const asks = side.asks.slice(0, 9).map(([p, s]) => ({ p: n(p), s: n(s) }));
    for (const [p] of mine) if (!asks.some((a) => Math.abs(a.p - p) < 1e-9)) asks.push({ p, s: 0 });
    asks.sort((a, b) => b.p - a.p);
    const bids = side.bids.slice(0, 9).map(([p, s]) => ({ p: n(p), s: n(s) }));
    const max = Math.max(1, ...asks.map((a) => a.s), ...bids.map((b) => b.s));
    const row = (kind, lv) => {
      const own = kind === 'ask' ? [...mine].find(([p]) => Math.abs(p - lv.p) < 1e-9) : null;
      const r = el('div', 'row ' + kind + (own ? ' mine' : ''));
      const bar = el('div', 'depth'); bar.style.width = (100 * lv.s / max) + '%'; r.appendChild(bar);
      r.appendChild(el('span', 'p', px(lv.p)));
      r.appendChild(el('span', '', own ? (lv.s > 0 ? qty(lv.s) + ' + ' : '') + qty(own[1]) : qty(lv.s)));
      r.appendChild(el('span', 'me', own ? '●' : ''));
      if (own) r.title = 'Our resting ask: ' + qty(own[1]) + ' @ ' + px(lv.p) + (S.status.mode === 'LIVE' ? '' : ' (simulated, not on the real book)');
      return r;
    };
    asks.forEach((a) => host.appendChild(row('ask', a)));
    const sp = el('div', 'spread');
    const bb = n(side.best_bid), ba = n(side.best_ask);
    sp.appendChild(el('span', '', 'spread ' + (Number.isFinite(ba - bb) ? (ba - bb).toFixed(3) : '-')));
    sp.appendChild(el('span', '', 'mid ' + (Number.isFinite(ba + bb) ? ((ba + bb) / 2).toFixed(3) : '-')));
    host.appendChild(sp);
    bids.forEach((b) => host.appendChild(row('bid', b)));
  }

  function table(cols, rows, emptyText) {
    if (!rows.length) return el('div', 'empty', emptyText || 'Nothing yet');
    const t = el('table'), head = el('tr');
    for (const c of cols) head.appendChild(el('th', c.l ? 'l' : '', c.h));
    const thead = el('thead'); thead.appendChild(head); t.appendChild(thead);
    const body = el('tbody');
    for (const r of rows) {
      const tr = el('tr');
      for (const c of cols) {
        const td = el('td', (c.l ? 'l ' : '') + (c.c ? c.c(r) || '' : ''));
        const v = c.f(r);
        if (v instanceof Node) td.appendChild(v); else td.textContent = v ?? '';
        tr.appendChild(td);
      }
      body.appendChild(tr);
    }
    t.appendChild(body);
    return t;
  }
  const tag = (text) => el('span', 'tag ' + String(text || '').replace(/[^A-Za-z_]/g, ''), String(text || '').replace(/_/g, ' '));
  function put(host, key, sig, build) {
    if (S.sig[key] === sig) return;
    S.sig[key] = sig;
    host.replaceChildren(build());
  }

  function renderSide() {
    const m = S.f.market || {};
    const trades = (m.trades || []).slice().reverse();
    put($('tape'), 'tape', (m.slug || '') + trades.length + (trades[0] ? trades[0].ts + trades[0].price + trades[0].size : ''), () => table([
      { h: 'Time', l: 1, f: (r) => clock(r.ts) },
      { h: 'Token', l: 1, f: (r) => r.outcome },
      { h: 'Taker', l: 1, f: (r) => (r.side || '').toLowerCase(), c: (r) => (r.side === 'BUY' ? 'pos' : 'neg') },
      { h: 'Price', f: (r) => px(r.price) },
      { h: 'Size', f: (r) => qty(r.size) },
    ], trades, 'No trades in this window yet'));
    const pos = (S.f.positions || []).slice().reverse();
    put($('positions'), 'pos', JSON.stringify(pos), () => table([
      { h: 'Window', l: 1, f: (r) => clock(r.start, false) },
      { h: 'Phase', l: 1, f: (r) => { const t = tag(r.phase); if (r.halt) t.title = r.halt; return t; } },
      { h: 'Up', f: (r) => qty(r.up) },
      { h: 'Down', f: (r) => qty(r.down) },
      { h: 'Sold Up', f: (r) => (n(r.sold_up) ? qty(r.sold_up) + ' @ ' + px(r.vwap_up) : '-') },
      { h: 'Sold Down', f: (r) => (n(r.sold_down) ? qty(r.sold_down) + ' @ ' + px(r.vwap_down) : '-') },
      { h: 'Marked', f: (r) => signed(r.marked), c: (r) => signCls(r.marked) },
    ], pos, 'Flat. The next window is minted about five minutes before it opens.'));

    const risk = (S.config || {}).risk || {}, p = S.f.pnl || {};
    const open = (S.f.positions || []).filter((r) => n(r.split) > 0 && r.phase !== 'HALTED');
    const biggest = Math.max(0, ...(S.f.positions || []).map((r) => Math.max(n(r.up), n(r.down))));
    const meters = [
      ['Exposure, USDC', n(S.f.exposure), n(risk.max_total_exposure), 0],
      ['Loss today, USDC', Math.max(0, -n(p.today)), n(risk.max_daily_loss), 2],
      ...(n(risk.max_drawdown) > 0 ? [['Total loss (drawdown stop), USDC', Math.max(0, -n(p.since_reset)), n(risk.max_drawdown), 2]] : []),
      ['Open markets', open.length, n(risk.max_open_markets), 0],
      ['Largest position, shares', biggest, n(risk.max_position_per_outcome), 0],
    ];
    put($('risk'), 'risk', JSON.stringify(meters), () => {
      const wrap = el('div');
      for (const [name, used, cap, d] of meters) {
        const share = cap > 0 ? used / cap : 0;
        const box = el('div', 'meter' + (share > 1 ? ' bad' : share >= 0.95 ? ' warn' : ''));
        const head = el('div', 'head'); head.appendChild(el('span', '', name));
        head.appendChild(el('span', 'num', fmt(used, d) + ' of ' + fmt(cap, d) + (share >= 1 ? ', at limit' : '')));
        const track = el('div', 'track'), fill = el('div', 'fill'); fill.style.width = Math.min(100, share * 100) + '%';
        track.appendChild(fill); box.appendChild(head); box.appendChild(track); wrap.appendChild(box);
      }
      return wrap;
    });
  }

  // ---------------------------------------------------------------- tabs
  const orderCols = (closed) => [
    { h: 'Sent', l: 1, f: (r) => clock(r.sent_at) },
    { h: 'Window', l: 1, f: (r) => { const t = String(r.slug || '').split('-').pop(); return /^\d+$/.test(t) ? clock(Number(t), false) : '-'; } },
    { h: 'Token', l: 1, f: (r) => r.outcome },
    { h: 'Side', l: 1, f: (r) => (r.side || '').toLowerCase() + (r.post_only === false ? ' (taker)' : '') },
    { h: 'Price', f: (r) => px(r.price) },
    { h: 'Size', f: (r) => qty(r.size) },
    { h: 'Filled', f: (r) => qty(r.filled) + (r.avg_price != null && n(r.filled) ? ' @ ' + px(r.avg_price) : '') },
    { h: 'Status', l: 1, f: (r) => tag(r.status) },
    { h: 'Ack', f: (r) => (r.open_at && r.sent_at ? Math.round((r.open_at - r.sent_at) * 1000) + ' ms' : '-') },
    { h: 'Queue ahead', f: (r) => (r.queue_ahead != null ? qty(r.queue_ahead) : '-') },
    closed ? { h: 'Lived', f: (r) => (r.closed_at && r.sent_at ? (r.closed_at - r.sent_at).toFixed(1) + ' s' : '-') }
      : { h: 'Age', f: (r) => ((S.f.server_time || 0) - (r.sent_at || 0)).toFixed(0) + ' s' },
    { h: 'Fees', f: (r) => (n(r.fees) ? fmt(r.fees, 4) : '-') },
    { h: 'Note', l: 1, f: (r) => r.reject_reason || r.reason || r.rule || '' },
  ];

  const TABS = [
    ['orders', 'Open orders'], ['history', 'Order history'], ['fills', 'Fills'], ['cycles', 'Windows'],
    ['perf', 'Performance'], ['logs', 'Logs'], ['config', 'Strategy and risk'], ['health', 'Health'],
  ];
  function renderTabBar() {
    const sig = S.tab + (S.f.open_orders || []).length + ':' + ((S.f.counts || {}).error || 0);
    if (S.sig.tabbar === sig) return; S.sig.tabbar = sig;
    const host = $('tabs'); host.replaceChildren();
    for (const [key, name] of TABS) {
      const b = el('button', key === S.tab ? 'on' : '', name + (key === 'orders' ? ' (' + (S.f.open_orders || []).length + ')' : ''));
      if (key === 'logs' && (S.f.counts || {}).error) b.appendChild(el('span', 'badge', S.f.counts.error));
      b.onclick = () => { S.tab = key; S.sig.tab = null; S.sig.tabbar = null; $('tabbody').replaceChildren(); $('tabbody').scrollTop = 0; renderTabs(); };
      host.appendChild(b);
    }
  }

  function renderTabs() {
    renderTabBar();
    const host = $('tabbody');
    if (S.tab === 'orders') {
      const rows = S.f.open_orders || [];
      put(host, 'tab', 'o' + JSON.stringify(rows.map((r) => [r.client_id, r.status, r.filled])) + Math.floor((S.f.server_time || 0) / 5),
        () => table(orderCols(false), rows, 'No resting orders'));
    } else if (S.tab === 'history') {
      const rows = [...S.closed.values()].reverse().slice(0, 300);
      put(host, 'tab', 'h' + S.closed.size + (rows[0] ? rows[0].client_id + rows[0].status + rows[0].filled : ''), () => table(orderCols(true), rows, 'No finished orders yet'));
    } else if (S.tab === 'fills') {
      const rows = S.fills.slice(-300).reverse();
      put(host, 'tab', 'f' + S.fills.length + (rows[0] ? rows[0].ts : ''), () => table([
        { h: 'Time', l: 1, f: (r) => clock(r.ts) },
        { h: 'Window', l: 1, f: (r) => (/^\d+$/.test(r.win) ? clock(Number(r.win), false) : r.win) },
        { h: 'Sold', l: 1, f: (r) => r.outcome },
        { h: 'Price', f: (r) => px(r.price) },
        { h: 'Size', f: (r) => qty(r.size) },
        { h: 'Proceeds', f: (r) => fmt(n(r.price) * n(r.size)) },
        { h: 'Inventory left', f: (r) => qty(r.inventory) },
        { h: 'Note', l: 1, f: (r) => (r.late ? 'filled after the cancel was sent' : '') },
        { h: 'Order', l: 1, f: (r) => r.order_id },
      ], rows, 'No fills yet'));
    } else if (S.tab === 'cycles') {
      const rows = S.cycles.slice(-300).reverse();
      put(host, 'tab', 'c' + S.cycles.length, () => table([
        { h: 'Settled window', l: 1, f: (r) => new Date(r.start * 1000).toLocaleDateString(undefined, { month: 'short', day: 'numeric' }) + ' ' + clock(r.start, false) },
        { h: 'PnL', f: (r) => signed(r.pnl, 3), c: (r) => signCls(r.pnl) },
        { h: 'Cumulative', f: (r) => signed(r.cum, 2), c: (r) => signCls(r.cum) },
        { h: 'Winner', l: 1, f: (r) => r.winner || '-' },
        { h: 'Sold Up', f: (r) => qty(r.sold_up) },
        { h: 'Sold Down', f: (r) => qty(r.sold_down) },
        { h: 'Proceeds', f: (r) => fmt(r.proceeds) },
        { h: 'Merged', f: (r) => qty(r.merged) },
        { h: 'Redeemed', f: (r) => qty(r.redeemed) },
        { h: 'Minted', f: (r) => qty(r.split_size) },
      ], rows, 'No window has settled yet. Each one takes about eleven minutes from mint to redeem.'));
    } else if (S.tab === 'logs') {
      renderLogs(host);
    } else if (S.tab === 'config') {
      renderConfig(host);
    } else if (S.tab === 'health') {
      renderHealth(host);
    } else if (S.tab === 'perf') {
      renderPerf(host);
    }
  }

  const RANK = { debug: 0, info: 1, warn: 2, error: 3 };
  function renderLogs(host) {
    if (!host.querySelector('.toolbar')) {
      const bar = el('div', 'toolbar');
      const sel = el('select');
      for (const [v, t] of [['error', 'Errors only'], ['warn', 'Warnings and errors'], ['info', 'Activity'], ['debug', 'Everything, with quotes']]) {
        const o = el('option', '', t); o.value = v; if (v === S.logLevel) o.selected = true; sel.appendChild(o);
      }
      sel.onchange = () => { S.logLevel = sel.value; S.sig.logs = null; renderTabs(); };
      const box = el('input'); box.type = 'text'; box.placeholder = 'Filter text'; box.value = S.logText;
      box.oninput = () => { S.logText = box.value.toLowerCase(); S.sig.logs = null; renderTabs(); };
      bar.appendChild(sel); bar.appendChild(box); host.appendChild(bar); host.appendChild(el('div', 'logrows'));
      S.sig.logs = null;
    }
    const min = RANK[S.logLevel], rows = [];
    for (let i = S.logs.length - 1; i >= 0 && rows.length < 400; i--) {
      const r = S.logs[i];
      if (RANK[r.level] < min) continue;
      if (S.logText && !(r.text + ' ' + r.event).toLowerCase().includes(S.logText)) continue;
      rows.push(r);
    }
    put(host.querySelector('.logrows'), 'logs', S.logs.length + ':' + (S.logs.length ? S.logs[S.logs.length - 1].ts : 0) + S.logLevel + S.logText, () => table([
      { h: 'Time', l: 1, f: (r) => clock(r.ts) },
      { h: 'Level', l: 1, f: (r) => tag(r.level) },
      { h: 'Window', l: 1, f: (r) => (/^\d+$/.test(r.win) ? clock(Number(r.win), false) : r.win) },
      { h: 'Event', l: 1, f: (r) => r.event },
      { h: 'Detail', l: 1, f: (r) => r.text, c: () => 'wrap' },
    ], rows, 'No log lines match'));
  }

  function kv(pairs) {
    const box = el('div', 'kv');
    for (const [k, v] of pairs) {
      const row = el('div'); row.appendChild(el('span', '', k));
      row.appendChild(el('span', 'num', v === null || v === undefined || v === '' ? '-' : typeof v === 'object' ? JSON.stringify(v) : String(v)));
      box.appendChild(row);
    }
    return box;
  }
  function renderHealth(host) {
    const st = S.status, m = S.f.market || {}, h = S.f.health || {};
    const pairs = [
      ['Mode', st.mode], ['Bot status', st.status], ['Live armed', st.live_armed], ['Paused', st.paused],
      ['Emergency stop', st.emergency], ['Running for', st.started_at ? dur((S.f.server_time || 0) - st.started_at) : '-'],
      ['Bot error', st.error], ['Errors this session', (S.f.counts || {}).error], ['Warnings this session', (S.f.counts || {}).warn],
      ['Health record age, s', S.f.health_age_s], ['Spot source', m.spot_source], ['Spot age, s', m.btc_age_s],
      ['Chainlink age, s', m.chainlink_age_s], ['Chainlink error', m.chainlink_error], ['Realized vol per s', m.sigma],
    ];
    for (const [k, v] of Object.entries(m.md || {})) pairs.push([k.replace(/_/g, ' '), v]);
    for (const [k, v] of Object.entries(h)) if (!['event', 'slug'].includes(k) && !(k in (m.md || {}))) pairs.push([k.replace(/_/g, ' '), k === 'ts' ? clock(v) : v]);
    for (const [k, v] of Object.entries(st.recovery || {})) pairs.push(['restart: ' + k.replace(/_/g, ' '), v]);
    put(host, 'tab', 'H' + JSON.stringify(pairs), () => kv(pairs));
  }

  function renderConfig(host) {
    const cfg = S.config;
    if (!cfg) { put(host, 'tab', 'cfg-none', () => el('div', 'empty', 'Configuration not loaded yet')); return; }
    const built = JSON.stringify(cfg);
    if (S.sig.tab === 'cfg' && (S.cfgBuilt === built || Object.keys(S.dirty).length)) return;
    S.sig.tab = 'cfg'; S.cfgBuilt = built; S.dirty = {};
    const wrap = el('div');
    const bar = el('div', 'toolbar');
    const apply = el('button', 'btn', 'Apply changes'); apply.disabled = true;
    const note = el('span', 'dim', cfg.tighten_only
      ? 'Live: risk limits can only be lowered here. Anything else needs a restart.'
      : S.controls ? 'Changes apply on the next tick and last until restart. Set them in .env to keep them.' : 'Read-only: this terminal is following another process.');
    bar.appendChild(apply); bar.appendChild(note); wrap.appendChild(bar);
    const grid = el('div', 'cfg');
    for (const section of ['strategy', 'risk', 'simulation']) {
      if (!cfg[section]) continue;
      const col = el('div'); col.appendChild(el('h4', '', section === 'simulation' ? 'Simulation model' : section === 'risk' ? 'Risk limits' : 'Strategy'));
      const editable = new Set((cfg.editable || {})[section] || []);
      const names = Object.keys(cfg[section]).sort((a, b) => (editable.has(b) - editable.has(a)) || a.localeCompare(b));
      for (const key of names) {
        const value = cfg[section][key], can = editable.has(key) && S.controls;
        const label = el('label', can ? '' : 'ro'); label.appendChild(el('span', '', key.replace(/_/g, ' ')));
        let input;
        if (typeof value === 'boolean') {
          input = el('select');
          for (const v of ['true', 'false']) { const o = el('option', '', v === 'true' ? 'on' : 'off'); o.value = v; if (String(value) === v) o.selected = true; input.appendChild(o); }
        } else if (key === 'quote_mode' || key === 'queue_mode') {
          input = el('select');
          for (const v of key === 'quote_mode' ? ['fair', 'touch'] : ['fixed', 'book']) { const o = el('option', '', v); o.value = v; if (value === v) o.selected = true; input.appendChild(o); }
        } else {
          input = el('input'); input.type = 'text'; input.value = Array.isArray(value) ? value.join(', ') : String(value);
        }
        input.disabled = !can;
        const original = input.value;
        input.onchange = input.oninput = () => {
          const id = section + '.' + key;
          if (input.value === original) delete S.dirty[id]; else S.dirty[id] = [section, key, input.value];
          input.classList.toggle('dirty', input.value !== original);
          apply.disabled = !Object.keys(S.dirty).length;
        };
        label.appendChild(input); col.appendChild(label);
      }
      grid.appendChild(col);
    }
    wrap.appendChild(grid);
    apply.onclick = async () => {
      const changes = {};
      for (const [section, key, value] of Object.values(S.dirty)) (changes[section] = changes[section] || {})[key] = value;
      const list = Object.values(S.dirty).map(([s, k, v]) => s + '.' + k + ' = ' + v).join('\n');
      if (!(await ask('Apply these changes?', list, { ok: 'Apply' }))) return;
      const res = await control('config', { changes });
      if (res) { flash('Applied ' + res.applied.length + ' change(s). They take effect on the next tick.', 'warn'); S.dirty = {}; S.cfgBuilt = ''; }
    };
    host.replaceChildren(wrap);
  }

  let perfCharts = null;
  async function loadHistory() {
    try {
      const res = await fetch('/api/history?hours=' + S.histHours);
      S.hist = await res.json(); S.histAt = Date.now(); S.sig.perf = null;
      if (S.tab === 'perf') renderTabs();
    } catch (err) { /* the next refresh retries */ }
  }
  function renderPerf(host) {
    if (!host.querySelector('.perf')) {
      const bar = el('div', 'toolbar');
      const sel = el('select');
      for (const [v, t] of [[0, 'Whole log'], [24, 'Last 24 hours'], [6, 'Last 6 hours'], [1, 'Last hour']]) {
        const o = el('option', '', t); o.value = v; if (v === S.histHours) o.selected = true; sel.appendChild(o);
      }
      sel.onchange = () => { S.histHours = Number(sel.value); loadHistory(); };
      bar.appendChild(el('span', 'dim', 'Settled windows from the decision log on disk'));
      bar.appendChild(sel);
      const stats = el('div', 'stats'), grid = el('div', 'perf');
      const a = el('div'), b = el('div');
      a.appendChild(el('h2', '', 'Cumulative realized PnL, USDC')); const ca = el('div', 'chart'); a.appendChild(ca);
      b.appendChild(el('h2', '', 'PnL per settled window, USDC (blue gain, red loss)')); const cb = el('div', 'chart'); b.appendChild(cb);
      grid.appendChild(a); grid.appendChild(b);
      host.replaceChildren(bar, stats, grid);
      perfCharts = {
        cum: new Chart(ca, { series: [{ key: 'cum', name: 'Cumulative PnL', color: C.s1 }], yFmt: (v) => signed(v, 2), zero: true, minPad: 0.5, empty: 'No settled windows in this range' }),
        bars: new Bars(cb, { yFmt: (v) => signed(v, 2), zero: true, empty: 'No settled windows in this range' }),
      };
      S.sig.perf = null;
      if (!S.hist || Date.now() - S.histAt > 30000) loadHistory();
    }
    if (Date.now() - S.histAt > 60000) { S.histAt = Date.now(); loadHistory(); }
    const rep = S.hist;
    if (!rep || !rep.summary) return;
    const sig = JSON.stringify(rep.summary) + rep.hours;
    if (S.sig.perf === sig) return; S.sig.perf = sig;
    const s = rep.summary, pct = (v) => (v == null ? '-' : Math.round(v * 100) + '%');
    host.querySelector('.stats').replaceChildren(kv([
      ['Settled windows', s.cycles + ' (' + s.traded + ' traded)'], ['Total PnL', signed(s.total)], ['Mean per window', signed(s.mean, 3)],
      ['Median per window', signed(s.median, 3)], ['Standard deviation', fmt(s.stdev, 3)], ['Win rate', pct(s.win_rate)],
      ['Best window', signed(s.best)], ['Worst window', signed(s.worst)], ['Max drawdown', signed(s.max_drawdown)],
      ['t-statistic of the mean', s.t_stat], ['Daily Sharpe (288 windows)', s.sharpe_daily], ['Sold the eventual winner', pct(s.sold_winner_pct)],
      ['Fills', s.fills], ['Shares sold per window', s.shares_per_window], ['Sold notional', fmt(s.volume)],
      ['Rebate estimate, not in PnL', signed(s.rebate_est)], ['One-sided windows', s.one_sided], ['Mean lean, shares', s.mean_lean],
    ]));
    perfCharts.cum.set((rep.equity || []).map(([x, cum]) => ({ x, cum })));
    const recent = S.hist.equity ? rep.equity.slice(-80) : [];
    let prev = rep.equity.length > recent.length ? rep.equity[rep.equity.length - recent.length - 1][1] : 0;
    perfCharts.bars.set(recent.map(([x, cum]) => {
      const v = cum - prev; prev = cum;
      return { v, label: clock(x - 300, false), title: 'Window ' + clock(x - 300, false) + ' to ' + clock(x, false), tip: [{ name: 'PnL', value: signed(v, 3) }, { name: 'Cumulative', value: signed(cum, 2) }] };
    }));
  }

  // ---------------------------------------------------------------- controls
  $('b-pause').onclick = () => control(S.status.paused ? 'resume' : 'pause');
  $('b-cancel').onclick = async () => {
    if (await ask('Cancel every resting order?', 'All quotes are pulled and quoting is paused so they are not placed again. Inventory is kept and still merges and redeems on schedule. Resume when ready.', { ok: 'Cancel all orders' })) control('cancel_all');
  };
  $('b-stop').onclick = async () => {
    if (S.status.emergency) {
      if (await ask('Clear the emergency stop?', 'Markets that were halted stay halted. New windows will be traded again.', { ok: 'Clear it' })) control('emergency_clear');
    } else if (await ask('Emergency stop?', 'Every open market is halted, all orders are cancelled, and nothing new is placed until you clear it. Held tokens are still merged and redeemed.', { ok: 'Stop everything' })) control('emergency_stop');
  };
  $('b-clear').onclick = async () => {
    const live = S.status.mode === 'LIVE';
    if (live && S.status.live_armed) { flash('Disarm live trading first. History cannot be cleared while the bot is trading.'); return; }
    const text = 'Orders, fills, windows, PnL and logs are removed from the terminal and the files are moved to an archive folder on the server.\n'
      + 'The daily loss and drawdown counters restart from zero.\n'
      + (live ? 'Your wallet and any shares in it are not touched.' : 'The paper account restarts with its starting balance.')
      + '\nType CLEAR to confirm.';
    const typed = await ask('Clear all trading history?', text, { input: 'CLEAR', ok: 'Clear history' });
    if (typed === null) return;
    if (await control('clear_history', { phrase: typed })) setTimeout(() => location.reload(), 1500);
  };
  $('b-arm').onclick = async () => {
    if (S.status.live_armed) {
      if (await ask('Disarm live trading?', 'The live loop stops and every resting order is cancelled.', { ok: 'Disarm' })) control('disarm_live');
      return;
    }
    const phrase = S.status.arm_phrase || 'ARM LIVE';
    const typed = await ask('Arm LIVE trading', 'This sends real orders with real money on Polymarket.\nType ' + phrase + ' to confirm.', { input: phrase, ok: 'Arm live trading' });
    if (typed !== null) { const res = await control('arm_live', { phrase: typed }); if (res) flash('Live trading is arming. Watch the status pill.', 'warn'); }
  };
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !$('modal').hidden) $('m-cancel').click(); });

  // ---------------------------------------------------------------- loop
  let queued = false;
  function render() {
    queued = false;
    renderHeader(); renderAlert(); renderTiles(); renderBook('Up'); renderBook('Down'); renderSide(); renderCharts(); renderTabs();
  }
  function schedule() { if (!queued) { queued = true; requestAnimationFrame(render); } }

  function connect() {
    const es = new EventSource('/api/stream');
    let fresh = true;
    es.onopen = () => { S.connected = true; fresh = true; };
    es.onmessage = (e) => {
      if (fresh) {  // a new stream replays its backlog from the start
        S.closed.clear(); S.fills = []; S.logs = []; S.cycles = []; S.marks = []; S.equity = []; S.sig = {};
        fresh = false;
      }
      try { merge(JSON.parse(e.data)); } catch (err) { return; }
      schedule();
    };
    es.onerror = () => { S.connected = false; schedule(); };
  }
  connect();
  setInterval(schedule, 1000);
})();
