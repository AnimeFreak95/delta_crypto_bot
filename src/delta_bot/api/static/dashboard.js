// Delta India Terminal — Client Runtime
const IST_OFFSET_SEC = 19800; // Asia/Kolkata (UTC+05:30, no DST)

function toIstDate(unixSec) {
  return new Date((Number(unixSec || 0) + IST_OFFSET_SEC) * 1000);
}

function fmtIstDateTime(unixSec) {
  if (!Number.isFinite(Number(unixSec)) || Number(unixSec) <= 0) return '—';
  const iso = toIstDate(unixSec).toISOString();
  return `${iso.slice(5, 10)} ${iso.slice(11, 16)}`;
}

function fmtIstTime(unixSec) {
  if (!Number.isFinite(Number(unixSec)) || Number(unixSec) <= 0) return '—';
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
const dashboardUtils = window.DeltaDashboardUtils || {
  numberOrDash: (value, suffix = '', decimals = 2) => {
    const n = Number(value);
    return value == null || value === '' || !Number.isFinite(n) ? '—' : `${(Object.is(Number(n.toFixed(decimals)), -0) ? 0 : n).toFixed(decimals)}${suffix}`;
  },
  tradeMetric: (value, count, suffix = '', decimals = 2) =>
    Number(count) === 0 ? '—' : dashboardUtils.numberOrDash(value, suffix, decimals),
  runButtonGuard: async (buttons, action) => action(),
};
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
let loadInFlight = false;
let currentInspector = null;
let wsConn = null;
let wsConnected = false;
let wsRetryCount = 0;
let wsLastError = null;
let wsLastCloseCode = null;
let wsLastHeartbeat = null;
let feedActivityTs = 0;
let toastTimer = null;
const connectionEvents = [];

const escapeHtml = value => String(value ?? '').replace(/[&<>"']/g, ch =>
  ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch])
);

function fmtUsd(value, signed = false, decimals = 2) {
  const n = Number(value);
  if (value == null || value === '' || !Number.isFinite(n)) return '—';
  const normalized = Object.is(Number(n.toFixed(decimals)), -0) ? 0 : n;
  const abs = Math.abs(normalized).toFixed(decimals);
  if (normalized < 0) return `-$${abs}`;
  return `${signed && normalized > 0 ? '+' : ''}$${abs}`;
}

function fmtSigned(value, suffix = '', decimals = 2) {
  const n = Number(value);
  if (value == null || value === '' || !Number.isFinite(n)) return '—';
  const normalized = Object.is(Number(n.toFixed(decimals)), -0) ? 0 : n;
  const abs = Math.abs(normalized).toFixed(decimals);
  return `${normalized < 0 ? '-' : normalized > 0 ? '+' : ''}${abs}${suffix}`;
}

function sideBadge(side) {
  const isLong = String(side || '').toLowerCase() === 'long';
  const label = isLong ? 'Long' : 'Short';
  return `<span class="badge ${isLong ? 'badge-long' : 'badge-short'}" title="${label}" aria-label="${label}">${isLong ? 'L' : 'S'}</span>`;
}

function showAlert(message) {
  const el = document.getElementById('ui-alert');
  el.textContent = message;
  el.classList.add('visible');
}

function showToast(message, kind = 'warning') {
  const el = document.getElementById('toast');
  if (!el) return;
  el.textContent = message;
  el.className = `toast-container toast visible ${kind}`;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('visible'), 4500);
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

function relativeAge(unixSec) {
  if (!Number.isFinite(Number(unixSec)) || Number(unixSec) <= 0) return '—';
  const seconds = Math.max(0, Math.floor(Date.now() / 1000 - Number(unixSec)));
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
  return `${Math.floor(seconds / 86400)}d ago`;
}

function timeTooltip(unixSec) {
  const ts = Number(unixSec);
  if (!Number.isFinite(ts) || ts <= 0) return '';
  return `UTC ${new Date(ts * 1000).toISOString()} · ${relativeAge(ts)}`;
}

function updateHistoryUrl() {
  const params = new URLSearchParams(location.search);
  const values = {
    strategy: document.getElementById('flt-strat')?.value || 'ALL',
    symbol: document.getElementById('flt-sym')?.value || 'ALL',
    shadow: document.getElementById('flt-shadow')?.value || 'REAL',
    range: document.getElementById('flt-date')?.value || 'ALL',
  };
  Object.entries(values).forEach(([key, value]) => {
    if (value === 'ALL' || (key === 'shadow' && value === 'REAL')) params.delete(key);
    else params.set(key, value);
  });
  history.replaceState(null, '', `${location.pathname}${params.size ? `?${params}` : ''}${location.hash}`);
}

function initializeUrlState() {
  const params = new URLSearchParams(location.search);
  const hash = location.hash || '#overview';
  const tab = sectionLinks.find(link => link.getAttribute('href') === hash);
  if (tab) sectionLinks.forEach(link => link.classList.toggle('active', link === tab));
  for (const [param, id] of [['strategy', 'flt-strat'], ['symbol', 'flt-sym'], ['shadow', 'flt-shadow'], ['range', 'flt-date']]) {
    const value = params.get(param);
    if (value) {
      const el = document.getElementById(id);
      if (el) el.dataset.urlValue = value;
    }
  }
}

function applyUrlFilterValues() {
  for (const id of ['flt-strat', 'flt-sym', 'flt-shadow', 'flt-date']) {
    const el = document.getElementById(id);
    if (el?.dataset.urlValue && [...el.options].some(option => option.value === el.dataset.urlValue)) {
      el.value = el.dataset.urlValue;
      delete el.dataset.urlValue;
    }
  }
}

function getFilteredTrades() {
  const fs = document.getElementById('flt-strat').value;
  const fsym = document.getElementById('flt-sym').value;
  const fsh = document.getElementById('flt-shadow').value;
  const fq = (document.getElementById('flt-search')?.value || '').trim().toUpperCase();
  const range = document.getElementById('flt-date')?.value || 'ALL';
  const nowIst = new Date(Date.now() + IST_OFFSET_SEC * 1000);
  const startOfTodayUtc = Date.UTC(nowIst.getUTCFullYear(), nowIst.getUTCMonth(), nowIst.getUTCDate()) / 1000 - IST_OFFSET_SEC;
  const cutoff = range === 'TODAY' ? startOfTodayUtc
    : range === '7D' ? Date.now() / 1000 - 7 * 86400
      : range === '30D' ? Date.now() / 1000 - 30 * 86400 : 0;
  return cachedTrades.filter(t => {
    if (fsh === 'REAL' && t.is_shadow) return false;
    if (fs !== 'ALL' && t.strategy !== fs) return false;
    if (fsym !== 'ALL' && t.symbol !== fsym) return false;
    if (cutoff && (!Number.isFinite(Number(t.closed_ts)) || Number(t.closed_ts) < cutoff)) return false;
    if (fq) {
      const hay = `${t.symbol} ${t.strategy} ${t.entry_rationale || ''} ${t.exit_reason_label || ''}`.toUpperCase();
      if (!hay.includes(fq)) return false;
    }
    return true;
  });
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
    if (activeLink) {
      sectionLinks.forEach(link => link.classList.toggle('active', link === activeLink));
      history.replaceState(null, '', `${location.pathname}${location.search}#${visible.target.id}`);
    }
  }, { rootMargin: '-110px 0px -65% 0px', threshold: [0, 0.25, 0.5] });
  ['overview', 'positions', 'performance', 'signals', 'history', 'analytics', 'markets', 'strategies']
    .forEach(id => { const el = document.getElementById(id); if (el) sectionObserver.observe(el); });
}

// Controls
async function toggleBot(pause) {
  try {
    await dashboardUtils.runButtonGuard(
      [document.getElementById('btn-pause'), document.getElementById('btn-resume')],
      async () => {
        const res = await fetch('/api/control/' + (pause ? 'pause' : 'resume'), { method: 'POST' });
        if (!res.ok) throw new Error(`Control request failed (${res.status})`);
        await load();
      },
      pause ? 'Pausing…' : 'Resuming…'
    );
  } catch (error) {
    showToast(`Could not ${pause ? 'pause' : 'resume'} the bot: ${error.message}`, 'error');
  }
}

async function triggerScan() {
  const button = document.getElementById('btn-scan');
  if (!latestState?.feed_diagnostics?.connected || latestState?.market_data?.age_seconds == null ||
      Number(latestState.market_data.age_seconds) > 10) {
    showToast('Market feed is waiting; scan will use the current REST fallback.', 'warning');
  }
  try {
    await dashboardUtils.runButtonGuard(button, async () => {
      const res = await fetch('/api/control/scan-now', { method: 'POST' });
      if (!res.ok) throw new Error(`Scan request failed (${res.status})`);
      await load();
    }, 'Scanning…');
  } catch (error) {
    showToast(`Manual scan failed: ${error.message}`, 'error');
  }
}

async function reconnectFeed() {
  const button = document.querySelector('#feed-popover .feed-popover-head button');
  try {
    await dashboardUtils.runButtonGuard(button, async () => {
      const res = await fetch('/api/control/reconnect-feed', { method: 'POST' });
      if (!res.ok) throw new Error(`Reconnect failed (${res.status})`);
      showToast('Market feed reconnect requested.', 'success');
      await load();
    }, 'Reconnecting…');
  } catch (error) {
    showToast(`Could not reconnect market feed: ${error.message}`, 'error');
  }
}

function toggleFeedPopover(force) {
  const popover = document.getElementById('feed-popover');
  const button = document.getElementById('feed-status');
  const open = typeof force === 'boolean' ? force : popover.hidden;
  popover.hidden = !open;
  button.setAttribute('aria-expanded', String(open));
}
document.addEventListener('click', event => {
  const popover = document.getElementById('feed-popover');
  if (!popover.hidden && !popover.contains(event.target) && event.target.id !== 'feed-status') {
    toggleFeedPopover(false);
  }
});

function pushConnectionEvent(event, details = '') {
  connectionEvents.unshift({ ts: Date.now() / 1000, event, details });
  connectionEvents.splice(30);
  renderFeedDiagnostics();
}

function renderFeedDiagnostics() {
  const d = latestState?.feed_diagnostics || {};
  const heartbeat = Number(d.last_heartbeat_ts || 0);
  const lines = [
    `Market WS: ${d.ready_state || (d.connected ? 'OPEN' : 'CLOSED')}`,
    `Dashboard WS: ${wsConn ? ['CONNECTING', 'OPEN', 'CLOSING', 'CLOSED'][wsConn.readyState] || 'UNKNOWN' : 'CLOSED'}`,
    `Last error: ${d.last_error || wsLastError || '—'}`,
    `Close code: ${d.close_code ?? wsLastCloseCode ?? '—'}`,
    `Reconnect retries: ${d.retry_count ?? wsRetryCount}`,
    `Last heartbeat: ${heartbeat ? `${new Date(heartbeat * 1000).toISOString()} (${relativeAge(heartbeat)})` : '—'}`,
    `Dashboard heartbeat: ${wsLastHeartbeat ? `${new Date(wsLastHeartbeat * 1000).toISOString()} (${relativeAge(wsLastHeartbeat)})` : '—'}`,
  ];
  const diagnostics = document.getElementById('feed-diagnostics');
  if (diagnostics) diagnostics.innerHTML = lines.map(line => `<div>${escapeHtml(line)}</div>`).join('');
  const serverEvents = Array.isArray(d.events) ? d.events : [];
  const eventRows = [...connectionEvents, ...serverEvents.map(item => ({
    ts: item.ts, event: `Market ${item.event}`, details: item.error || (item.close_code ? `close ${item.close_code}` : ''),
  }))].sort((a, b) => Number(b.ts) - Number(a.ts)).slice(0, 30);
  const eventList = document.getElementById('feed-event-log');
  if (eventList) eventList.innerHTML = eventRows.length
    ? eventRows.map(item => `<li title="${escapeHtml(timeTooltip(item.ts))}"><span class="mono">${escapeHtml(fmtIstTime(item.ts))}</span> ${escapeHtml(item.event)} ${escapeHtml(item.details || '')}</li>`).join('')
    : '<li class="muted">No connection events recorded.</li>';
  const sys = d.system_status;
  const banner = document.getElementById('system-status-banner');
  if (banner) {
    banner.hidden = !sys;
    banner.textContent = sys ? `${String(sys.status || 'Exchange status').replace(/_/g, ' ')}${sys.message ? ` · ${sys.message}` : ''}` : '';
  }
}

function updateStaleWatchdog() {
  const feed = latestState?.market_data || {};
  const d = latestState?.feed_diagnostics || {};
  const tickTs = feed.age_seconds != null && Number(feed.age_seconds) >= 0
    ? Number(latestState?.server_ts || Date.now() / 1000) - Number(feed.age_seconds)
    : 0;
  const heartbeatTs = Number(d.last_heartbeat_ts || 0);
  feedActivityTs = Math.max(tickTs, heartbeatTs);
  const elapsed = feedActivityTs ? Math.max(0, Date.now() / 1000 - feedActivityTs) : Infinity;
  const stale = elapsed > 10;
  const button = document.getElementById('feed-status');
  if (stale) {
    if (Number.isFinite(elapsed)) {
      button.textContent = `Feed stale: ${Math.floor(elapsed)}s ago`;
      button.className = 'feed-status stale';
    } else {
      button.textContent = d.connected ? 'Feed stale: unavailable' : `Market feed: ${d.ready_state || 'waiting'}`;
      button.className = `feed-status ${d.connected ? 'stale' : 'unavailable'}`;
    }
  } else if (d.connected) {
    button.textContent = `Market feed: ${formatAge(elapsed)} · ${feed.ticker_count || 0} sym`;
    button.className = 'feed-status';
  } else {
    button.textContent = `Market feed: ${d.ready_state || 'waiting'}`;
    button.className = 'feed-status unavailable';
  }
  const statusPill = document.getElementById('status-pill');
  const degraded = !d.connected || stale;
  if (!latestState?.paused && degraded) {
    statusPill.innerHTML = '<span class="dot"></span> WAITING';
    statusPill.className = 'pill degraded';
  } else if (!latestState?.paused) {
    statusPill.innerHTML = '<span class="dot"></span> RUNNING';
    statusPill.className = 'pill running connected';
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
  const rows = filteredUniverseRows();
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
    return `<div class="asset-pill ${safeCategory}" onclick="openSymbolInspector('${escapeHtml(u.symbol)}', {kind:'universe'})">
      <span class="sym"><span>${escapeHtml(u.symbol)}</span>${catBadge}</span>
      <span class="px-info"><span>${px}</span><span class="${chgCls}">${chg}</span></span>
    </div>`;
  }).join('') : '<div class="muted">No matching markets</div>';
  if (currentInspector?.kind === 'universe') updateInspectorNavigation();
}

function filteredUniverseRows() {
  const q = (document.getElementById('mkt-search')?.value || '').trim().toUpperCase();
  return cachedUniverse.filter(u => {
    if (universeFilter !== 'ALL' && u.category !== universeFilter) return false;
    if (q && !u.symbol.toUpperCase().includes(q)) return false;
    return true;
  });
}

function renderTrades() {
  const rows = getFilteredTrades();

  const tbl = document.getElementById('trades-tbl');
  tbl.innerHTML = `<tr>
    <th>Closed (IST)</th><th>Contract</th><th>Strategy · Regime</th><th class="num">Entry → Exit</th>
    <th class="num">Net PnL · R</th><th class="num">MFE / MAE</th><th class="num">Fees</th>
    <th>Exit</th><th>Entry Reason</th>
  </tr>` + (rows.length ? rows.map(t => {
    const dt = fmtIstDateTime(t.closed_ts);
    const shBadge = t.is_shadow ? ' <span class="badge badge-shadow">SHD</span>' : '';
    const tradeSideBadge = sideBadge(t.side);
    const pnlCls = Number(t.net_pnl_usd) >= 0 ? 'pos' : 'neg';
    const rCls = Number(t.r_multiple) >= 0 ? 'pos' : 'neg';
    const entryReason = escapeHtml(t.entry_rationale || '—');
    const exitRaw = String(t.exit_reason || '—').replace(/_/g, ' ');
    const exitFull = escapeHtml(t.exit_reason_label || exitRaw);
    const pats = (t.candle_patterns || []).filter(p => p !== 'NO_PATTERN');
    const patHint = pats.length ? ` · ${escapeHtml(pats[0])}` : '';
    const rawIdx = cachedTrades.indexOf(t);
    return `<tr class="clickable" onclick="openTradeInspector(${rawIdx})">
      <td class="mono muted nowrap" title="${escapeHtml(timeTooltip(t.closed_ts))}">${dt}</td>
      <td class="nowrap"><strong>${escapeHtml(t.symbol)}</strong> ${tradeSideBadge}${shBadge}<span class="cell-sub mono">${escapeHtml(t.leverage)}x · ${escapeHtml(t.timeframe)}</span></td>
      <td class="nowrap">${escapeHtml(t.strategy)}<span class="cell-sub">${escapeHtml(t.regime)}${patHint}</span></td>
      <td class="num mono nowrap">${escapeHtml(t.entry_price)} → ${escapeHtml(t.exit_price)}</td>
      <td class="num mono nowrap"><strong class="${pnlCls}">${fmtUsd(t.net_pnl_usd, true)}</strong><span class="cell-sub ${rCls}">${fmtSigned(t.r_multiple, 'R', 2)}</span></td>
      <td class="num mono nowrap">${dashboardUtils.tradeMetric(t.mfe_r, rows.length, 'R')} / ${dashboardUtils.tradeMetric(t.mae_r, rows.length, 'R')}</td>
      <td class="num mono nowrap">${fmtUsd(Number(t.fees_usd) + Number(t.funding_usd))}</td>
      <td class="nowrap" title="${exitFull}">${escapeHtml(exitRaw)}</td>
      <td class="reason-cell muted" title="${entryReason}">${entryReason}</td>
    </tr>`;
  }).join('') : '<tr><td colspan="9" class="muted">No closed trades matching current filters.</td></tr>');
  renderTradeSummary(rows);
  updateHistoryUrl();
  if (currentInspector?.kind === 'trade') updateInspectorNavigation();
}

function renderTradeSummary(rows) {
  const count = rows.length;
  const wins = rows.filter(t => Number(t.net_pnl_usd) > 0).length;
  const avgR = count ? rows.reduce((sum, t) => sum + Number(t.r_multiple || 0), 0) / count : null;
  const net = count ? rows.reduce((sum, t) => sum + Number(t.net_pnl_usd || 0), 0) : null;
  const summary = document.getElementById('trade-summary');
  if (summary) summary.innerHTML =
    `<span>Total Trades <strong>${count}</strong></span>` +
    `<span>Weighted WR <strong>${dashboardUtils.tradeMetric(count ? wins / count * 100 : null, count, '%', 1)}</strong></span>` +
    `<span>Avg R <strong>${dashboardUtils.tradeMetric(avgR, count, 'R')}</strong></span>` +
    `<span>Total Net PnL <strong>${count ? fmtUsd(net, true) : '—'}</strong></span>`;
}

function exportTrades() {
  const rows = getFilteredTrades();
  const format = document.getElementById('export-format')?.value || 'csv';
  const fields = ['trade_id', 'closed_ts', 'symbol', 'strategy', 'side', 'timeframe', 'entry_price', 'exit_price', 'net_pnl_usd', 'r_multiple', 'mfe_r', 'mae_r', 'is_shadow'];
  let content;
  let type;
  if (format === 'json') {
    content = JSON.stringify(rows, null, 2);
    type = 'application/json';
  } else {
    const quote = value => `"${String(value ?? '').replace(/"/g, '""')}"`;
    content = [fields.join(','), ...rows.map(row => fields.map(field => quote(row[field])).join(','))].join('\n');
    type = 'text/csv';
  }
  const url = URL.createObjectURL(new Blob([content], { type }));
  const link = document.createElement('a');
  link.href = url;
  link.download = `delta-trades-${new Date().toISOString().slice(0, 10)}.${format}`;
  link.click();
  URL.revokeObjectURL(url);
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

function openDrawerShell(title, subtitle, bodyHtml, symbol, timeframe, levels, context = {}) {
  currentInspector = { symbol, timeframe, levels, ...context };
  document.getElementById('drawer-title').textContent = title;
  document.getElementById('drawer-sub').textContent = subtitle;
  document.getElementById('drawer-meta').innerHTML = bodyHtml;
  document.getElementById('drawer-backdrop').classList.add('open');
  updateInspectorNavigation();
  loadDrawerCandles(symbol, timeframe || '15m');
}

function closeDrawer() {
  document.getElementById('drawer-backdrop').classList.remove('open');
  currentInspector = null;
  updateInspectorNavigation();
}

function switchDrawerTimeframe(tf) {
  if (!currentInspector) return;
  currentInspector.timeframe = tf;
  loadDrawerCandles(currentInspector.symbol, tf);
}

function executionHeader(strategy, score, multiplier, mfe, mae, count = 1) {
  return `<div class="execution-header">
    <span>Strategy ${escapeHtml(strategy || '—')}</span>
    <span>Score ${dashboardUtils.numberOrDash(score, '', 1)}</span>
    <span>Multiplier ${dashboardUtils.numberOrDash(multiplier, 'x', 2)}</span>
    <span>MFE / MAE ${dashboardUtils.tradeMetric(mfe, count, 'R')} / ${dashboardUtils.tradeMetric(mae, count, 'R')}</span>
  </div>`;
}

function updateInspectorNavigation() {
  const sequence = currentInspector?.kind === 'trade'
    ? getFilteredTrades()
    : currentInspector?.kind === 'universe' ? filteredUniverseRows() : [];
  let index = -1;
  if (currentInspector?.kind === 'trade') {
    index = currentInspector.tradeId != null
      ? sequence.findIndex(trade => trade.trade_id === currentInspector.tradeId)
      : sequence.indexOf(cachedTrades[currentInspector.index]);
  } else if (currentInspector?.kind === 'universe') {
    index = sequence.findIndex(item => item.symbol === currentInspector.symbol);
  }
  const canNavigate = sequence.length > 1 && index >= 0;
  const prev = document.getElementById('inspector-prev');
  const next = document.getElementById('inspector-next');
  prev.disabled = !canNavigate || index <= 0;
  next.disabled = !canNavigate || index >= sequence.length - 1;
}

function stepInspector(delta) {
  if (!currentInspector) return;
  if (currentInspector.kind === 'trade') {
    const sequence = getFilteredTrades();
    const index = currentInspector.tradeId != null
      ? sequence.findIndex(trade => trade.trade_id === currentInspector.tradeId)
      : sequence.indexOf(cachedTrades[currentInspector.index]);
    const target = sequence[index + delta];
    if (target) openTradeInspector(cachedTrades.indexOf(target));
  } else if (currentInspector.kind === 'universe') {
    const sequence = filteredUniverseRows();
    const index = sequence.findIndex(item => item.symbol === currentInspector.symbol);
    const target = sequence[index + delta];
    if (target) openSymbolInspector(target.symbol, { kind: 'universe' });
  }
}

function openPositionInspector(idx) {
  const p = cachedPositions[idx];
  if (!p) return;
  const indBadges = Object.entries(p.indicators_summary || {})
    .map(([k, v]) => `<span class="sym-tf-chip">${escapeHtml(k)}: ${escapeHtml(v)}</span>`).join(' ') || '<span class="muted">None</span>';
  const closeBtn = latestState?.mode === 'paper'
    ? `<button class="btn btn-danger btn-sm" onclick="closePositionManual('${escapeHtml(p.position_id)}')">Close Position</button>`
    : '';
  const html = executionHeader(p.strategy, p.effective_score ?? p.raw_score, p.learned_multiplier, p.mfe_r, p.mae_r) + `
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
  }, { kind: 'position', index: idx });
}

function openTradeInspector(idx) {
  const t = cachedTrades[idx];
  if (!t) return;
  let inds = {};
  try { inds = JSON.parse(t.indicators_json || '{}'); } catch {}
  const indBadges = Object.entries(inds)
    .map(([k, v]) => `<span class="sym-tf-chip">${escapeHtml(k)}: ${escapeHtml(v)}</span>`).join(' ') || '<span class="muted">None</span>';
  const html = executionHeader(
    t.strategy, t.effective_score ?? t.raw_score ?? t.score,
    t.learned_multiplier ?? t.multiplier, t.mfe_r, t.mae_r
  ) + `
    <div class="meta-grid">
      <div class="meta-box"><div class="k">Net PnL / R</div><div class="v ${t.net_pnl_usd >= 0 ? 'pos' : 'neg'}">${fmtUsd(t.net_pnl_usd, true)} (${fmtSigned(t.r_multiple, 'R', 2)})</div></div>
      <div class="meta-box"><div class="k">MFE / MAE</div><div class="v">${dashboardUtils.tradeMetric(t.mfe_r, 1, 'R')} / ${dashboardUtils.tradeMetric(t.mae_r, 1, 'R')}</div></div>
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
  }, { kind: 'trade', index: idx, tradeId: t.trade_id });
}

function openSymbolInspector(symbol, context = {}) {
  const tick = cachedUniverse.find(u => u.symbol === symbol);
  const html = `
    <div class="meta-grid">
      <div class="meta-box"><div class="k">Mark Price</div><div class="v">${tick?.mark_price != null ? fmtUsd(tick.mark_price, false, tick.mark_price < 10 ? 4 : 2) : '—'}</div></div>
      <div class="meta-box"><div class="k">24h Change</div><div class="v ${(tick?.change_24h_pct || 0) >= 0 ? 'pos' : 'neg'}">${tick?.change_24h_pct != null ? fmtSigned(tick.change_24h_pct, '%', 2) : '—'}</div></div>
      <div class="meta-box"><div class="k">24h Turnover</div><div class="v">${tick?.turnover_usd ? '$' + Number(tick.turnover_usd).toLocaleString() : '—'}</div></div>
      <div class="meta-box"><div class="k">8h Funding</div><div class="v">${tick?.funding_rate_pct != null ? fmtSigned(tick.funding_rate_pct, '%', 4) : '—'}</div></div>
    </div>
  `;
  openDrawerShell(`${symbol} · Perpetual Chart`, `${tick?.category || 'PERPETUAL'} · Delta India`, html, symbol, '15m', null, {
    kind: context.kind === 'universe' ? 'universe' : 'symbol',
  });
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
    toggleFeedPopover(false);
    closeDrawer();
  } else if (e.key === 'ArrowUp' || e.key === 'ArrowDown') {
    const target = e.target;
    if ((e.metaKey || e.ctrlKey) || target?.matches('input, textarea, select, [contenteditable="true"]')) return;
    if (currentInspector?.kind === 'trade' || currentInspector?.kind === 'universe') {
      e.preventDefault();
      stepInspector(e.key === 'ArrowUp' ? -1 : 1);
    }
  }
});

// Render State
function applyState(d) {
  latestState = d;
  clearAlert();

  const modePill = document.getElementById('mode-pill');
  modePill.textContent = d.mode.toUpperCase();
  modePill.className = 'pill ' + (window.__deltaModeClass ? window.__deltaModeClass(d) : 'paper');
  document.querySelector('.topbar')?.classList.toggle('mode-live', d.mode === 'live');
  document.querySelector('.topbar')?.classList.toggle('mode-paper', d.mode !== 'live');

  const statusPill = document.getElementById('status-pill');
  const feedDiagnostics = d.feed_diagnostics || {};
  const feedAge = d.market_data?.age_seconds == null ? NaN : Number(d.market_data.age_seconds);
  const feedStale = !Number.isFinite(feedAge) || feedAge > 10;
  const feedConnected = Boolean(feedDiagnostics.connected);
  statusPill.innerHTML = d.paused ? '<span class="dot"></span> PAUSED'
    : feedConnected && !feedStale ? '<span class="dot"></span> RUNNING'
      : '<span class="dot"></span> WAITING';
  statusPill.className = `pill ${d.paused ? 'paused' : feedConnected && !feedStale ? 'running connected' : 'degraded'}`;
  document.getElementById('btn-pause').classList.toggle('btn-hidden', Boolean(d.paused));
  document.getElementById('btn-resume').classList.toggle('btn-hidden', !Boolean(d.paused));

  const scanAge = d.last_scan_ts ? (d.server_ts - d.last_scan_ts) : null;
  document.getElementById('scan-time').textContent = d.last_scan_ts
    ? `Scan ${formatAge(scanAge)}`
    : 'Awaiting scan';
  const scanDate = document.getElementById('last-scan-absolute');
  scanDate.textContent = d.last_scan_ts ? `Last Scan ${fmtIstDateTime(d.last_scan_ts)} IST` : 'Last Scan —';
  scanDate.title = d.last_scan_ts ? timeTooltip(d.last_scan_ts) : 'No scan recorded';

  const feed = d.market_data || {};
  if (feed.age_seconds != null && Number.isFinite(Number(feed.age_seconds))) {
    const ts = Number(d.server_ts || Date.now() / 1000) - Number(feed.age_seconds);
    feedActivityTs = Math.max(feedActivityTs, ts);
  }
  renderFeedDiagnostics();
  updateStaleWatchdog();

  const s = d.summary || {};
  const pnlCls = s.net_pnl_usd >= 0 ? 'pos' : 'neg';
  const ddCls = s.current_dd_pct > 8 ? 'neg' : s.current_dd_pct > 4 ? 'warn' : 'pos';
  const equity = s.equity_usd ?? s.initial_capital_usd ?? (Number(window.__deltaInitialCapital) || 0);
  document.getElementById('hero-equity').textContent = fmtUsd(equity);
  const heroPnl = `${fmtUsd(s.net_pnl_usd)} (${fmtSigned(s.roi_pct, '%', 2)})`;
  const eqSubEl = document.getElementById('hero-equity-sub');
  eqSubEl.textContent = heroPnl;
  eqSubEl.className = `mono ${pnlCls}`;
  const dailyPnlPct = s.daily_start_equity_usd
    ? Number(s.daily_pnl_usd || 0) / Number(s.daily_start_equity_usd) * 100
    : null;
  document.getElementById('risk-pills').innerHTML = [
    `<span class="risk-pill"><b>Margin</b> ${dashboardUtils.numberOrDash(s.used_margin_pct, '%', 1)}</span>`,
    `<span class="risk-pill"><b>Open Risk</b> ${dashboardUtils.numberOrDash(s.total_open_risk_r, 'R')} / ${fmtUsd(s.total_open_risk_usd)}</span>`,
    `<span class="risk-pill"><b>Daily</b> ${fmtUsd(s.daily_pnl_usd, true)} · ${dashboardUtils.numberOrDash(dailyPnlPct, '%', 2)}</span>`,
    `<span class="risk-pill"><b>Net Exposure</b> ${fmtUsd(s.net_directional_exposure_usd, true, 0)} · L ${fmtUsd(s.long_exposure_usd, false, 0)} / S ${fmtUsd(s.short_exposure_usd, false, 0)}</span>`,
  ].join('');

  // 6-card balanced KPI grid
  const kpis = [
    { label: 'Account Equity', val: fmtUsd(s.equity_usd ?? equity), sub: `Wallet ${fmtUsd(s.wallet_balance_usd)} · Init ${fmtUsd(s.initial_capital_usd ?? window.__deltaInitialCapital, false, 0)}` },
    { label: 'Net PnL / ROI', val: `<span class="${pnlCls}">${fmtUsd(s.net_pnl_usd, true)}</span>`, sub: `ROI ${fmtSigned(s.roi_pct, '%', 2)} · Lev ${dashboardUtils.numberOrDash(d.leverage_bounds?.[0], '', 0)}–${dashboardUtils.numberOrDash(d.leverage_bounds?.[1], '', 0)}x` },
    { label: 'Open uPnL', val: `<span class="${s.unrealized_pnl_usd >= 0 ? 'pos' : 'neg'}">${fmtUsd(s.unrealized_pnl_usd, true)}</span>`, sub: `${s.open_positions} open position${s.open_positions === 1 ? '' : 's'}` },
    { label: 'Drawdown (Cur/Max)', val: `<span class="${ddCls}">${dashboardUtils.numberOrDash(s.current_dd_pct, '%')} / ${dashboardUtils.numberOrDash(s.max_dd_pct, '%')}</span>`, sub: `Daily ${dashboardUtils.numberOrDash(s.daily_dd_pct, '%')} · Halt ${dashboardUtils.numberOrDash(s.hard_dd_limit_pct, '%')}` },
    { label: 'Win Rate / PF', val: dashboardUtils.tradeMetric(s.win_rate_pct, s.total_trades, '%', 1), sub: `${s.total_trades || 0} trades · PF ${dashboardUtils.tradeMetric(s.profit_factor, s.total_trades, '', 2)}` },
    { label: 'Margin Used / Free', val: `${fmtUsd(s.used_margin_usd, false, 0)} / ${fmtUsd(s.free_margin_usd, false, 0)}`, sub: `Total fees ${fmtUsd(s.total_fees_usd)}` },
  ];
  document.getElementById('kpi-strip').innerHTML = kpis.map(k =>
    `<div class="kpi"><div class="kpi-label">${k.label}</div><div class="kpi-val">${k.val}</div><div class="kpi-sub">${k.sub}</div></div>`
  ).join('');

  if (chartsAvailable && d.equity_curve && d.equity_curve.length) {
    eqSeries.setData(d.equity_curve.map(pt => ({ time: pt.ts, value: pt.equity_usd })));
    ddSeries.setData(d.equity_curve.map(pt => ({ time: pt.ts, value: -Math.abs(pt.drawdown_pct) })));
    document.getElementById('eq-sub').textContent = `Peak ${fmtUsd(s.peak_equity_usd)}`;
    document.getElementById('dd-sub').textContent = `Max ${dashboardUtils.numberOrDash(s.max_dd_pct, '%')} · Halt ${dashboardUtils.numberOrDash(s.hard_dd_limit_pct, '%')}`;
  }

  const lc = d.learning_curve || [];
  if (chartsAvailable && lc.length) {
    cumRSeries.setData(lc.map(pt => ({ time: pt.ts, value: pt.cum_r })));
    rollRSeries.setData(lc.map(pt => ({ time: pt.ts, value: pt.rolling_avg_r })));
    rollWrSeries.setData(lc.map(pt => ({ time: pt.ts, value: pt.rolling_win_rate_pct })));
    const last = lc[lc.length - 1];
    document.getElementById('lc-sub').textContent = `Cum ${fmtSigned(last.cum_r, 'R', 2)} · Roll10 WR ${dashboardUtils.numberOrDash(last.rolling_win_rate_pct, '%', 1)}`;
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
      const signalSideBadge = sideBadge(side);
      const reason = escapeHtml(sig.rationale || sig.entry_reason || '—');
      return `<tr class="clickable" onclick="openSymbolInspector('${escapeHtml(sig.symbol)}')">
        <td class="mono muted nowrap" title="${escapeHtml(timeTooltip(sig.ts))}">${dt}</td>
        <td class="nowrap"><strong>${escapeHtml(sig.symbol)}</strong> ${signalSideBadge}</td>
        <td class="nowrap">${escapeHtml(sig.strategy || '—')} <span class="muted">${escapeHtml(sig.timeframe || '')}</span></td>
        <td class="num"><span class="signal-score">${dashboardUtils.numberOrDash(sig.effective_score ?? sig.raw_score, '', 0)}</span></td>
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
    const tracked = Number(ra.total_tracked || 0);
    rejSumEl.textContent = `${tracked} tracked · WR ${dashboardUtils.tradeMetric(ra.win_rate_pct, tracked, '%', 1)} · ${dashboardUtils.tradeMetric(ra.net_r, tracked, 'R')}`;
  }
  const rejTblEl = document.getElementById('rej-tbl');
  if (rejTblEl) {
    const rRows = ra.by_reason || [];
    const tracked = rRows.reduce((sum, row) => sum + Number(row.count || 0), 0);
    const wins = rRows.reduce((sum, row) => sum + Number(row.wins || 0), 0);
    const netR = rRows.reduce((sum, row) => sum + Number(row.net_r || 0), 0);
    rejTblEl.innerHTML =
      '<tr><th>Rejection Reason</th><th class="num">Count</th><th class="num">WR %</th><th class="num">Net R</th><th>Verdict</th></tr>' +
      (rRows.length ? rRows.map(r => {
        const vBadge = r.verdict === 'MISSED_ALPHA'
          ? '<span class="badge badge-long">MISSED ALPHA</span>'
          : '<span class="badge badge-short">SAVED LOSS</span>';
        return `<tr>
          <td>${escapeHtml(r.reason)}</td>
          <td class="num mono">${r.count}</td>
          <td class="num mono">${dashboardUtils.tradeMetric(r.win_rate_pct, r.count, '%', 1)}</td>
          <td class="num mono ${r.net_r >= 0 ? 'pos' : 'neg'}">${fmtSigned(r.net_r, 'R', 2)}</td>
          <td>${vBadge}</td>
        </tr>`;
      }).join('') : '<tr><td colspan="5" class="muted">No closed counterfactual rejections yet.</td></tr>') +
      `<tr class="summary-row"><td>Total</td><td class="num mono">${tracked}</td>
        <td class="num mono">${dashboardUtils.tradeMetric(tracked ? wins / tracked * 100 : null, tracked, '%', 1)}</td>
        <td class="num mono">${dashboardUtils.tradeMetric(tracked ? netR : null, tracked, 'R')}</td><td>—</td></tr>`;
  }

  const renderBreakdown = (rows, emptyMsg) => {
  if (!rows.length) {
    return `<tr><td colspan="5" class="muted">${emptyMsg}</td></tr>
      <tr class="summary-row"><td>Total</td><td class="num mono">0</td><td class="num mono">—</td><td class="num mono">—</td><td class="num mono">—</td></tr>`;
  }
  const trades = rows.reduce((sum, row) => sum + Number(row.trades || 0), 0);
  const wins = rows.reduce((sum, row) => sum + Number(row.wins || 0), 0);
  const rSum = rows.reduce((sum, row) => sum + Number(row.avg_r || 0) * Number(row.trades || 0), 0);
  const net = rows.reduce((sum, row) => sum + Number(row.net_pnl_usd || 0), 0);
  return rows.map(p =>
    `<tr><td>${escapeHtml(p.name)}</td><td class="num mono">${p.trades}</td><td class="num mono">${dashboardUtils.tradeMetric(p.win_rate_pct, p.trades, '%', 1)}</td>
     <td class="num mono ${p.avg_r >= 0 ? 'pos' : 'neg'}">${dashboardUtils.tradeMetric(p.avg_r, p.trades, 'R')}</td>
     <td class="num mono ${p.net_pnl_usd >= 0 ? 'pos' : 'neg'}">${fmtUsd(p.net_pnl_usd, true)}</td></tr>`
  ).join('') + `<tr class="summary-row"><td>Total</td><td class="num mono">${trades}</td>
    <td class="num mono">${dashboardUtils.tradeMetric(trades ? wins / trades * 100 : null, trades, '%', 1)}</td>
    <td class="num mono">${dashboardUtils.tradeMetric(trades ? rSum / trades : null, trades, 'R')}</td>
    <td class="num mono">${trades ? fmtUsd(net, true) : '—'}</td></tr>`;
  };

  document.getElementById('pattern-tbl').innerHTML =
    '<tr><th>Pattern</th><th class="num">Trades</th><th class="num">WR %</th><th class="num">Avg R</th><th class="num">Net PnL</th></tr>' +
    renderBreakdown(ls.by_pattern || [], 'No closed trades yet.');
  document.getElementById('session-tbl').innerHTML =
    '<tr><th>Session</th><th class="num">Trades</th><th class="num">WR %</th><th class="num">Avg R</th><th class="num">Net PnL</th></tr>' +
    renderBreakdown(ls.by_session || [], 'No closed trades yet.');

  const assetTbl = document.getElementById('asset-tbl');
  if (assetTbl) {
    const assetRows = ls.by_symbol || [];
    const initCap = Number(s.initial_capital_usd || 1000);
    const totTrades = assetRows.reduce((acc, r) => acc + Number(r.trades || 0), 0);
    const totWins = assetRows.reduce((acc, r) => acc + Number(r.wins || 0), 0);
    const totRSum = assetRows.reduce((acc, r) => acc + Number(r.avg_r || 0) * Number(r.trades || 0), 0);
    const totNet = assetRows.reduce((acc, r) => acc + Number(r.net_pnl_usd || 0), 0);
    const totRet = initCap > 0 ? (totNet / initCap) * 100 : 0;
    assetTbl.innerHTML =
      '<tr><th>Asset</th><th class="num">Trades</th><th class="num">WR %</th><th class="num">Avg R</th><th class="num">Net PnL</th><th class="num">Return %</th></tr>' +
      (assetRows.length ? assetRows.map(r => {
        const retPct = initCap > 0 ? (Number(r.net_pnl_usd || 0) / initCap) * 100 : 0;
        const pnlCls = Number(r.net_pnl_usd || 0) >= 0 ? 'pos' : 'neg';
        const rCls = Number(r.avg_r || 0) >= 0 ? 'pos' : 'neg';
        return `<tr class="clickable" onclick="openSymbolInspector('${escapeHtml(r.name)}')">
          <td><strong>${escapeHtml(r.name)}</strong></td>
          <td class="num mono">${r.trades}</td>
          <td class="num mono">${dashboardUtils.tradeMetric(r.win_rate_pct, r.trades, '%', 1)}</td>
          <td class="num mono ${rCls}">${dashboardUtils.tradeMetric(r.avg_r, r.trades, 'R')}</td>
          <td class="num mono ${pnlCls}">${fmtUsd(r.net_pnl_usd, true)}</td>
          <td class="num mono ${pnlCls}">${retPct >= 0 ? '+' : ''}${retPct.toFixed(2)}%</td>
        </tr>`;
      }).join('') + `<tr class="summary-row"><td>Total</td><td class="num mono">${totTrades}</td>
        <td class="num mono">${dashboardUtils.tradeMetric(totTrades ? totWins / totTrades * 100 : null, totTrades, '%', 1)}</td>
        <td class="num mono">${dashboardUtils.tradeMetric(totTrades ? totRSum / totTrades : null, totTrades, 'R')}</td>
        <td class="num mono ${totNet >= 0 ? 'pos' : 'neg'}">${totTrades ? fmtUsd(totNet, true) : '—'}</td>
        <td class="num mono ${totNet >= 0 ? 'pos' : 'neg'}">${totTrades ? (totRet >= 0 ? '+' : '') + totRet.toFixed(2) + '%' : '—'}</td></tr>`
      : '<tr><td colspan="6" class="muted">No closed trades yet.</td></tr>');
  }

  const learnBuckets = d.learning_buckets || [];
  const learnTrades = learnBuckets.reduce((sum, b) => sum + Number(b.total_trades || 0), 0);
  const learnWins = learnBuckets.reduce((sum, b) => sum + Number(b.wins || 0), 0);
  const learnExpR = learnBuckets.reduce((sum, b) => sum + Number(b.decayed_expectancy_r || 0) * Number(b.total_trades || 0), 0);
  const learnMfe = learnBuckets.reduce((sum, b) => sum + Number(b.avg_mfe_r || 0) * Number(b.total_trades || 0), 0);
  const learnMae = learnBuckets.reduce((sum, b) => sum + Number(b.avg_mae_r || 0) * Number(b.total_trades || 0), 0);
  document.getElementById('learn-tbl').innerHTML =
    '<tr><th>Bucket</th><th class="num">Trades</th><th class="num">WR</th><th class="num">Exp R</th><th class="num">MFE / MAE</th><th>Multiplier</th><th>Status</th></tr>' +
    (learnBuckets.map(b => {
      const wr = dashboardUtils.tradeMetric(
        b.total_trades ? (b.wins / b.total_trades) * 100 : null,
        b.total_trades,
        '%',
        0
      );
      const mult = Number(b.learned_multiplier);
      const hasMultiplier = b.learned_multiplier != null && Number.isFinite(mult);
      const pct = hasMultiplier ? Math.max(5, Math.min(100, ((mult - 0.55) / (1.40 - 0.55)) * 100)) : 0;
      const mCls = mult >= 1.0 ? 'pos' : 'neg';
      const shProg = b.throttled ? ` (${b.shadow_trades_since_throttle}/4)` : '';
      return `<tr>
        <td class="mono">${escapeHtml(b.bucket_key)}</td>                <td class="num mono">${b.total_trades}</td><td class="num mono">${wr}</td>
        <td class="num mono ${b.decayed_expectancy_r >= 0 ? 'pos' : 'neg'}">${dashboardUtils.tradeMetric(b.decayed_expectancy_r, b.total_trades, 'R')}</td>
        <td class="num mono">${dashboardUtils.tradeMetric(b.avg_mfe_r, b.total_trades, 'R')} / ${dashboardUtils.tradeMetric(b.avg_mae_r, b.total_trades, 'R')}</td>
        <td>${hasMultiplier ? `<div class="meter-wrap"><div class="meter-bar"><div class="meter-fill ${mCls}" style="width:${pct.toFixed(0)}%"></div></div><span class="mono">${dashboardUtils.numberOrDash(mult, 'x', 2)}</span></div>` : '—'}</td>
        <td>${b.throttled ? `<span class="neg">SHADOW${shProg}</span>` : '<span class="pos">ACTIVE</span>'}</td>
      </tr>`;
    }).join('') || '<tr><td colspan="7" class="muted">Populates after trades close.</td></tr>') +
    `<tr class="summary-row"><td>Total</td><td class="num mono">${learnTrades}</td>
      <td class="num mono">${dashboardUtils.tradeMetric(learnTrades ? learnWins / learnTrades * 100 : null, learnTrades, '%', 1)}</td>
      <td class="num mono">${dashboardUtils.tradeMetric(learnTrades ? learnExpR / learnTrades : null, learnTrades, 'R')}</td>
      <td class="num mono">${dashboardUtils.tradeMetric(learnTrades ? learnMfe / learnTrades : null, learnTrades, 'R')} / ${dashboardUtils.tradeMetric(learnTrades ? learnMae / learnTrades : null, learnTrades, 'R')}</td>
      <td colspan="2">—</td></tr>`;

  cachedPositions = d.open_positions || [];
  const totalOpenPnl = cachedPositions.reduce((total, p) => total + Number(p.unrealized_pnl_usd || 0), 0);
  document.getElementById('position-summary').textContent =
    `${cachedPositions.length} open · uPnL ${fmtUsd(totalOpenPnl, true)}`;
  document.getElementById('open-pos').innerHTML =
    '<tr><th>Symbol</th><th>Strategy · TF</th><th>Side</th><th class="num">Qty</th><th class="num">Lev</th><th class="num">Entry / Mark</th><th class="num">uPnL · R</th><th class="num">SL</th><th class="num" title="Estimated gross profit and return on margin; excludes fees and funding">TP1 / TP2 · Est. PnL</th><th class="num">Liq. Buffer</th><th class="num">Held</th></tr>' +
    (cachedPositions.length ? cachedPositions.map((p, idx) => {
      const positionSideBadge = sideBadge(p.side);
      const pnlClass = Number(p.unrealized_pnl_usd) >= 0 ? 'pos' : 'neg';
      const liqDistance = p.liquidation_distance_pct;
      const liqClass = liqDistance != null && Number(liqDistance) < 8 ? 'danger'
        : liqDistance != null && Number(liqDistance) < 15 ? 'warn' : '';
      const liqBuffer = liqDistance == null
        ? '—'
        : `<span>${dashboardUtils.numberOrDash(liqDistance, '%')}</span><span class="cell-sub muted">(${dashboardUtils.formatPrice(p.liquidation_price)})</span>`;
      const tp1Hit = p.partial_tp_taken || (p.take_profit_1 != null &&
        (p.side === 'long' ? Number(p.mark_price) >= Number(p.take_profit_1) : Number(p.mark_price) <= Number(p.take_profit_1)));
      return `<tr class="position-live clickable" onclick="openPositionInspector(${idx})">
        <td class="nowrap"><strong>${escapeHtml(p.symbol)}</strong></td>
        <td class="nowrap">${escapeHtml(p.strategy)} <span class="muted">${escapeHtml(p.timeframe)}</span></td>
        <td>${positionSideBadge}</td>
        <td class="num mono">${escapeHtml(p.contracts)}</td><td class="num mono">${escapeHtml(p.leverage)}x</td>
        <td class="num mono nowrap"><span>${dashboardUtils.formatPrice(p.entry_price)}</span><span class="cell-sub">${dashboardUtils.formatPrice(p.mark_price)}</span></td>
        <td class="num mono ${pnlClass}"><strong>${fmtUsd(p.unrealized_pnl_usd, true)}</strong> <span class="muted">${fmtSigned(p.current_r, 'R', 2)}</span></td>
        <td class="num mono neg">${dashboardUtils.formatPrice(p.stop_loss)}</td>
        <td class="num mono nowrap">
          <div class="target-stack" title="Estimated gross profit and return on margin; excludes fees and funding">
            ${[p.take_profit_1, p.take_profit_2].map(target => {
              const estimate = dashboardUtils.targetProfit(p, target);
              const profit = estimate ? fmtUsd(estimate.pnl, true) : '—';
              const returnPct = estimate ? fmtSigned(estimate.returnPct, '%', 2) : '—';
              const estimateClass = estimate && estimate.pnl < 0 ? 'neg' : 'pos';
              return `<div class="target-level"><span>${dashboardUtils.formatPrice(target)}</span><span class="target-profit ${estimate ? estimateClass : ''}">${profit} (${returnPct})</span></div>`;
            }).join('')}
          </div>
        </td>
        <td class="num mono nowrap liq-buffer ${liqClass}">${liqBuffer}</td>
        <td class="num mono nowrap">${escapeHtml(p.held_hours)}h${tp1Hit ? ' · <span class="pos">TP1 HIT</span>' : ''}${p.trailing_active ? ' · Trail' : ''}</td>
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
  applyUrlFilterValues();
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
      wsLastError = null;
      pushConnectionEvent('Dashboard connected');
      if (wsChip) { wsChip.textContent = 'WS LIVE'; wsChip.className = 'ws-chip live'; }
    };
    wsConn.onmessage = ev => {
      wsLastHeartbeat = Date.now() / 1000;
      try {
        applyState(JSON.parse(ev.data));
      } catch (error) {
        wsLastError = `Invalid dashboard state message: ${error.message}`;
        pushConnectionEvent('Dashboard message error', wsLastError);
      }
    };
    wsConn.onclose = ev => {
      wsConnected = false;
      wsLastCloseCode = ev.code;
      wsRetryCount += 1;
      pushConnectionEvent('Dashboard disconnected', `close ${ev.code}${ev.reason ? ` · ${ev.reason}` : ''}`);
      if (wsChip) { wsChip.textContent = 'POLL 10s'; wsChip.className = 'ws-chip'; }
      setTimeout(connectStateWs, Math.min(30000, 1000 * (2 ** Math.min(wsRetryCount, 5))));
    };
    wsConn.onerror = () => {
      wsLastError = 'Dashboard WebSocket transport error';
      pushConnectionEvent('Dashboard WebSocket error', wsLastError);
      if (wsConn.readyState < WebSocket.CLOSING) wsConn.close();
    };
  } catch (error) {
    wsConnected = false;
    wsLastError = error.message;
    pushConnectionEvent('Dashboard connection error', error.message);
    setTimeout(connectStateWs, Math.min(30000, 1000 * (2 ** Math.min(wsRetryCount, 5))));
  }
}

initializeUrlState();
load();
connectStateWs();
setInterval(() => { if (!wsConnected) load(); }, 10000);
setInterval(() => {
  updateStaleWatchdog();
  if (!document.getElementById('feed-popover').hidden) renderFeedDiagnostics();
}, 1000);
