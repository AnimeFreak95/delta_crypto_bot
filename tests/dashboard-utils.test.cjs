const assert = require('node:assert/strict');
const test = require('node:test');
const {
  numberOrDash,
  tradeMetric,
  formatPrice,
  targetProfit,
  runButtonGuard,
} = require('../src/delta_bot/api/static/dashboard-utils.js');

test('numeric formatters render absent and non-finite values as a dash and normalize negative zero', () => {
  assert.equal(numberOrDash(null), '—');
  assert.equal(numberOrDash(undefined), '—');
  assert.equal(numberOrDash(Number.NaN), '—');
  assert.equal(numberOrDash(Number.POSITIVE_INFINITY), '—');
  assert.equal(numberOrDash(-0.001), '0.00');
  assert.equal(tradeMetric(50, 0, '%'), '—');
  assert.equal(tradeMetric(null, 2, 'R'), '—');
  assert.equal(tradeMetric(50, 2, '%', 1), '50.0%');
});

test('price formatter trims redundant decimals without losing meaningful precision', () => {
  assert.equal(formatPrice(0.30237000), '0.30237');
  assert.equal(formatPrice('0.00001230'), '0.0000123');
  assert.equal(formatPrice(null), '—');
  assert.equal(formatPrice(Number.NaN), '—');
});

test('target profit estimates long and short PnL and margin return; missing inputs degrade to dashes', () => {
  const long = targetProfit({
    side: 'long',
    entry_price: 100,
    contracts: 2,
    contract_value: 0.5,
    margin_used_usd: 10,
  }, 110);
  assert.deepEqual(long, { pnl: 10, returnPct: 100 });

  const short = targetProfit({
    side: 'short',
    entry_price: 100,
    contracts: 2,
    contract_value: 0.5,
    margin_used_usd: 10,
  }, 90);
  assert.deepEqual(short, { pnl: 10, returnPct: 100 });
  assert.equal(targetProfit({ side: 'long', entry_price: 100 }, 110), null);
  assert.deepEqual(targetProfit({
    side: 'long', entry_price: 100, contracts: 1, contract_value: 1,
  }, 110), { pnl: 10, returnPct: null });
});

test('target profit includes realized partial profit and uses initial margin when available', () => {
  const estimate = targetProfit({
    side: 'long',
    entry_price: 100,
    contracts: 1,
    initial_contracts: 2,
    contract_value: 1,
    leverage: 10,
    margin_used_usd: 10,
    realized_partial_pnl_usd: 5,
  }, 110);
  assert.deepEqual(estimate, { pnl: 15, returnPct: 75 });
});

test('button guard prevents duplicate actions and restores controls after acknowledgement', async () => {
  const button = {
    dataset: {},
    disabled: false,
    innerHTML: 'Scan',
    textContent: 'Scan',
  };
  let acknowledge;
  const first = runButtonGuard(button, () => new Promise(resolve => { acknowledge = resolve; }), 'Scanning…');
  assert.equal(button.disabled, true);
  assert.equal(button.textContent, 'Scanning…');
  assert.equal(await runButtonGuard(button, async () => assert.fail('duplicate action ran')), false);
  acknowledge();
  assert.equal(await first, true);
  assert.equal(button.disabled, false);
  assert.equal(button.innerHTML, 'Scan');
  assert.equal(button.dataset.inFlight, undefined);
});

test('button guard restores the original state when an action fails', async () => {
  const button = { dataset: {}, disabled: true, innerHTML: 'Pause', textContent: 'Pause' };
  await assert.rejects(runButtonGuard(button, async () => { throw new Error('request failed'); }), /request failed/);
  assert.equal(button.disabled, true);
  assert.equal(button.innerHTML, 'Pause');
});
