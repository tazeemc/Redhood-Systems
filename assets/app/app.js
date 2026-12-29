/* RedHood Systems app — front end.
   Vanilla JS, no build step, no CDN. Talks only to the local server's /api. */
'use strict';

// ---------------------------------------------------------------------------
// state + small utilities
// ---------------------------------------------------------------------------
const store = {
  get(k, d) { try { const v = localStorage.getItem('rh.' + k); return v === null ? d : JSON.parse(v); } catch (e) { return d; } },
  set(k, v) { try { localStorage.setItem('rh.' + k, JSON.stringify(v)); } catch (e) { /* private mode */ } },
};

const S = {
  tab: 'overview',
  symbols: store.get('symbols', null),
  status: null,
  regime: null,
  regimeSel: store.get('regimeSel', null),
  kelly: null,
  kp: Object.assign({ fraction: 0.5, rf: 0.04, lookback: 252, equity: 100000, position_cap: 0.25,
                      gross_cap: 1, tail_budget: 0, long_only: true, regime_mode: 'market' }, store.get('kelly', {})),
  nar: null, narQ: '',
  job: null, logNext: 0, logLines: [], pollTimer: null,
};

const $ = (sel, el) => (el || document).querySelector(sel);
const view = $('#view');
const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const num = (v) => typeof v === 'number' && isFinite(v);
const pct = (v, d = 1) => (num(v) ? (v * 100).toFixed(d) + '%' : '—');
const spct = (v, d = 1) => (num(v) ? (v > 0 ? '+' : '') + (v * 100).toFixed(d) + '%' : '—');
const fx = (v, d = 2) => (num(v) ? v.toFixed(d) : '—');
const usd = (v) => (num(v) ? '$' + Math.round(v).toLocaleString('en-US') : '—');
const px = (v) => (num(v) ? v.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: v < 1 ? 5 : 2 }) : '—');
const sign = (v) => (num(v) ? (v > 0 ? 'up' : v < 0 ? 'down' : '') : 'dim');
const ago = (iso) => {
  if (!iso) return '—';
  const t = Date.parse(iso.length <= 19 && !/Z|[+-]\d\d:?\d\d$/.test(iso) ? iso + 'Z' : iso);
  if (isNaN(t)) return iso;
  const m = Math.max(0, Math.round((Date.now() - t) / 60000));
  if (m < 1) return 'just now';
  if (m < 60) return m + ' min ago';
  if (m < 2880) return Math.round(m / 60) + ' h ago';
  return Math.round(m / 1440) + ' d ago';
};
const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const REGIME_COLOR = () => ({ TRENDING: css('--trending'), CHOPPY: css('--choppy'), TRANSITION: css('--transition'), CRISIS: css('--crisis') });
const SERIES = () => [css('--c4'), css('--c1'), css('--c3'), css('--c5'), css('--c2'), css('--gold-hi')];

async function api(path, opts) {
  const r = await fetch(path, opts);
  let body = null;
  try { body = await r.json(); } catch (e) { /* non-JSON error page */ }
  if (!r.ok) throw new Error((body && body.detail) || `${r.status} ${r.statusText}`);
  return body;
}
const qs = (o) => Object.entries(o).filter(([, v]) => v !== null && v !== undefined && v !== '')
  .map(([k, v]) => `${k}=${encodeURIComponent(v)}`).join('&');

// ---------------------------------------------------------------------------
// canvas line chart (time series by index, or numeric x), with hover readout
// ---------------------------------------------------------------------------
function drawLines(canvas, o, hover) {
  const dpr = window.devicePixelRatio || 1;
  const W = canvas.clientWidth, H = o.height || 150;
  if (!W) return;
  canvas.style.height = H + 'px';
  canvas.width = Math.round(W * dpr); canvas.height = Math.round(H * dpr);
  const g = canvas.getContext('2d');
  g.setTransform(dpr, 0, 0, dpr, 0, 0);
  g.clearRect(0, 0, W, H);
  const bare = !!o.bare;
  const L = bare ? 0 : 46, R = bare ? 0 : 8, Tp = bare ? 2 : 8, B = bare ? 2 : (o.strip ? 24 : 18);
  const n = o.n || Math.max(0, ...o.series.map((s) => s.y.length));
  if (n < 2) return;
  let lo = Infinity, hi = -Infinity;
  o.series.forEach((s) => s.y.forEach((v) => { if (num(v)) { lo = Math.min(lo, v); hi = Math.max(hi, v); } }));
  (o.hlines || []).forEach((h) => { if (num(h.y)) { lo = Math.min(lo, h.y); hi = Math.max(hi, h.y); } });
  if (!isFinite(lo)) return;
  if (o.zero) lo = Math.min(lo, 0);
  if (hi === lo) { hi += 1; lo -= 1; }
  const pad = (hi - lo) * 0.08; lo -= o.zero && lo === 0 ? 0 : pad; hi += pad;
  const xn = o.xnum, x0 = xn ? xn[0] : 0, x1 = xn ? xn[xn.length - 1] : n - 1;
  const X = (i) => L + ((xn ? xn[i] : i) - x0) / (x1 - x0 || 1) * (W - L - R);
  const Y = (v) => Tp + (hi - v) / (hi - lo) * (H - Tp - B);
  const ink3 = css('--ink-3'), wire = css('--wire');
  g.font = '10.5px ' + css('--mono'); g.textBaseline = 'middle';

  if (!bare) {
    g.strokeStyle = wire; g.fillStyle = ink3; g.lineWidth = 1; g.textAlign = 'right';
    for (let k = 0; k <= 3; k++) {
      const v = lo + (hi - lo) * k / 3, y = Math.round(Y(v)) + 0.5;
      g.beginPath(); g.moveTo(L, y); g.lineTo(W - R, y); g.stroke();
      g.fillText(o.fmt ? o.fmt(v) : fx(v), L - 6, y);
    }
    g.textAlign = 'center'; g.textBaseline = 'alphabetic';
    const ticks = 4;
    for (let k = 0; k <= ticks; k++) {
      const i = Math.round((n - 1) * k / ticks);
      const label = o.xfmt ? o.xfmt(i) : (o.x ? String(o.x[i]).slice(2, 10) : '');
      g.textAlign = k === 0 ? 'left' : k === ticks ? 'right' : 'center';
      g.fillText(label, X(i), H - 4);
    }
  }
  if (o.strip) {                                   // regime ribbon under the plot
    const col = REGIME_COLOR(), y = H - B + 2, w = (W - L - R) / (n - 1);
    for (let i = 0; i < n; i++) { g.fillStyle = col[o.strip[i]] || ink3; g.fillRect(X(i) - w / 2, y, w + 0.6, 4); }
  }
  (o.hlines || []).forEach((h) => {
    if (!num(h.y)) return;
    const y = Math.round(Y(h.y)) + 0.5;
    g.strokeStyle = h.color; g.setLineDash([4, 4]); g.lineWidth = 1;
    g.beginPath(); g.moveTo(L, y); g.lineTo(W - R, y); g.stroke(); g.setLineDash([]);
    if (h.label && !bare) { g.fillStyle = h.color; g.textAlign = 'left'; g.textBaseline = 'bottom'; g.fillText(h.label, L + 4, y - 2); }
  });
  o.series.forEach((s) => {
    g.strokeStyle = s.color; g.lineWidth = s.width || 1.5; g.setLineDash(s.dash || []);
    g.beginPath(); let pen = false;
    s.y.forEach((v, i) => { if (!num(v)) { pen = false; return; } const a = X(i), b = Y(v); if (pen) g.lineTo(a, b); else g.moveTo(a, b); pen = true; });
    g.stroke(); g.setLineDash([]);
  });
  (o.markers || []).forEach((m) => {
    if (!num(m.x) || !num(m.y)) return;
    const a = L + (m.x - x0) / (x1 - x0 || 1) * (W - L - R), b = Y(m.y);
    g.fillStyle = m.color; g.beginPath(); g.arc(a, b, 3.5, 0, 6.3); g.fill();
    if (m.label) { g.textAlign = 'left'; g.textBaseline = 'bottom'; g.fillText(m.label, a + 5, b - 3); }
  });
  if (hover != null && !bare) {
    const a = Math.round(X(hover)) + 0.5;
    g.strokeStyle = css('--wire-2'); g.beginPath(); g.moveTo(a, Tp); g.lineTo(a, H - B); g.stroke();
    o.series.forEach((s) => { const v = s.y[hover]; if (num(v)) { g.fillStyle = s.color; g.beginPath(); g.arc(X(hover), Y(v), 2.5, 0, 6.3); g.fill(); } });
  }
  canvas._geom = { L, R, W, n, xn, x0, x1 };
}

function chart(el, o) {
  const canvas = $('canvas', el), read = $('.read', el);
  const base = () => { if (read) read.textContent = o.title || ''; };
  drawLines(canvas, o); base();
  if (o.bare) return;
  canvas.onmousemove = (ev) => {
    const gm = canvas._geom; if (!gm) return;
    const f = Math.min(1, Math.max(0, (ev.offsetX - gm.L) / (gm.W - gm.L - gm.R)));
    let i;
    if (gm.xn) { const xv = gm.x0 + f * (gm.x1 - gm.x0); i = gm.xn.reduce((b, v, k) => (Math.abs(v - xv) < Math.abs(gm.xn[b] - xv) ? k : b), 0); }
    else i = Math.round(f * (gm.n - 1));
    drawLines(canvas, o, i);
    if (read) {
      const xl = o.xfmt ? o.xfmt(i) : (o.x ? o.x[i] : i);
      read.textContent = xl + '  ' + o.series.filter((s) => s.name).map((s) => `${s.name} ${o.fmt ? o.fmt(s.y[i]) : fx(s.y[i])}`).join('  ') +
        (o.strip ? '  ' + o.strip[i] : '');
    }
  };
  canvas.onmouseleave = () => { drawLines(canvas, o); base(); };
}
const chartBox = (id, cls) => `<div class="chart ${cls || ''}" id="${id}"><canvas></canvas><div class="read"></div></div>`;
let redraw = [];                                   // charts to repaint on resize
const plot = (id, o) => { const el = document.getElementById(id); if (el) { chart(el, o); redraw.push([el, o]); } };
let rz; window.addEventListener('resize', () => { clearTimeout(rz); rz = setTimeout(() => redraw.forEach(([el, o]) => chart(el, o)), 120); });

// ---------------------------------------------------------------------------
// data loading
// ---------------------------------------------------------------------------
function setFeed(items) {
  const el = $('#feed');
  const src = items.map((i) => i.source);
  const kind = src.every((s) => s === 'live') ? 'live' : src.some((s) => s === 'none') ? 'none' : src.some((s) => s === 'db') ? 'db' : 'stale';
  const text = { live: 'LIVE', db: 'DB CACHE', stale: 'STALE', none: 'NO DATA' }[kind];
  el.className = 'feed ' + kind;
  el.textContent = '● ' + text;
  const bad = items.filter((i) => i.error);
  el.title = bad.length ? bad.map((i) => `${i.symbol}: ${i.source} (${i.error})`).join('\n') : 'Live daily closes from Yahoo Finance';
}

async function loadStatus() {
  S.status = await api('/api/status?' + qs({ equity: S.kp.equity }));
  if (!S.symbols) S.symbols = S.status.defaults.slice();
  $('#syms').value = S.symbols.join(', ');
  const db = S.status.db;
  $('#foot-left').textContent = `v${S.status.version} · db ${db.exists ? (db.counts.runs || 0) + ' runs, ' + (db.counts.narratives || 0) + ' narratives' : 'not created yet'}`;
  return S.status;
}

async function loadRegime(force) {
  S.regime = await api('/api/regime?' + qs({ symbols: S.symbols.join(','), equity: S.kp.equity, refresh: force ? 'true' : null }));
  setFeed(S.regime.items);
  if (!S.regimeSel || !S.regime.items.some((i) => i.symbol === S.regimeSel)) S.regimeSel = S.regime.items.length ? S.regime.items[0].symbol : null;
  return S.regime;
}

async function loadKelly() {
  const market = S.status ? S.status.market_symbol : 'SPY';
  let syms = S.symbols.filter((s) => s !== market);
  if (!syms.length) syms = S.symbols.slice();
  S.kelly = await api('/api/kelly?' + qs(Object.assign({ symbols: syms.join(',') }, S.kp)));
  return S.kelly;
}

// ---------------------------------------------------------------------------
// OVERVIEW
// ---------------------------------------------------------------------------
function regimeCard(it, i) {
  const r = it.regime;
  if (!r) {
    return `<div class="panel card" data-sym="${esc(it.symbol)}"><div class="body"><div class="head"><span class="sym">${esc(it.symbol)}</span><span class="tag CRISIS">NO DATA</span></div>
      <p class="note err">${esc(it.error || 'not enough price history')}</p></div></div>`;
  }
  return `<div class="panel card" data-sym="${esc(it.symbol)}" tabindex="0" role="button" aria-label="Open ${esc(it.symbol)} regime detail"><div class="body">
    <div class="head"><span class="sym">${esc(it.symbol)}</span><span class="tag ${r.label}">${r.label}</span></div>
    <div class="head"><span class="big">${px(it.last)}</span><span class="${sign(it.chg)}">${spct(it.chg, 2)}</span></div>
    <div class="chart" id="spark${i}"><canvas></canvas></div>
    <dl class="kv">
      <dt>Temperature</dt><dd class="${r.hot ? 'CHOPPY' : ''}">${pct(r.temperature)} <span class="dim">/ base ${pct(r.base_temp, 0)}</span></dd>
      <dt>Disorder &eta;</dt><dd>${fx(r.eta, 3)} <span class="dim">/ eq ${fx(r.eta_eq, 3)}</span></dd>
      <dt>Departure D</dt><dd class="${r.warning ? 'TRANSITION' : ''}">${fx(r.kl_divergence, 3)} <span class="dim">/ thr ${fx(r.kl_threshold, 3)}</span></dd>
      <dt>Signal multiplier</dt><dd><b>${fx(r.signal_multiplier, 2)}&times;</b></dd>
      <dt>Held for</dt><dd>${r.streak} session${r.streak === 1 ? '' : 's'}</dd>
    </dl>
    <div class="sub">${esc(r.description)} · as of ${esc(r.as_of)}${it.source !== 'live' ? ' · ' + esc(it.source.toUpperCase()) : ''}</div>
  </div></div>`;
}

function alphaTable(alpha) {
  if (!alpha || !alpha.by_horizon || !Object.values(alpha.by_horizon).some(Boolean)) {
    return '<div class="empty">No realised returns yet. They appear once narratives have aged 5+ trading days and prices are cached.</div>';
  }
  const rows = Object.entries(alpha.by_horizon).filter(([, v]) => v).map(([h, v]) =>
    `<tr><td>${esc(h)}</td><td>${v.n}</td><td>${pct(v.win, 0)}</td><td class="${sign(v.raw_mean)}">${spct(v.raw_mean, 2)}</td>
     <td class="${sign(v.exc_mean)}">${spct(v.exc_mean, 2)}</td><td>${pct(v.beat, 0)}</td></tr>`).join('');
  return `<div class="scroll"><table><thead><tr><th>Horizon</th><th>N</th><th>Win</th><th>Mean</th><th>vs SPY</th><th>Beat SPY</th></tr></thead><tbody>${rows}</tbody></table></div>`;
}

function renderOverview() {
  const st = S.status, db = st.db, items = S.regime.items;
  const heat = db.heat, run = db.latest_run;
  const used = heat ? Math.min(1, heat.heat / 0.06) : 0;
  const tiles = `
    <div class="panel"><h2>Portfolio heat <span>Seykota, from the open book</span></h2><div class="body">
      ${heat ? `<div class="big">${pct(heat.heat, 2)}</div><div class="meter"><i class="${used >= 1 ? 'bad' : ''}" style="width:${(used * 100).toFixed(0)}%"></i></div>
      <div class="sub">${heat.open_positions} open positions · ${pct(1 - used, 0)} of the 6% budget left</div>` : '<div class="empty">No ledger yet</div>'}
    </div></div>
    <div class="panel"><h2>Latest run <span>${run ? '#' + run.id : ''}</span></h2><div class="body">
      ${run ? `<div class="big">${esc(ago(run.at))}</div><div class="sub">${run.feeds} feeds → ${run.nar} narratives · ${run.hours}h window</div>` : '<div class="empty">No runs yet — start one in Pipeline</div>'}
    </div></div>
    <div class="panel"><h2>Database</h2><div class="body">
      ${db.exists ? `<dl class="kv"><dt>Runs</dt><dd>${db.counts.runs ?? '—'}</dd><dt>Narratives</dt><dd>${db.counts.narratives ?? '—'}</dd>
      <dt>Feeds</dt><dd>${db.counts.feeds ?? '—'}</dd><dt>Price bars</dt><dd>${db.counts.prices ?? '—'}</dd></dl>` : '<div class="empty">redhood.db not created yet</div>'}
    </div></div>
    <div class="panel"><h2>Claude API</h2><div class="body">
      <div class="big ${st.has_api_key ? 'up' : 'down'}">${st.has_api_key ? 'READY' : 'NO KEY'}</div>
      <div class="sub">${st.has_api_key ? 'ANTHROPIC_API_KEY is set' : 'Add ANTHROPIC_API_KEY to .env and restart'}</div>
    </div></div>`;
  view.innerHTML = `<div class="stack">
    <div class="grid g-cards">${items.map(regimeCard).join('')}</div>
    <div class="grid g-4">${tiles}</div>
    <div class="grid g-2">
      <div class="panel"><h2>Realised alpha <span>long-side pairs vs SPY</span></h2>${alphaTable(db.alpha)}</div>
      <div class="panel"><h2>Latest narratives <span><a href="#narratives">all →</a></span></h2><div id="ov-nar"><div class="loading">Loading…</div></div></div>
    </div></div>`;
  items.forEach((it, i) => {
    if (!it.history) return;
    plot('spark' + i, { bare: true, height: 44, series: [{ y: it.history.close.slice(-90), color: REGIME_COLOR()[it.regime.label], width: 1.4 }] });
  });
  view.querySelectorAll('.card[data-sym]').forEach((c) => {
    const go = () => { S.regimeSel = c.dataset.sym; store.set('regimeSel', S.regimeSel); location.hash = 'regime'; };
    c.onclick = go; c.onkeydown = (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); go(); } };
  });
  api('/api/narratives?limit=5').then((d) => {
    const el = $('#ov-nar'); if (!el) return;
    el.innerHTML = d.narratives.length ? d.narratives.map((n) => narCard(n, true)).join('') : `<div class="empty">${esc(d.error || 'No narratives yet')}</div>`;
  }).catch((e) => { const el = $('#ov-nar'); if (el) el.innerHTML = `<div class="empty err">${esc(e.message)}</div>`; });
}

// ---------------------------------------------------------------------------
// REGIME
// ---------------------------------------------------------------------------
function renderRegime() {
  const items = S.regime.items, sel = items.find((i) => i.symbol === S.regimeSel) || items[0];
  const rows = items.map((it) => {
    const r = it.regime;
    return `<tr class="click ${it === sel ? 'sel' : ''}" data-sym="${esc(it.symbol)}"><td><b>${esc(it.symbol)}</b></td>
      <td>${r ? `<span class="${r.label}">${r.label}</span>` : '<span class="err">n/a</span>'}</td><td>${r ? pct(r.temperature) : '—'}</td><td>${r ? fx(r.signal_multiplier, 2) + '×' : '—'}</td></tr>`;
  }).join('');
  let detail = '<div class="panel"><div class="empty">No price data for this symbol.</div></div>';
  if (sel && sel.regime) {
    const r = sel.regime;
    detail = `
      <div class="panel"><h2>${esc(sel.symbol)} ${sel.name ? '· ' + esc(sel.name) : ''} <span>${px(sel.last)} <b class="${sign(sel.chg)}">${spct(sel.chg, 2)}</b></span></h2>
        <div class="body grid g-4">
          <div><div class="sub">REGIME</div><div class="big ${r.label}">${r.label}</div><div class="sub">${esc(r.description)}</div></div>
          <div><div class="sub">TEMPERATURE (20d ann. vol)</div><div class="big">${pct(r.temperature)}</div><div class="sub">base ${pct(r.base_temp, 0)} · ${r.hot ? 'HOT' : 'cool'}</div></div>
          <div><div class="sub">OCCUPATION ENTROPY</div><div class="big">${fx(r.entropy, 3)}</div><div class="sub">η ${fx(r.eta, 3)} · eq ${fx(r.entropy_eq, 3)} · crisis band &gt; ${fx(r.entropy_hi, 3)}</div></div>
          <div><div class="sub">SIGNAL MULTIPLIER</div><div class="big">${fx(r.signal_multiplier, 2)}×</div><div class="sub">heat budget ${pct(r.heat_budget, 0)}${r.warning ? ' · <span class="TRANSITION">DRIFT ALERT</span>' : ''}</div></div>
        </div></div>
      <div class="panel"><h2>Price <span>ribbon = regime on each session</span></h2>${chartBox('rg-px')}
        <div class="legend"><span><i class="sq" style="background:var(--trending)"></i>TRENDING</span><span><i class="sq" style="background:var(--choppy)"></i>CHOPPY</span>
        <span><i class="sq" style="background:var(--transition)"></i>TRANSITION</span><span><i class="sq" style="background:var(--crisis)"></i>CRISIS</span></div></div>
      <div class="grid g-2">
        <div class="panel"><h2>Temperature T</h2>${chartBox('rg-t')}</div>
        <div class="panel"><h2>Disorder ratio <span>η = S / ln k</span></h2>${chartBox('rg-eta')}
          <div class="legend"><span><i style="background:var(--c4)"></i>observed</span><span><i style="background:var(--ink-3)"></i>equilibrium at current T</span></div></div>
      </div>
      <div class="grid g-2">
        <div class="panel"><h2>Departure from Boltzmann D (KL)</h2>${chartBox('rg-d')}</div>
        <div class="panel"><h2>Signal multiplier</h2>${chartBox('rg-m')}</div>
      </div>`;
  }
  view.innerHTML = `<div class="grid g-side">
    <div class="stack">
      <div class="panel"><h2>Symbols</h2><table><thead><tr><th>Sym</th><th>Regime</th><th>T</th><th>Mult</th></tr></thead><tbody>${rows}</tbody></table></div>
      <div class="panel"><h2>How to read it</h2><div class="body note">
        <p><b class="TRENDING">TRENDING</b> cool, equilibrium — signals pass at full or amplified size.</p>
        <p><b class="CHOPPY">CHOPPY</b> hot, occupation still in band — sized down by (T<sub>base</sub>/T)².</p>
        <p><b class="TRANSITION">TRANSITION</b> cool but the return shape is drifting from Boltzmann — never amplified.</p>
        <p><b class="CRISIS">CRISIS</b> hot and spread beyond the base band — new entries blocked (0×).</p>
        <p class="dim">Base temperature is 15% annualised for every symbol, so an asset that normally runs hotter (crypto) reads CHOPPY or CRISIS most of the time. That is the detector's definition, not a data fault.</p>
      </div></div>
    </div>
    <div class="stack">${detail}</div></div>`;
  view.querySelectorAll('tr[data-sym]').forEach((tr) => { tr.onclick = () => { S.regimeSel = tr.dataset.sym; store.set('regimeSel', S.regimeSel); render(); }; });
  if (!sel || !sel.history) return;
  const h = sel.history, th = sel.thresholds, c = SERIES();
  plot('rg-px', { x: h.date, strip: h.label, height: 230, fmt: px, series: [{ name: sel.symbol, y: h.close, color: css('--ink'), width: 1.4 }] });
  plot('rg-t', { x: h.date, height: 150, fmt: (v) => pct(v, 0), series: [{ name: 'T', y: h.T, color: c[3] }],
    hlines: [{ y: th.base_temp, color: css('--choppy'), label: 'base ' + pct(th.base_temp, 0) }] });
  plot('rg-eta', { x: h.date, height: 150, fmt: (v) => fx(v, 2), series: [{ name: 'η', y: h.eta, color: c[0] }, { name: 'eq', y: h.eta_eq, color: css('--ink-3'), dash: [3, 3], width: 1 }],
    hlines: [{ y: th.eta_hi, color: css('--crisis'), label: 'crisis band' }] });
  plot('rg-d', { x: h.date, height: 150, zero: true, fmt: (v) => fx(v, 2), series: [{ name: 'D', y: h.D, color: c[4] }],
    hlines: [{ y: th.kl, color: css('--transition'), label: 'drift threshold' }] });
  plot('rg-m', { x: h.date, height: 150, zero: true, fmt: (v) => fx(v, 2) + '×', series: [{ name: 'mult', y: h.mult, color: css('--gold-hi') }],
    hlines: [{ y: 1, color: css('--ink-3'), label: '1×' }] });
}

// ---------------------------------------------------------------------------
// KELLY
// ---------------------------------------------------------------------------
function kellyControls() {
  const p = S.kp;
  return `<div class="panel"><h2>Sizing inputs <span>applied to the symbols in the top bar${S.status ? ', excluding ' + esc(S.status.market_symbol) : ''}</span></h2>
  <form class="body controls" id="kform">
    <div><label for="k-fraction">Kelly fraction <b id="k-fraction-v">${fx(p.fraction, 2)}</b></label><input type="range" id="k-fraction" min="0.05" max="1" step="0.05" value="${p.fraction}"></div>
    <div><label for="k-rf">Risk-free rate %</label><input type="number" id="k-rf" min="-5" max="25" step="0.25" value="${(p.rf * 100).toFixed(2)}"></div>
    <div><label for="k-lookback">Lookback (days)</label><input type="number" id="k-lookback" min="20" max="504" step="1" value="${p.lookback}"></div>
    <div><label for="k-equity">Equity $</label><input type="number" id="k-equity" min="100" step="100" value="${p.equity}"></div>
    <div><label for="k-cap">Position cap %</label><input type="number" id="k-cap" min="1" max="500" step="1" value="${(p.position_cap * 100).toFixed(0)}"></div>
    <div><label for="k-gross">Gross cap %</label><input type="number" id="k-gross" min="1" max="1000" step="5" value="${(p.gross_cap * 100).toFixed(0)}"></div>
    <div><label for="k-tail" title="Scale the book down so that every asset's 1-in-250-day loss landing together costs at most this share of equity. 0 = off.">Tail budget % (0 = off)</label><input type="number" id="k-tail" min="0" max="100" step="0.5" value="${(p.tail_budget * 100).toFixed(1)}"></div>
    <div><label for="k-mode">Regime scaling</label><select id="k-mode">
      <option value="market"${p.regime_mode === 'market' ? ' selected' : ''}>Market (SPY)</option>
      <option value="asset"${p.regime_mode === 'asset' ? ' selected' : ''}>Per asset</option>
      <option value="off"${p.regime_mode === 'off' ? ' selected' : ''}>Off</option></select></div>
    <label class="check"><input type="checkbox" id="k-long"${p.long_only ? ' checked' : ''}>Long only</label>
  </form></div>`;
}

function tailPanel(k) {
  const t = k.tail, n = t.one_in_n;
  const rows = k.assets.map((a) => {
    const x = a.tail;
    return `<tr><td><b>${esc(a.symbol)}</b></td><td class="strong">${fx(x.alpha)}</td><td>${num(x.alpha_lo) ? fx(x.alpha_lo, 1) + '–' + fx(x.alpha_hi, 1) : '—'}</td><td>${fx(x.alpha_rank)}</td>
      <td class="strong">${pct(x.loss_1_in_n)}</td><td>${pct(x.worst)}</td><td>${pct(Math.abs(a.weight || 0) * x.loss_1_in_n, 2)}</td></tr>`;
  }).join('');
  const flags = k.assets.filter((a) => a.tail.flags.length)
    .map((a) => `<div class="warnbox"><b>${esc(a.symbol)}</b>: ${esc(a.tail.flags.join('; '))}</div>`).join('');
  const line = !t.budget ? `Tail budget is off. If every 1-in-${n}-day loss landed together the book would lose <b>${pct(t.heat, 2)}</b> of equity.`
    : t.scale < 1 ? `Tail budget <b>${pct(t.budget)}</b> is binding: the book was scaled by ${fx(t.scale, 2)}× (joint tail loss ${pct(t.heat_before, 2)} → ${pct(t.heat, 2)}).`
      : `Within the ${pct(t.budget)} tail budget: joint tail loss ${pct(t.heat, 2)} of equity.`;
  return `<div class="panel"><h2>Tail risk <span>what mean and variance miss</span></h2>
    <div class="scroll"><table><thead><tr><th>Asset</th><th>Tail index (Hill)</th><th>95% band</th><th>Tail index (rank)</th><th>1-in-${n}-day loss</th><th>Worst seen</th><th>Hit to equity</th></tr></thead><tbody>${rows}</tbody></table></div>
    <div class="body note stack"><div>${line}</div>
      <div class="dim">Tail index α: lower = heavier tail. At or below 2 variance does not exist; at or below 4 kurtosis does not. Odds are over all days, not losing days. The band assumes independent days, so the real uncertainty is wider.</div>${flags}</div></div>`;
}

function renderKelly() {
  const k = S.kelly;
  let body;
  if (k.error || !k.assets.length) {
    body = `<div class="panel"><div class="empty err">${esc(k.error || 'No assets to size')}${k.missing && k.missing.length ? ' — no prices for ' + esc(k.missing.join(', ')) : ''}</div></div>`;
  } else {
    const rg = k.regime;
    const rgText = rg.mode === 'market' ? `${esc(rg.symbol)} is <b class="${rg.label || ''}">${rg.label || 'unknown'}</b> → book scaled by ${fx(Math.min(1, rg.multiplier), 2)}×${rg.multiplier > 1 ? ` (detector says ${fx(rg.multiplier, 2)}×, clamped to 1×)` : ''}`
      : rg.mode === 'asset' ? 'each asset scaled by its own regime multiplier (clamped to 1×)' : 'regime scaling off';
    const rows = k.assets.map((a) => `<tr><td><b>${esc(a.symbol)}</b></td><td class="${sign(a.mu)}">${spct(a.mu)}</td><td>${pct(a.sigma)}</td><td>${fx(a.sharpe)}</td>
      <td>${pct(a.kelly_uni, 0)}</td><td>${pct(a.kelly_multi, 0)}</td><td>${pct(a.fractional, 0)}</td><td>${fx(a.regime_mult, 2)}×</td>
      <td class="strong">${pct(a.weight)}</td><td class="strong">${usd(a.dollars)}</td></tr>`).join('');
    const scale = Math.max(0.01, ...k.assets.flatMap((a) => [a.kelly_uni, a.kelly_multi, a.fractional, a.weight].map((v) => Math.abs(v || 0))));
    const bar = (label, v, color) => `<span class="dim">${label}</span><div class="track"><i style="width:${Math.min(100, Math.abs(v || 0) / scale * 100).toFixed(1)}%;background:${color}"></i></div><span>${pct(v, 0)}</span>`;
    const bars = k.assets.map((a) => `<div class="grp">${esc(a.symbol)}</div>${bar('Univariate', a.kelly_uni, 'var(--c2)')}${bar('Multivariate', a.kelly_multi, 'var(--c4)')}${bar('Fractional', a.fractional, 'var(--gold)')}${bar('Final', a.weight, 'var(--brand-hi)')}`).join('');
    const corr = k.assets.length > 1 ? `<div class="scroll"><table><thead><tr><th></th>${k.assets.map((a) => `<th>${esc(a.symbol)}</th>`).join('')}</tr></thead><tbody>
      ${k.corr.map((row, i) => `<tr><td><b>${esc(k.assets[i].symbol)}</b></td>${row.map((v) => `<td>${fx(v, 2)}</td>`).join('')}</tr>`).join('')}</tbody></table></div>` : '<div class="empty">Add a second asset to see correlations.</div>';
    const pf = k.portfolio;
    body = `
      <div class="panel"><h2>Position sizes <span>${k.n_days} common sessions, ${esc(k.from)} → ${esc(k.to)}</span></h2>
        <div class="scroll"><table><thead><tr><th>Asset</th><th>Mean ann.</th><th>Vol ann.</th><th>Sharpe</th><th>Kelly (uni)</th><th>Kelly (multi)</th><th>× fraction</th><th>Regime</th><th>Weight</th><th>Size</th></tr></thead>
        <tbody>${rows}</tbody></table></div>
        <div class="body note">${rgText}. Gross exposure <b>${pct(k.gross)}</b>, cash <b>${pct(k.cash)}</b>.
          Book: expected return ${spct(pf.mu)}, volatility ${pct(pf.sigma)}, log-growth ${spct(pf.growth)}/yr, Sharpe ${fx(pf.sharpe)}.</div>
        ${k.missing.length ? `<div class="body"><div class="warnbox">No prices for ${esc(k.missing.join(', '))} — left out of the book.</div></div>` : ''}
      </div>
      <div class="grid g-2">
        <div class="panel"><h2>Kelly growth curves <span>g(f) = r + f(μ−r) − ½f²σ²</span></h2>${chartBox('k-curve')}<div class="legend" id="k-legend"></div></div>
        <div class="panel"><h2>Weights by layer <span>fraction of equity</span></h2><div class="body"><div class="bars">${bars}</div></div></div>
      </div>
      ${tailPanel(k)}
      <div class="grid g-2">
        <div class="panel"><h2>Correlation <span>daily returns</span></h2>${corr}</div>
        <div class="panel"><h2>Caveat</h2><div class="body note">
          <p>μ is a trailing ${k.params.lookback}-day sample mean. It is the noisiest input here and Kelly is linear in it: a strong year produces a large full-Kelly weight that the next year will not honour.</p>
          <p>That is what the fraction, the position cap and the regime multiplier are for. Treat the <b>Weight</b> column as an upper bound, not a target.</p>
        </div></div>
      </div>`;
  }
  view.innerHTML = `<div class="stack">${kellyControls()}${body}</div>`;
  bindKelly();
  if (k.error || !k.assets.length) return;
  const cols = SERIES();
  // Each asset has its own f range (0..2f*); plot on a shared numeric axis.
  const top = Math.max(...k.assets.map((a) => a.curve.f[a.curve.f.length - 1]));
  const xnum = Array.from({ length: 61 }, (_, i) => top * i / 60);
  const g = (a, f) => k.params.rf + f * (a.mu - k.params.rf) - 0.5 * f * f * a.sigma * a.sigma;
  plot('k-curve', { xnum, height: 250, fmt: (v) => pct(v, 0), xfmt: (i) => 'f=' + pct(xnum[i], 0),
    series: k.assets.map((a, i) => ({ name: a.symbol, color: cols[i % cols.length], y: xnum.map((f) => (f <= a.curve.f[a.curve.f.length - 1] * 1.0001 ? g(a, f) : null)) })),
    hlines: [{ y: k.params.rf, color: css('--ink-3'), label: 'risk-free ' + pct(k.params.rf) }],
    markers: k.assets.flatMap((a, i) => (a.curve.f_star > 0 ? [
      { x: a.curve.f_star, y: a.curve.g_star, color: cols[i % cols.length], label: 'f*' },
      { x: a.curve.f_star * k.params.fraction, y: g(a, a.curve.f_star * k.params.fraction), color: css('--gold-hi') }] : [])) });
  $('#k-legend').innerHTML = k.assets.map((a, i) => `<span><i style="background:${cols[i % cols.length]}"></i>${esc(a.symbol)} (${a.curve.f_star > 0 ? 'f* ' + pct(a.curve.f_star, 0) : 'no edge over risk-free'})</span>`).join('') +
    '<span><i class="sq" style="background:var(--gold-hi);border-radius:50%"></i>fractional Kelly</span>';
}

let kTimer;
function bindKelly() {
  const f = $('#kform'); if (!f) return;
  const read = () => {
    const n = (id, d) => { const v = parseFloat($(id).value); return isFinite(v) ? v : d; };
    Object.assign(S.kp, {
      fraction: n('#k-fraction', 0.5), rf: n('#k-rf', 4) / 100, lookback: Math.round(n('#k-lookback', 252)),
      equity: n('#k-equity', 100000), position_cap: n('#k-cap', 25) / 100, gross_cap: n('#k-gross', 100) / 100, tail_budget: n('#k-tail', 0) / 100,
      regime_mode: $('#k-mode').value, long_only: $('#k-long').checked,
    });
    store.set('kelly', S.kp);
  };
  f.oninput = (e) => {
    if (e.target.id === 'k-fraction') $('#k-fraction-v').textContent = fx(parseFloat(e.target.value), 2);
    read(); clearTimeout(kTimer);
    kTimer = setTimeout(async () => {
      const focus = document.activeElement && document.activeElement.id;
      try { await loadKelly(); } catch (err) { return fail(err); }
      if (S.tab !== 'kelly') return;
      redraw = []; renderKelly();
      if (focus && document.getElementById(focus)) document.getElementById(focus).focus();
    }, 350);
  };
  f.onsubmit = (e) => e.preventDefault();
}

// ---------------------------------------------------------------------------
// NARRATIVES
// ---------------------------------------------------------------------------
function narCard(n, compact) {
  const g = n.g, tk = (n.tk || []).map((t) => `<span class="chip ${/long/i.test(t.side || '') ? 'long' : /short/i.test(t.side || '') ? 'short' : ''}">${esc(t.t)}${t.side ? ' ' + esc(String(t.side).toLowerCase().replace('_', ' ')) : ''}</span>`).join('');
  const ent = n.ent >= 7 ? 'CRISIS' : n.ent >= 4 ? 'CHOPPY' : 'TRENDING';
  const rets = (n.ret || []).map((r) => {
    const exc = num(r.td) && num(r.std) ? r.td - r.std : null;
    return `<tr><td><b>${esc(r.t)}</b></td><td>${esc(r.entry || '—')}</td><td class="${sign(r.h5)}">${spct(r.h5)}</td><td class="${sign(r.h20)}">${spct(r.h20)}</td>
      <td class="${sign(r.h60)}">${spct(r.h60)}</td><td class="${sign(r.td)}">${spct(r.td)}</td><td class="${sign(exc)}">${spct(exc)}</td></tr>`;
  }).join('');
  const list = (arr) => (arr && arr.length ? '<ul>' + arr.map((x) => `<li>${esc(x)}</li>`).join('') + '</ul>' : '');
  return `<article class="nar">
    <div class="meta">${g ? `<span class="grade" title="Hypothesis grade ${g.tot}/20">${esc(g.ltr)}</span>` : ''}
      <span class="${ent}">entropy ${n.ent}/10${n.band ? ' · ' + esc(n.band) : ''}</span>
      <span>run #${n.run} · ${esc(ago(n.at))}</span>${n.feeds ? `<span>${n.feeds} feeds</span>` : ''}${n.prior ? `<span>seen ${n.prior}× before</span>` : ''}</div>
    <h3>${esc(n.title)}</h3>
    <p><b>HYPOTHESIS</b> ${esc(n.hyp)}</p>
    ${tk ? `<div>${tk}</div>` : ''}
    ${compact ? '' : `<details><summary>Rationale, bear case, returns</summary>
      <p><b>WHY</b> ${esc(n.why)}</p>${n.bear ? `<p><b>BEAR CASE</b> ${esc(n.bear)}</p>` : ''}
      ${n.cat && n.cat.length ? `<p><b>CATALYSTS</b></p>${list(n.cat)}` : ''}${n.dis && n.dis.length ? `<p><b>DISCONFIRMING</b></p>${list(n.dis)}` : ''}
      ${rets ? `<div class="scroll"><table><thead><tr><th>Ticker</th><th>Entry</th><th>5d</th><th>20d</th><th>60d</th><th>To date</th><th>vs SPY</th></tr></thead><tbody>${rets}</tbody></table></div>` : ''}
    </details>`}
  </article>`;
}

async function loadNarratives() {
  S.nar = await api('/api/narratives?' + qs({ limit: 60, q: S.narQ }));
}

function renderNarratives() {
  const d = S.nar;
  view.innerHTML = `<div class="stack">
    <div class="panel"><div class="body row"><label for="nq" class="dim">FILTER</label>
      <input id="nq" placeholder="title, hypothesis or exact ticker" value="${esc(S.narQ)}" style="flex:1 1 260px;max-width:420px">
      <span class="dim">${d.narratives.length} of ${d.total} shown</span></div></div>
    <div class="panel"><h2>Narrative blotter <span>newest first</span></h2>
      ${d.narratives.length ? d.narratives.map((n) => narCard(n)).join('') : `<div class="empty">${esc(d.error || (S.narQ ? 'Nothing matches that filter.' : 'No narratives yet — run the pipeline.'))}</div>`}
    </div></div>`;
  const q = $('#nq'); let t;
  q.oninput = () => { clearTimeout(t); t = setTimeout(async () => {
    S.narQ = q.value.trim();
    try { await loadNarratives(); } catch (e) { return fail(e); }
    if (S.tab !== 'narratives') return;
    const pos = q.selectionStart; renderNarratives(); const nq = $('#nq'); nq.focus(); nq.setSelectionRange(pos, pos);
  }, 300); };
}

// ---------------------------------------------------------------------------
// PIPELINE
// ---------------------------------------------------------------------------
async function pollJob(reset) {
  if (reset) { S.logNext = 0; S.logLines = []; }
  const j = await api('/api/pipeline?since=' + S.logNext);
  S.job = j;
  if (j.lines.length) { S.logLines.push(...j.lines); if (S.logLines.length > 3000) S.logLines = S.logLines.slice(-3000); }
  S.logNext = j.next;
  if (S.tab === 'pipeline') paintJob(j.lines);
  clearTimeout(S.pollTimer);
  if (j.status === 'running') S.pollTimer = setTimeout(() => pollJob().catch(() => {}), 1000);
  else if (S._wasRunning) { S._wasRunning = false; loadStatus().then(() => { if (S.tab === 'pipeline') renderPipeline(); }).catch(() => {}); }
  if (j.status === 'running') S._wasRunning = true;
}

function paintJob(added) {
  const j = S.job, st = $('#job-status'), log = $('#job-log');
  if (!st || !log) return;
  st.className = 'status ' + j.status;
  st.textContent = j.status.toUpperCase() + (j.job ? ' · ' + j.job : '') + (j.returncode != null && j.status === 'failed' ? ' (exit ' + j.returncode + ')' : '');
  const stick = log.scrollTop + log.clientHeight >= log.scrollHeight - 30;
  if (added === null) log.textContent = S.logLines.join('\n');
  else if (added.length) log.textContent += (log.textContent ? '\n' : '') + added.join('\n');
  if (stick) log.scrollTop = log.scrollHeight;
  const busy = j.status === 'running';
  view.querySelectorAll('button[data-job]').forEach((b) => { b.disabled = busy || (b.dataset.job === 'aggregate' && !S.status.has_api_key); });
  const stop = $('#job-stop'); if (stop) stop.disabled = !busy;
}

function renderPipeline() {
  const st = S.status;
  const hours = store.get('hours', 1);
  view.innerHTML = `<div class="grid g-2">
    <div class="stack">
      <div class="panel"><h2>Run the pipeline</h2><div class="body stack">
        ${st.has_api_key ? '' : '<div class="warnbox">ANTHROPIC_API_KEY is not set. Add it to <b>.env</b> in the repo root and restart the app to enable aggregation runs.</div>'}
        <div class="row"><label for="p-hours" class="dim">HOURS OF FEEDS</label><input id="p-hours" type="number" min="0.1" max="168" step="0.25" value="${hours}" style="width:90px">
          <label class="row" style="gap:6px" title="${st.can_publish ? 'Push the report to GitHub Pages' : 'GITHUB_TOKEN is not set'}"><input type="checkbox" id="p-publish"${st.can_publish ? '' : ' disabled'} style="accent-color:var(--brand-hi)">Publish to GitHub Pages</label></div>
        <div class="row"><button class="btn primary" data-job="aggregate">▶ Run aggregation</button><span class="note">${esc(st.jobs.aggregate)}. Calls the Claude API.</span></div>
        <div class="row"><button class="btn" data-job="score">Score + returns</button><span class="note">${esc(st.jobs.score)}.</span></div>
        <div class="row"><button class="btn" data-job="terminal">Rebuild terminal</button><span class="note">${esc(st.jobs.terminal)}.</span></div>
      </div></div>
      <div class="panel"><h2>Run history</h2><div id="p-runs"><div class="loading">Loading…</div></div></div>
    </div>
    <div class="panel"><h2>Output <span id="job-status" class="status idle">IDLE</span></h2>
      <div class="body stack"><pre class="log" id="job-log" tabindex="0" aria-live="polite"></pre>
      <div class="row"><button class="btn" id="job-stop" disabled>■ Stop</button><span class="note" id="job-msg"></span></div></div></div>
  </div>`;
  view.querySelectorAll('button[data-job]').forEach((b) => { b.onclick = async () => {
    const h = parseFloat($('#p-hours').value) || 1; store.set('hours', h);
    $('#job-msg').textContent = '';
    try {
      await api('/api/pipeline/run', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ job: b.dataset.job, hours: h, publish: $('#p-publish').checked }) });
      $('#job-log').textContent = ''; await pollJob(true);
    } catch (e) { $('#job-msg').innerHTML = `<span class="err">${esc(e.message)}</span>`; }
  }; });
  $('#job-stop').onclick = () => api('/api/pipeline/stop', { method: 'POST' }).then(() => pollJob()).catch((e) => { $('#job-msg').textContent = e.message; });
  if (S.job) paintJob(null);
  pollJob(!S.job).catch(() => {});
  api('/api/narratives?limit=1').then((d) => {
    const el = $('#p-runs'); if (!el) return;
    el.innerHTML = d.runs.length ? `<div class="scroll"><table><thead><tr><th>Run</th><th>When</th><th>Window</th><th>Feeds</th><th>Narratives</th></tr></thead><tbody>
      ${d.runs.map((r) => `<tr><td>#${r.id}</td><td>${esc((r.at || '').slice(0, 16).replace('T', ' '))}</td><td>${r.hours}h</td><td>${r.feeds}</td><td>${r.nar}</td></tr>`).join('')}</tbody></table></div>`
      : `<div class="empty">${esc(d.error || 'No runs yet')}</div>`;
  }).catch(() => {});
}

// ---------------------------------------------------------------------------
// router
// ---------------------------------------------------------------------------
const TABS = ['overview', 'regime', 'kelly', 'narratives', 'pipeline'];
function fail(e) { view.innerHTML = `<div class="panel"><div class="empty err">${esc(e.message || e)}</div></div>`; }

async function render(force) {
  redraw = [];
  document.querySelectorAll('#tabs button').forEach((b) => b.setAttribute('aria-selected', b.dataset.tab === S.tab ? 'true' : 'false'));
  const tab = S.tab;
  try {
    if (!S.status) await loadStatus();
    if (tab === 'overview' || tab === 'regime') {
      if (!S.regime || force) { view.innerHTML = '<div class="loading">Fetching prices…</div>'; await loadRegime(force); }
      if (tab !== S.tab) return;
      (tab === 'overview' ? renderOverview : renderRegime)();
      return;
    }
    if (!S.regime) loadRegime().catch(() => {});   // keeps the price-source light honest on every tab
    if (tab === 'kelly') {
      if (!S.kelly || force) { view.innerHTML = '<div class="loading">Sizing the book…</div>'; await loadKelly(); }
      if (tab !== S.tab) return;
      renderKelly();
    } else if (tab === 'narratives') {
      if (!S.nar || force) await loadNarratives();
      if (tab !== S.tab) return;
      renderNarratives();
    } else renderPipeline();
  } catch (e) { if (tab === S.tab) fail(e); }
}

function go() {
  const h = location.hash.replace('#', '');
  S.tab = TABS.includes(h) ? h : 'overview';
  render();
}

async function refreshAll() {
  S.kelly = null; S.nar = null; S.status = null;
  await render(true);
}

document.querySelectorAll('#tabs button').forEach((b) => { b.onclick = () => { location.hash = b.dataset.tab; }; });
window.addEventListener('hashchange', go);
$('#symform').onsubmit = (e) => {
  e.preventDefault();
  const list = $('#syms').value.split(/[\s,;]+/).map((s) => s.trim().toUpperCase()).filter(Boolean);
  S.symbols = [...new Set(list)].slice(0, 12);
  if (!S.symbols.length) S.symbols = null;
  store.set('symbols', S.symbols);
  S.regime = null;
  refreshAll();
};
document.addEventListener('keydown', (e) => {
  if (e.ctrlKey || e.metaKey || e.altKey || /^(INPUT|SELECT|TEXTAREA)$/.test(e.target.tagName)) return;
  if (e.key >= '1' && e.key <= '5') location.hash = TABS[+e.key - 1];
  else if (e.key === '6') window.open('/terminal', '_blank', 'noopener');
  else if (e.key === 'r' || e.key === 'R') refreshAll();
});
setInterval(() => { if (!document.hidden && (S.tab === 'overview' || S.tab === 'regime')) loadRegime().then(() => render()).catch(() => {}); }, 5 * 60 * 1000);

go();
