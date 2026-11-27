(function (root) {
  function numberOrDash(value, suffix = '', decimals = 2) {
    if (value === null || value === undefined || value === '') return '—';
    const number = Number(value);
    if (!Number.isFinite(number)) return '—';
    const normalized = Object.is(Number(number.toFixed(decimals)), -0) ? 0 : number;
    return `${normalized.toFixed(decimals)}${suffix}`;
  }

  function tradeMetric(value, tradeCount, suffix = '', decimals = 2) {
    if (!Number.isFinite(Number(tradeCount)) || Number(tradeCount) === 0) return '—';
    return numberOrDash(value, suffix, decimals);
  }

  function formatPrice(value) {
    if (value === null || value === undefined || value === '') return '—';
    const number = Number(value);
    if (!Number.isFinite(number)) return '—';
    const [integer, fraction = ''] = number.toFixed(8).split('.');
    const trimmedFraction = fraction.replace(/0+$/, '');
    return trimmedFraction ? `${integer}.${trimmedFraction}` : integer;
  }

  function targetProfit(position, targetPrice) {
    if (!position || targetPrice === null || targetPrice === undefined || targetPrice === '' ||
        position.entry_price === null || position.entry_price === undefined || position.entry_price === '' ||
        position.contracts === null || position.contracts === undefined || position.contracts === '' ||
        position.contract_value === null || position.contract_value === undefined || position.contract_value === '') return null;
    const entry = Number(position.entry_price);
    const target = Number(targetPrice);
    const contracts = Number(position.contracts);
    const contractValue = Number(position.contract_value);
    const side = String(position.side || '').toLowerCase();
    if (![entry, target, contracts, contractValue].every(Number.isFinite) ||
        contracts <= 0 || contractValue <= 0 || !['long', 'short'].includes(side)) return null;
    const direction = side === 'long' ? 1 : -1;
    const realizedPartialPnl = Number(position.realized_partial_pnl_usd ?? 0);
    const pnl = realizedPartialPnl + (target - entry) * contracts * contractValue * direction;
    if (!Number.isFinite(pnl)) return null;
    const initialContracts = Number(position.initial_contracts);
    const leverage = Number(position.leverage);
    const initialMargin = Number.isFinite(initialContracts) && initialContracts > 0 &&
      Number.isFinite(leverage) && leverage > 0
      ? (entry * initialContracts * contractValue) / leverage
      : Number(position.margin_used_usd);
    const margin = initialMargin;
    return {
      pnl,
      returnPct: Number.isFinite(margin) && margin > 0 ? (pnl / margin) * 100 : null,
    };
  }

  async function runButtonGuard(buttons, action, busyLabel = 'Working…') {
    const list = (Array.isArray(buttons) ? buttons : [buttons]).filter(Boolean);
    if (list.some(button => button.dataset.inFlight === 'true')) return false;
    const previous = list.map(button => ({
      button,
      disabled: button.disabled,
      html: button.innerHTML,
      text: button.textContent,
    }));
    list.forEach(button => {
      button.dataset.inFlight = 'true';
      button.disabled = true;
      button.textContent = busyLabel;
    });
    try {
      await action();
      return true;
    } finally {
      previous.forEach(({ button, disabled, html }) => {
        delete button.dataset.inFlight;
        button.disabled = disabled;
        button.innerHTML = html;
      });
    }
  }

  const api = { numberOrDash, tradeMetric, formatPrice, targetProfit, runButtonGuard };
  root.DeltaDashboardUtils = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof globalThis !== 'undefined' ? globalThis : this);
