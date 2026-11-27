// Delta India Terminal — Client Runtime
const IST_OFFSET_SEC = 19800; // Asia/Kolkata (UTC+05:30, no DST)

function toIstDate(unixSec) {
  return new Date((Number(unixSec || 0) + IST_OFFSET_SEC) * 1000);
}

function fmtIstDateTime(unixSec) {
  const iso = toIstDate(unixSec).toISOString();
  return `${iso.slice(5, 10)} ${iso.slice(11, 16)}`;
}

function fmtIstTime(unixSec) {
  return toIstDate(unixSec).toISOString().slice(11, 16);
}

function fmtIstChartTime(time) {
  const sec = typeof time === 'number'
    ? time
    : Date.UTC(time.year, time.month - 1, time.day) / 1000;
  const iso = toIstDate(sec).toISOString();
  return `${iso.slice(0, 10)} ${iso.slice(11, 16)} IST`;
}

function fmtIstTickMark(time, tickMarkType) {
  const sec = typeof time === 'number'
    ? time
    : Date.UTC(time.year, time.month - 1, time.day) / 1000;
  const iso = toIstDate(sec).toISOString();
  if (tickMarkType === 0) return iso.slice(0, 4);
  if (tickMarkType === 1 || tickMarkType === 2) return iso.slice(5, 10);
  if (tickMarkType === 4) return iso.slice(11, 19);
  return iso.slice(11, 16);
}

const chartOpts = {
  layout: { background: { color: '#0c0c0f' }, textColor: '#8b8b97', fontSize: 11 },
  grid: { vertLines: { color: '#18181d' }, horzLines: { color: '#18181d' } },
  localization: { timeFormatter: fmtIstChartTime },
  timeScale: {
    timeVisible: true,
    secondsVisible: false,
    borderColor: '#23232a',
    tickMarkFormatter: fmtIstTickMark,
  },
  rightPriceScale: { borderColor: '#23232a' },
};

const chartsAvailable = typeof LightweightCharts !== 'undefined';
let eqChart, eqSeries, ddChart, ddSeries, lcChart, cumRSeries, rollRSeries, rollWrSeries;
let drawerChart, drawerCandleSeries;
let drawerPriceLines = [];

if (chartsAvailable) {
  eqChart = LightweightCharts.createChart(document.getElementById('equity-chart'), chartOpts);
  eqSeries = eqChart.addAreaSeries({
    lineColor: '#3b82f6',
    topColor: 'rgba(59,130,246,0.22)',
    bottomColor: 'rgba(59,130,246,0.01)',
    lineWidth: 2,
  });

  ddChart = LightweightCharts.createChart(document.getElementById('dd-chart'), chartOpts);
  ddSeries = ddChart.addAreaSeries({
    lineColor: '#ef4444',
    topColor: 'rgba(239,68,68,0.02)',
    bottomColor: 'rgba(239,68,68,0.25)',
    lineWidth: 2,
  });

  lcChart = LightweightCharts.createChart(document.getElementById('learning-chart'), {
    ...chartOpts,
    leftPriceScale: { visible: true, borderColor: '#23232a' },
  });
  cumRSeries = lcChart.addLineSeries({ color: '#10b981', lineWidth: 2, title: 'Cum R', priceScaleId: 'right' });
  rollRSeries = lcChart.addLineSeries({ color: '#f59e0b', lineWidth: 2, title: 'Roll10 Exp R', priceScaleId: 'left' });
  rollWrSeries = lcChart.addLineSeries({ color: '#a78bfa', lineWidth: 1.5, lineStyle: 2, title: 'Roll10 WR%', priceScaleId: 'left', visible: false });

  if (typeof ResizeObserver !== 'undefined') {
    ['equity-chart', 'dd-chart', 'learning-chart'].forEach(id => {
      const el = document.getElementById(id);
      new ResizeObserver(() => {
        const chart = id === 'equity-chart' ? eqChart : id === 'dd-chart' ? ddChart : lcChart;
        if (el.clientWidth > 0 && el.clientHeight > 0) {
          chart.applyOptions({ width: el.clientWidth, height: el.clientHeight });
        }
      }).observe(el);
    });
  }
} else {
  ['equity-chart', 'dd-chart', 'learning-chart'].forEach(id => {
    document.getElementById(id).textContent = 'Charts unavailable; data tables remain active.';
  });
}

let latestState = null;
let cachedTrades = [];
let cachedPositions = [];
let cachedUniverse = [];
let cachedSignals = [];
let universeFilter = 'ALL';
let isBusy = false;
let loadInFlight = false;
let scanInProgress = false;
let currentInspector = null;
let wsConn = null;
let wsConnected = false;

const escapeHtml = value => String(value ?? '').replace(/[&<>"']/g, ch =>
  ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch])
);

function fmtUsd(value, signed = false, decimals = 2) {
  const n = Number(value || 0);
  const abs = Math.abs(n).toFixed(decimals);
  if (n < 0) return `-$${abs}`;
  return `${signed && n > 0 ? '+' : ''}$${abs}`;
}

function fmtSigned(value, suffix = '', decimals = 2) {
  const n = Number(value || 0);
  const abs = Math.abs(n).toFixed(decimals);
  return `${n < 0 ? '-' : n > 0 ? '+' : ''}${abs}${suffix}`;
}

function showAlert(message) {
  const el = document.getElementById('ui-alert');
  el.textContent = message;
  el.classList.add('visible');
}

function clearAlert() {
  const el = document.getElementById('ui-alert');
  el.textContent = '';
  el.classList.remove('visible');
}

function formatAge(seconds) {
  if (seconds === null || !Number.isFinite(Number(seconds))) return 'unavailable';
  return `${Math.max(0, Math.round(Number(seconds)))}s ago`;
}

// Section nav spy
const sectionLinks = [...document.querySelectorAll('.section-nav a')];
sectionLinks.forEach(link => link.addEventListener('click', () => {
  sectionLinks.forEach(item => item.classList.toggle('active', item === link));
}));
if (typeof IntersectionObserver !== 'undefined') {
  const sectionObserver = new IntersectionObserver(entries => {
    const visible = entries.filter(e => e.isIntersecting).sort((a, b) => b.intersectionRatio - a.intersectionRatio)[0];
    if (!visible) return;
    const activeLink = sectionLinks.find(link => link.getAttribute('href') === `#${visible.target.id}`);
    if (activeLink) sectionLinks.forEach(link => link.classList.toggle('active', link === activeLink));
  }, { rootMargin: '-110px 0px -65% 0px', threshold: [0, 0.25, 0.5] });
  ['overview', 'positions', 'performance', 'signals', 'history', 'analytics', 'markets', 'strategies']
    .forEach(id => { const el = document.getElementById(id); if (el) sectionObserver.observe(el); });
}

// Controls
async function toggleBot(pause) {
  if (isBusy) return;
  isBusy = true;
  document.getElementById('btn-pause').disabled = true;
  document.getElementById('btn-resume').disabled = true;
  try {
    const res = await fetch('/api/control/' + (pause ? 'pause' : 'resume'), { method: 'POST' });
    if (!res.ok) throw new Error(`Control request failed (${res.status})`);
    clearAlert();
    await load();
  } catch (error) {
    showAlert(`Could not ${pause ? 'pause' : 'resume'} the bot: ${error.message}`);
  } finally {
    isBusy = false;
    document.getElementById('btn-pause').disabled = false;
    document.getElementById('btn-resume').disabled = false;
  }
}

async function triggerScan() {
  if (scanInProgress) return;
  scanInProgress = true;
  const button = document.getElementById('btn-scan');
  button.disabled = true;
  button.textContent = 'Scanning…';
  try {
    const res = await fetch('/api/control/scan-now', { method: 'POST' });
    if (!res.ok) throw new Error(`Scan request failed (${res.status})`);
    clearAlert();
    await load();
  } catch (error) {
    showAlert(`Manual scan failed: ${error.message}`);
  } finally {
    scanInProgress = false;
    button.disabled = false;
    button.innerHTML = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8"/><path d="M21 3v5h-5"/></svg><span>Scan</span>';
  }
}

async function closePositionManual(positionId) {
  if (!confirm('Close this paper position at current mark price?')) return;
  try {
    const res = await fetch(`/api/positions/${encodeURIComponent(positionId)}/close`, { method: 'POST' });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail || `Close failed (${res.status})`);
    }
    closeDrawer();
    await load();
  } catch (error) {
    showAlert(`Could not close position: ${error.message}`);
  }
}

function setLearningMode(mode, btn) {
  document.querySelectorAll('#lc-tabs .chip-tab').forEach(b => b.classList.toggle('active', b === btn));
  if (!chartsAvailable || !latestState) return;
  rollRSeries.applyOptions({ visible: mode === 'expectancy' });
  rollWrSeries.applyOptions({ visible: mode === 'winrate' });
}

function setUniverseCategory(cat, btn) {
  universeFilter = cat;
  document.querySelectorAll('#mkt-tabs .chip-tab').forEach(b => b.classList.toggle('active', b === btn));
  renderUniverse();
}

function renderUniverse() {
  const q = (document.getElementById('mkt-search')?.value || '').trim().toUpperCase();
  const rows = cachedUniverse.filter(u => {
    if (universeFilter !== 'ALL' && u.category !== universeFilter) return false;
    if (q && !u.symbol.toUpperCase().includes(q)) return false;
    return true;
  });
  const countEl = document.getElementById('mkt-count');
  if (countEl) countEl.textContent = `${rows.length} / ${cachedUniverse.length}`;

  document.getElementById('universe-pills').innerHTML = rows.length ? rows.map(u => {
    const chg = u.change_24h_pct !== null ? fmtSigned(u.change_24h_pct, '%', 2) : '—';
    const chgCls = (u.change_24h_pct || 0) >= 0 ? 'pos' : 'neg';
    const px = u.mark_price !== null ? fmtUsd(u.mark_price, false, u.mark_price < 10 ? 4 : 2) : '—';
    const safeCategory = ['GOLD', 'SILVER', 'TOP20_CRYPTO'].includes(u.category) ? u.category : 'TOP20_CRYPTO';
    const catBadge = safeCategory === 'GOLD'
      ? '<span class="badge badge-gold">GOLD</span>'
      : safeCategory === 'SILVER'
        ? '<span class="badge badge-silver">SILVER</span>'
        : '';
    return `<div class="asset-pill ${safeCategory}" onclick="openSymbolInspector('${escapeHtml(u.symbol)}')">
      <span class="sym"><span>${escapeHtml(u.symbol)}</span>${catBadge}</span>
      <span class="px-info"><span>${px}</span><span class="${chgCls}">${chg}</span></span>
    </div>`;
  }).join('') : '<div class="muted">No matching markets</div>';
}

function renderTrades() {
  const fs = document.getElementById('flt-strat').value;
  const fsym = document.getElementById('flt-sym').value;
  const fsh = document.getElementById('flt-shadow').value;
  const fq = (document.getElementById('flt-search')?.value || '').trim().toUpperCase();

  const rows = cachedTrades.filter(t => {
    if (fsh === 'REAL' && t.is_shadow) return false;
    if (fs !== 'ALL' && t.strategy !== fs) return false;
    if (fsym !== 'ALL' && t.symbol !== fsym) return false;
    if (fq) {
      const hay = `${t.symbol} ${t.strategy} ${t.entry_rationale || ''} ${t.exit_reason_label || ''}`.toUpperCase();
      if (!hay.includes(fq)) return false;
    }
    return true;
  });

  const tbl = document.getElementById('trades-tbl');
  tbl.innerHTML = `<tr>
    <th>Closed (IST)</th><th>Contract</th><th>Strategy · Regime</th><th class="num">Entry → Exit</th>
    <th class="num">Net PnL · R</th><th class="num">MFE / MAE</th><th class="num">Fees</th>
    <th>Exit</th><th>Entry Reason</th>
  </tr>` + (rows.length ? rows.map(t => {
    const dt = fmtIstDateTime(t.closed_ts);
    const shBadge = t.is_shadow ? ' <span class="badge badge-shadow">SHD</span>' : '';
    const sideBadge = t.side === 'long' ? '<span class="badge badge-long">LONG</span>' : '<span class="badge badge-short">SHORT</span>';
    const pnlCls = Number(t.net_pnl_usd) >= 0 ? 'pos' : 'neg';
    const rCls = Number(t.r_multiple) >= 0 ? 'pos' : 'neg';
    const entryReason = escapeHtml(t.entry_rationale || '—');
    const exitRaw = String(t.exit_reason || '—').replace(/_/g, ' ');
    const exitFull = escapeHtml(t.exit_reason_label || exitRaw);
    const pats = (t.candle_patterns || []).filter(p => p !== 'NO_PATTERN');
    const patHint = pats.length ? ` · ${escapeHtml(pats[0])}` : '';
    const rawIdx = cachedTrades.indexOf(t);
    return `<tr class="clickable" onclick="openTradeInspector(${rawIdx})">
      <td class="mono muted nowrap">${dt}</td>
      <td class="nowrap"><strong>${escapeHtml(t.symbol)}</strong> ${sideBadge}${shBadge}<span class="cell-sub mono">${escapeHtml(t.leverage)}x · ${escapeHtml(t.timeframe)}</span></td>
      <td class="nowrap">${escapeHtml(t.strategy)}<span class="cell-sub">${escapeHtml(t.regime)}${patHint}</span></td>
      <td class="num mono nowrap">${escapeHtml(t.entry_price)} → ${escapeHtml(t.exit_price)}</td>
      <td class="num mono nowrap"><strong class="${pnlCls}">${fmtUsd(t.net_pnl_usd, true)}</strong><span class="cell-sub ${rCls}">${fmtSigned(t.r_multiple, 'R', 2)}</span></td>
      <td class="num mono nowrap">${Number(t.mfe_r).toFixed(2)}R / ${Number(t.mae_r).toFixed(2)}R</td>
      <td class="num mono nowrap">${fmtUsd(Number(t.fees_usd) + Number(t.funding_usd))}</td>
      <td class="nowrap" title="${exitFull}">${escapeHtml(exitRaw)}</td>
      <td class="reason-cell muted" title="${entryReason}">${entryReason}</td>
    </tr>`;
  }).join('') : '<tr><td colspan="9" class="muted">No closed trades matching current filters.</td></tr>');
}

// Inspector Drawer
function ensureDrawerChart() {
  if (!chartsAvailable) return;
  const wrap = document.getElementById('drawer-chart');
  if (!drawerChart) {
    drawerChart = LightweightCharts.createChart(wrap, {
      ...chartOpts,
      width: wrap.clientWidth || 620,
      height: wrap.clientHeight || 295,
    });
    drawerCandleSeries = drawerChart.addCandlestickSeries({
      upColor: '#10b981',
      downColor: '#ef4444',
      borderVisible: false,
      wickUpColor: '#10b981',
      wickDownColor: '#ef4444',
    });
    new ResizeObserver(() => {
      if (drawerChart && wrap.clientWidth > 0) {
        drawerChart.applyOptions({ width: wrap.clientWidth, height: wrap.clientHeight || 295 });
      }
    }).observe(wrap);
  }
}

async function loadDrawerCandles(symbol, timeframe) {
  if (!chartsAvailable) return;
  ensureDrawerChart();
  document.getElementById('drawer-tf-label').textContent = `${symbol} · ${timeframe}`;
  document.querySelectorAll('#drawer-tfs .chip-tab').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.tf === timeframe);
  });

  drawerPriceLines.forEach(pl => { try { drawerCandleSeries.removePriceLine(pl); } catch {} });
  drawerPriceLines = [];
  drawerCandleSeries.setMarkers([]);

  try {
    const res = await fetch(`/api/candles/${encodeURIComponent(symbol)}?timeframe=${encodeURIComponent(timeframe)}&bars=120`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    const bars = (data.candles || []).map(c => ({
      time: Math.floor(c.ts), open: c.open, high: c.high, low: c.low, close: c.close,
    }));
    drawerCandleSeries.setData(bars);

    if (currentInspector && currentInspector.levels) {
      const lv = currentInspector.levels;
      if (lv.entry) drawerPriceLines.push(drawerCandleSeries.createPriceLine({ price: lv.entry, color: '#3b82f6', lineWidth: 1, lineStyle: 2, title: 'Entry' }));
      if (lv.sl) drawerPriceLines.push(drawerCandleSeries.createPriceLine({ price: lv.sl, color: '#ef4444', lineWidth: 1, lineStyle: 2, title: 'SL' }));
      if (lv.tp1) drawerPriceLines.push(drawerCandleSeries.createPriceLine({ price: lv.tp1, color: '#10b981', lineWidth: 1, lineStyle: 2, title: 'TP1' }));
      if (lv.tp2 && lv.tp2 !== lv.tp1) drawerPriceLines.push(drawerCandleSeries.createPriceLine({ price: lv.tp2, color: '#34d399', lineWidth: 1, lineStyle: 0, title: 'TP2' }));
    }
    drawerChart.timeScale().fitContent();
  } catch (err) {
    document.getElementById('drawer-tf-label').textContent = `${symbol} · chart unavailable (${err.message})`;
  }
}

function openDrawerShell(title, subtitle, bodyHtml, symbol, timeframe, levels) {
  currentInspector = { symbol, timeframe, levels };
  document.getElementById('drawer-title').textContent = title;
  document.getElementById('drawer-sub').textContent = subtitle;
  document.getElementById('drawer-meta').innerHTML = bodyHtml;
  document.getElementById('drawer-backdrop').classList.add('open');
  loadDrawerCandles(symbol, timeframe || '15m');
}

function closeDrawer() {
  document.getElementById('drawer-backdrop').classList.remove('open');
  currentInspector = null;
}

function switchDrawerTimeframe(tf) {
  if (!currentInspector) return;
  currentInspector.timeframe = tf;
  loadDrawerCandles(currentInspector.symbol, tf);
}

function openPositionInspector(idx) {
  const p = cachedPositions[idx];
  if (!p) return;
  const indBadges = Object.entries(p.indicators_summary || {})
    .map(([k, v]) => `<span class="sym-tf-chip">${escapeHtml(k)}: ${escapeHtml(v)}</span>`).join(' ') || '<span class="muted">None</span>';
  const closeBtn = latestState?.mode === 'paper'
    ? `<button class="btn btn-danger btn-sm" onclick="closePositionManual('${escapeHtml(p.position_id)}')">Close Position</button>`
    : '';
  const html = `
    <div class="meta-grid">
      <div class="meta-box"><div class="k">Side / Lev</div><div class="v">${escapeHtml(p.side.toUpperCase())} · ${p.leverage}x</div></div>
      <div class="meta-box"><div class="k">uPnL / R</div><div class="v ${p.unrealized_pnl_usd >= 0 ? 'pos' : 'neg'}">${fmtUsd(p.unrealized_pnl_usd, true)} (${fmtSigned(p.current_r, 'R', 2)})</div></div>
      <div class="meta-box"><div class="k">Entry → Mark</div><div class="v">${p.entry_price} → ${p.mark_price}</div></div>
      <div class="meta-box"><div class="k">Margin / Liq</div><div class="v">${fmtUsd(p.margin_used_usd)} · ${p.liquidation_price}</div></div>
    </div>
    <div class="panel panel-tight">
      <div class="drawer-head-row"><div class="panel-title">Entry Rationale & Indicators</div>${closeBtn}</div>
      <p style="margin-bottom:10px">${escapeHtml(p.entry_rationale || p.rationale || 'No rationale recorded')}</p>
      <div class="strategy-sym-overrides">${indBadges}</div>
    </div>
  `;
  openDrawerShell(`${p.symbol} · Open Position`, `${p.strategy} (${p.timeframe}) · ${p.regime}`, html, p.symbol, p.timeframe, {
    entry: p.entry_price, sl: p.stop_loss, tp1: p.take_profit_1, tp2: p.take_profit_2,
  });
}

function openTradeInspector(idx) {
  const t = cachedTrades[idx];
  if (!t) return;
  let inds = {};
  try { inds = JSON.parse(t.indicators_json || '{}'); } catch {}
  const indBadges = Object.entries(inds)
    .map(([k, v]) => `<span class="sym-tf-chip">${escapeHtml(k)}: ${escapeHtml(v)}</span>`).join(' ') || '<span class="muted">None</span>';
  const html = `
    <div class="meta-grid">
      <div class="meta-box"><div class="k">Net PnL / R</div><div class="v ${t.net_pnl_usd >= 0 ? 'pos' : 'neg'}">${fmtUsd(t.net_pnl_usd, true)} (${fmtSigned(t.r_multiple, 'R', 2)})</div></div>
      <div class="meta-box"><div class="k">MFE / MAE</div><div class="v">${Number(t.mfe_r).toFixed(2)}R / ${Number(t.mae_r).toFixed(2)}R</div></div>
      <div class="meta-box"><div class="k">Entry → Exit</div><div class="v">${t.entry_price} → ${t.exit_price}</div></div>
      <div class="meta-box"><div class="k">Fees + Funding</div><div class="v">${fmtUsd(Number(t.fees_usd) + Number(t.funding_usd))}</div></div>
    </div>
    <div class="panel panel-tight">
      <div class="drawer-head-row"><div class="panel-title">Execution Breakdown</div></div>
      <p style="margin-bottom:6px"><strong>Entry:</strong> ${escapeHtml(t.entry_rationale || '—')}</p>
      <p style="margin-bottom:10px"><strong>Exit:</strong> ${escapeHtml(t.exit_reason_label || t.exit_reason)}</p>
      <div class="strategy-sym-overrides">${indBadges}</div>
    </div>
  `;
  openDrawerShell(`${t.symbol} · Closed Trade`, `${t.strategy} (${t.timeframe}) · ${t.regime} · ${t.session}`, html, t.symbol, t.timeframe, {
    entry: t.entry_price, sl: t.initial_stop_loss, tp1: t.take_profit_1, tp2: t.take_profit_2,
  });
}

function openSymbolInspector(symbol) {
  const tick = cachedUniverse.find(u => u.symbol === symbol);
  const html = `
    <div class="meta-grid">
      <div class="meta-box"><div class="k">Mark Price</div><div class="v">${tick?.mark_price != null ? fmtUsd(tick.mark_price, false, tick.mark_price < 10 ? 4 : 2) : '—'}</div></div>
      <div class="meta-box"><div class="k">24h Change</div><div class="v ${(tick?.change_24h_pct || 0) >= 0 ? 'pos' : 'neg'}">${tick?.change_24h_pct != null ? fmtSigned(tick.change_24h_pct, '%', 2) : '—'}</div></div>
      <div class="meta-box"><div class="k">24h Turnover</div><div class="v">${tick?.turnover_usd ? '$' + Number(tick.turnover_usd).toLocaleString() : '—'}</div></div>
      <div class="meta-box"><div class="k">8h Funding</div><div class="v">${tick?.funding_rate_pct != null ? fmtSigned(tick.funding_rate_pct, '%', 4) : '—'}</div></div>
    </div>
  `;
  openDrawerShell(`${symbol} · Perpetual Chart`, `${tick?.category || 'PERPETUAL'} · Delta India`, html, symbol, '15m', null);
}

// Command Palette
function openCmdPalette() {
  document.getElementById('cmd-backdrop').classList.add('open');
  const inp = document.getElementById('cmd-input');
  inp.value = '';
  renderCmdItems('');
  setTimeout(() => inp.focus(), 20);
}
function closeCmdPalette() { document.getElementById('cmd-backdrop').classList.remove('open'); }
function renderCmdItems(q) {
  const query = q.trim().toUpperCase();
  const sections = [
    { label: 'Overview KPIs', hint: 'Section', fn: () => location.hash = '#overview' },
    { label: 'Open Positions & Risk', hint: 'Section', fn: () => location.hash = '#positions' },
    { label: 'Performance & Learning Curve', hint: 'Section', fn: () => location.hash = '#performance' },
    { label: 'Signals & Adaptive Insights', hint: 'Section', fn: () => location.hash = '#signals' },
    { label: 'Trade History', hint: 'Section', fn: () => location.hash = '#history' },
    { label: 'Analytics Matrix', hint: 'Section', fn: () => location.hash = '#analytics' },
    { label: 'Allowed Universe', hint: 'Section', fn: () => location.hash = '#markets' },
    { label: 'Strategy Status', hint: 'Section', fn: () => location.hash = '#strategies' },
  ];
  const markets = cachedUniverse.map(u => ({
    label: `Inspect ${u.symbol} Chart`,
    hint: u.mark_price ? fmtUsd(u.mark_price, false, u.mark_price < 10 ? 4 : 2) : u.category,
    fn: () => openSymbolInspector(u.symbol),
  }));
  const items = [...sections, ...markets].filter(i => !query || i.label.toUpperCase().includes(query)).slice(0, 12);
  window._cmdFns = items.map(i => i.fn);
  document.getElementById('cmd-list').innerHTML = items.map((it, idx) =>
    `<div class="cmd-item" onclick="window._cmdFns[${idx}](); closeCmdPalette();">
      <span>${escapeHtml(it.label)}</span><span class="muted mono">${escapeHtml(it.hint)}</span>
    </div>`
  ).join('');
}
document.addEventListener('keydown', e => {
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
    e.preventDefault();
    openCmdPalette();
  } else if (e.key === 'Escape') {
    closeCmdPalette();
    closeDrawer();
  }
});

// Render State
function applyState(d) {
  latestState = d;
  clearAlert();

  const modePill = document.getElementById('mode-pill');
  modePill.textContent = d.mode.toUpperCase();
  modePill.className = 'pill ' + (window.__deltaModeClass ? window.__deltaModeClass(d) : 'paper');

  const statusPill = document.getElementById('status-pill');
  statusPill.innerHTML = d.paused ? 'PAUSED' : '<span class="dot"></span> RUNNING';
  statusPill.className = 'pill ' + (d.paused ? 'paused' : 'running');
  document.getElementById('btn-pause').classList.toggle('btn-hidden', Boolean(d.paused));
  document.getElementById('btn-resume').classList.toggle('btn-hidden', !Boolean(d.paused));

  const scanAge = d.last_scan_ts ? (d.server_ts - d.last_scan_ts) : null;
  document.getElementById('scan-time').textContent = d.last_scan_ts
    ? `Scan ${formatAge(scanAge)}`
    : 'Awaiting scan';

  const feed = d.market_data || {};
  const feedStatus = document.getElementById('feed-status');
  const feedFresh = feed.status === 'fresh';
  feedStatus.className = 'feed-status ' + (feedFresh ? '' : feed.ticker_count ? 'stale' : 'unavailable');
  feedStatus.textContent = feedFresh
    ? `Market feed: ${formatAge(feed.age_seconds)} · ${feed.ticker_count} sym`
    : `Market feed: ${feed.ticker_count ? 'stale' : 'unavailable'}`;

  const s = d.summary;
  const pnlCls = s.net_pnl_usd >= 0 ? 'pos' : 'neg';
  const ddCls = s.current_dd_pct > 8 ? 'neg' : s.current_dd_pct > 4 ? 'warn' : 'pos';
  document.getElementById('hero-equity').textContent = fmtUsd(s.equity_usd);
  const heroPnl = `${fmtUsd(s.net_pnl_usd, true)} (${fmtSigned(s.roi_pct, '%', 2)})`;
  const eqSubEl = document.getElementById('hero-equity-sub');
  eqSubEl.textContent = heroPnl;
  eqSubEl.className = `mono ${pnlCls}`;

  // 6-card balanced KPI grid
  const kpis = [
    { label: 'Account Equity', val: fmtUsd(s.equity_usd), sub: `Wallet ${fmtUsd(s.wallet_balance_usd)} · Init ${fmtUsd(s.initial_capital_usd, false, 0)}` },
    { label: 'Net PnL / ROI', val: `<span class="${pnlCls}">${fmtUsd(s.net_pnl_usd, true)}</span>`, sub: `ROI ${fmtSigned(s.roi_pct, '%', 2)} · Lev ${d.leverage_bounds[0]}–${d.leverage_bounds[1]}x` },
    { label: 'Open uPnL', val: `<span class="${s.unrealized_pnl_usd >= 0 ? 'pos' : 'neg'}">${fmtUsd(s.unrealized_pnl_usd, true)}</span>`, sub: `${s.open_positions} open position${s.open_positions === 1 ? '' : 's'}` },
    { label: 'Drawdown (Cur/Max)', val: `<span class="${ddCls}">${Number(s.current_dd_pct).toFixed(2)}% / ${Number(s.max_dd_pct).toFixed(2)}%</span>`, sub: `Daily ${Number(s.daily_dd_pct).toFixed(2)}% · Halt ${s.hard_dd_limit_pct}%` },
    { label: 'Win Rate / PF', val: `${Number(s.win_rate_pct).toFixed(1)}%`, sub: `${s.total_trades} trades · PF ${Number(s.profit_factor).toFixed(2)}` },
    { label: 'Margin Used / Free', val: `${fmtUsd(s.used_margin_usd, false, 0)} / ${fmtUsd(s.free_margin_usd, false, 0)}`, sub: `Total fees ${fmtUsd(s.total_fees_usd)}` },
  ];
  document.getElementById('kpi-strip').innerHTML = kpis.map(k =>
    `<div class="kpi"><div class="kpi-label">${k.label}</div><div class="kpi-val">${k.val}</div><div class="kpi-sub">${k.sub}</div></div>`
  ).join('');

  if (chartsAvailable && d.equity_curve && d.equity_curve.length) {
    eqSeries.setData(d.equity_curve.map(pt => ({ time: pt.ts, value: pt.equity_usd })));
    ddSeries.setData(d.equity_curve.map(pt => ({ time: pt.ts, value: -Math.abs(pt.drawdown_pct) })));
    document.getElementById('eq-sub').textContent = `Peak ${fmtUsd(s.peak_equity_usd)}`;
    document.getElementById('dd-sub').textContent = `Max ${Number(s.max_dd_pct).toFixed(2)}% · Halt ${s.hard_dd_limit_pct}%`;
  }

  const lc = d.learning_curve || [];
  if (chartsAvailable && lc.length) {
    cumRSeries.setData(lc.map(pt => ({ time: pt.ts, value: pt.cum_r })));
    rollRSeries.setData(lc.map(pt => ({ time: pt.ts, value: pt.rolling_avg_r })));
    rollWrSeries.setData(lc.map(pt => ({ time: pt.ts, value: pt.rolling_win_rate_pct })));
    const last = lc[lc.length - 1];
    document.getElementById('lc-sub').textContent = `Cum ${fmtSigned(last.cum_r, 'R', 2)} · Roll10 WR ${last.rolling_win_rate_pct}%`;
  } else {
    document.getElementById('lc-sub').textContent = 'Awaiting first closed trade';
  }

  cachedSignals = d.recent_signals || [];
  document.getElementById('sig-count').textContent = `${cachedSignals.length} signals`;
  document.getElementById('signal-feed').innerHTML =
    '<tr><th>Time (IST)</th><th>Contract</th><th>Strategy</th><th class="num">Score</th><th>Decision</th><th>Rationale</th></tr>' +
    (cachedSignals.length ? cachedSignals.map(sig => {
      const dt = fmtIstTime(sig.ts);
      const side = (sig.side || '').toLowerCase();
      const sideBadge = side === 'long' ? '<span class="badge badge-long">LONG</span>' : '<span class="badge badge-short">SHORT</span>';
      const reason = escapeHtml(sig.rationale || sig.entry_reason || '—');
      return `<tr class="clickable" onclick="openSymbolInspector('${escapeHtml(sig.symbol)}')">
        <td class="mono muted nowrap">${dt}</td>
        <td class="nowrap"><strong>${escapeHtml(sig.symbol)}</strong> ${sideBadge}</td>
        <td class="nowrap">${escapeHtml(sig.strategy || '—')} <span class="muted">${escapeHtml(sig.timeframe || '')}</span></td>
        <td class="num"><span class="signal-score">${(sig.effective_score || sig.raw_score || 0).toFixed(0)}</span></td>
        <td class="nowrap"><strong>${escapeHtml(sig.status || 'UNKNOWN')}</strong>${sig.reason ? `<span class="cell-sub">${escapeHtml(sig.reason)}</span>` : ''}</td>
        <td class="reason-cell muted" title="${reason}">${reason}</td>
      </tr>`;
    }).join('') : '<tr><td colspan="6" class="muted">No signals yet — scanner populates on next cycle.</td></tr>');

  const ls = d.learnings_summary || {};
  document.getElementById('learnings-feed').innerHTML =
    (ls.insights || []).map(i =>
      `<div class="insight ${escapeHtml(i.category)}"><div class="insight-cat">${escapeHtml(i.category)}</div><div>${escapeHtml(i.message)}</div></div>`
    ).join('') || '<div class="muted">No adaptive insights yet.</div>';

  const ra = d.rejection_analytics || {};
  const rejSumEl = document.getElementById('rej-summary');
  if (rejSumEl) {
    rejSumEl.textContent = `${ra.total_tracked || 0} tracked · WR ${Number(ra.win_rate_pct || 0).toFixed(1)}% · ${fmtSigned(ra.net_r || 0, 'R', 2)}`;
  }
  const rejTblEl = document.getElementById('rej-tbl');
  if (rejTblEl) {
    const rRows = ra.by_reason || [];
    rejTblEl.innerHTML =
      '<tr><th>Rejection Reason</th><th class="num">Count</th><th class="num">WR %</th><th class="num">Net R</th><th>Verdict</th></tr>' +
      (rRows.length ? rRows.map(r => {
        const vBadge = r.verdict === 'MISSED_ALPHA'
          ? '<span class="badge badge-long">MISSED ALPHA</span>'
          : '<span class="badge badge-short">SAVED LOSS</span>';
        return `<tr>
          <td>${escapeHtml(r.reason)}</td>
          <td class="num mono">${r.count}</td>
          <td class="num mono">${Number(r.win_rate_pct).toFixed(1)}%</td>
          <td class="num mono ${r.net_r >= 0 ? 'pos' : 'neg'}">${fmtSigned(r.net_r, 'R', 2)}</td>
          <td>${vBadge}</td>
        </tr>`;
      }).join('') : '<tr><td colspan="5" class="muted">No closed counterfactual rejections yet.</td></tr>');
  }

  const renderBreakdown = (rows, emptyMsg) => rows.length ? rows.map(p =>
    `<tr><td>${escapeHtml(p.name)}</td><td class="num mono">${p.trades}</td><td class="num mono">${Number(p.win_rate_pct).toFixed(1)}%</td>
     <td class="num mono ${p.avg_r >= 0 ? 'pos' : 'neg'}">${fmtSigned(p.avg_r, 'R', 2)}</td>
     <td class="num mono ${p.net_pnl_usd >= 0 ? 'pos' : 'neg'}">${fmtUsd(p.net_pnl_usd, true)}</td></tr>`
  ).join('') : `<tr><td colspan="5" class="muted">${emptyMsg}</td></tr>`;

  document.getElementById('pattern-tbl').innerHTML =
    '<tr><th>Pattern</th><th class="num">Trades</th><th class="num">WR %</th><th class="num">Avg R</th><th class="num">Net PnL</th></tr>' +
    renderBreakdown(ls.by_pattern || [], 'No closed trades yet.');
  document.getElementById('session-tbl').innerHTML =
    '<tr><th>Session</th><th class="num">Trades</th><th class="num">WR %</th><th class="num">Avg R</th><th class="num">Net PnL</th></tr>' +
    renderBreakdown(ls.by_session || [], 'No closed trades yet.');

  document.getElementById('learn-tbl').innerHTML =
    '<tr><th>Bucket</th><th class="num">Trades</th><th class="num">WR</th><th class="num">Exp R</th><th class="num">MFE / MAE</th><th>Multiplier</th><th>Status</th></tr>' +
    ((d.learning_buckets || []).map(b => {
      const wr = b.total_trades ? ((b.wins / b.total_trades) * 100).toFixed(0) + '%' : '0%';
      const mult = Number(b.learned_multiplier);
      const pct = Math.max(5, Math.min(100, ((mult - 0.55) / (1.40 - 0.55)) * 100));
      const mCls = mult >= 1.0 ? 'pos' : 'neg';
      const shProg = b.throttled ? ` (${b.shadow_trades_since_throttle}/4)` : '';
      return `<tr>
        <td class="mono">${escapeHtml(b.bucket_key)}</td><td class="num mono">${b.total_trades}</td><td class="num mono">${wr}</td>
        <td class="num mono ${b.decayed_expectancy_r >= 0 ? 'pos' : 'neg'}">${fmtSigned(b.decayed_expectancy_r, 'R', 2)}</td>
        <td class="num mono">${Number(b.avg_mfe_r).toFixed(2)} / ${Number(b.avg_mae_r).toFixed(2)}</td>
        <td><div class="meter-wrap"><div class="meter-bar"><div class="meter-fill ${mCls}" style="width:${pct.toFixed(0)}%"></div></div><span class="mono">${mult.toFixed(2)}x</span></div></td>
        <td>${b.throttled ? `<span class="neg">SHADOW${shProg}</span>` : '<span class="pos">ACTIVE</span>'}</td>
      </tr>`;
    }).join('') || '<tr><td colspan="7" class="muted">Populates after trades close.</td></tr>');

  cachedPositions = d.open_positions || [];
  const totalOpenPnl = cachedPositions.reduce((total, p) => total + Number(p.unrealized_pnl_usd || 0), 0);
  document.getElementById('position-summary').textContent =
    `${cachedPositions.length} open · uPnL ${fmtUsd(totalOpenPnl, true)}`;
  document.getElementById('open-pos').innerHTML =
    '<tr><th>Symbol</th><th>Strategy · TF</th><th>Side</th><th class="num">Qty</th><th class="num">Lev</th><th class="num">Entry → Mark</th><th class="num">uPnL · R</th><th class="num">SL</th><th class="num">TP1 / TP2</th><th class="num">Liq. Buffer</th><th class="num">Held</th></tr>' +
    (cachedPositions.length ? cachedPositions.map((p, idx) => {
      const sideBadge = p.side === 'long' ? '<span class="badge badge-long">LONG</span>' : '<span class="badge badge-short">SHORT</span>';
      const pnlClass = Number(p.unrealized_pnl_usd) >= 0 ? 'pos' : 'neg';
      const liqBuffer = p.liquidation_distance_pct === null
        ? '—'
        : `${Number(p.liquidation_distance_pct).toFixed(2)}% <span class="muted">(${escapeHtml(p.liquidation_price)})</span>`;
      return `<tr class="position-live clickable" onclick="openPositionInspector(${idx})">
        <td class="nowrap"><strong>${escapeHtml(p.symbol)}</strong></td>
        <td class="nowrap">${escapeHtml(p.strategy)} <span class="muted">${escapeHtml(p.timeframe)}</span></td>
        <td>${sideBadge}</td>
        <td class="num mono">${escapeHtml(p.contracts)}</td><td class="num mono">${escapeHtml(p.leverage)}x</td>
        <td class="num mono nowrap">${escapeHtml(p.entry_price)} → ${escapeHtml(p.mark_price)}</td>
        <td class="num mono ${pnlClass}"><strong>${fmtUsd(p.unrealized_pnl_usd, true)}</strong> <span class="muted">${fmtSigned(p.current_r, 'R', 2)}</span></td>
        <td class="num mono neg">${escapeHtml(p.stop_loss)}</td>
        <td class="num mono nowrap">${escapeHtml(p.take_profit_1)} / ${escapeHtml(p.take_profit_2)}</td>
        <td class="num mono nowrap">${liqBuffer}</td>
        <td class="num mono nowrap">${escapeHtml(p.held_hours)}h${p.partial_tp_taken ? ' · TP1' : ''}${p.trailing_active ? ' · Trail' : ''}</td>
      </tr>`;
    }).join('') : '<tr><td colspan="11" class="muted">No open positions.</td></tr>');

  cachedTrades = d.recent_trades || [];
  const strats = [...new Set(cachedTrades.map(t => t.strategy))];
  const syms = [...new Set(cachedTrades.map(t => t.symbol))];
  const selS = document.getElementById('flt-strat');
  const prevS = selS.value;
  selS.innerHTML = '<option value="ALL">All Strategies</option>' + strats.map(x => `<option value="${escapeHtml(x)}">${escapeHtml(x)}</option>`).join('');
  if (strats.includes(prevS)) selS.value = prevS;
  const selSym = document.getElementById('flt-sym');
  const prevSym = selSym.value;
  selSym.innerHTML = '<option value="ALL">All Symbols</option>' + syms.map(x => `<option value="${escapeHtml(x)}">${escapeHtml(x)}</option>`).join('');
  if (syms.includes(prevSym)) selSym.value = prevSym;
  renderTrades();

  cachedUniverse = d.allowed_universe || [];
  renderUniverse();

  const strategies = d.strategies || [];
  const activeStrategies = strategies.filter(st => st.active).length;
  document.getElementById('strategy-summary').textContent = `${activeStrategies} active · ${strategies.length - activeStrategies} disabled`;
  document.getElementById('strategy-grid').innerHTML = strategies.length
    ? strategies.map(strategy => {
      const active = Boolean(strategy.active);
      const status = escapeHtml(strategy.status || (active ? 'ACTIVE' : 'DISABLED'));
      const frames = (strategy.timeframes || []).map(escapeHtml).join(' · ') || 'None';
      const overrides = strategy.symbol_timeframes || {};
      const overrideChips = Object.entries(overrides).map(([sym, tfs]) =>
        `<span class="sym-tf-chip">${escapeHtml(sym)}: ${(tfs || []).map(escapeHtml).join('/')}</span>`
      ).join('');
      const overrideHtml = overrideChips
        ? `<div class="strategy-sym-overrides">${overrideChips}</div>`
        : `<div class="strategy-timeframes muted">Default routing across allowed universe</div>`;
      return `<article class="strategy-card ${active ? 'active' : 'inactive'}">
        <div class="strategy-card-top">
          <span class="strategy-name">${escapeHtml(strategy.label || strategy.name)}</span>
          <span class="strategy-status ${active ? 'active' : 'inactive'}">${status}</span>
        </div>
        <div class="strategy-timeframes">Timeframes: <span class="mono">${frames}</span></div>
        ${overrideHtml}
      </article>`;
    }).join('')
    : '<div class="muted">No strategies configured.</div>';
}

async function load() {
  if (loadInFlight) return;
  loadInFlight = true;
  try {
    const res = await fetch('/api/state', { cache: 'no-store' });
    if (!res.ok) throw new Error(`Dashboard state request failed (${res.status})`);
    applyState(await res.json());
  } catch (error) {
    showAlert(`Dashboard refresh failed: ${error.message}`);
    const feedStatus = document.getElementById('feed-status');
    feedStatus.className = 'feed-status unavailable';
    feedStatus.textContent = 'Market feed: unavailable';
  } finally {
    loadInFlight = false;
  }
}

function connectStateWs() {
  const wsChip = document.getElementById('ws-chip');
  try {
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    wsConn = new WebSocket(`${proto}//${location.host}/ws/state`);
    wsConn.onopen = () => {
      wsConnected = true;
      if (wsChip) { wsChip.textContent = 'WS LIVE'; wsChip.className = 'ws-chip live'; }
    };
    wsConn.onmessage = ev => {
      try { applyState(JSON.parse(ev.data)); } catch {}
    };
    wsConn.onclose = () => {
      wsConnected = false;
      if (wsChip) { wsChip.textContent = 'POLL 10s'; wsChip.className = 'ws-chip'; }
      setTimeout(connectStateWs, 5000);
    };
    wsConn.onerror = () => { try { wsConn.close(); } catch {} };
  } catch {
    wsConnected = false;
  }
}

load();
connectStateWs();
setInterval(() => { if (!wsConnected) load(); }, 10000);
