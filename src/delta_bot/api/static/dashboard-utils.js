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

  const api = { numberOrDash, tradeMetric, runButtonGuard };
  root.DeltaDashboardUtils = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof globalThis !== 'undefined' ? globalThis : this);
