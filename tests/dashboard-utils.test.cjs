const assert = require('node:assert/strict');
const test = require('node:test');
const { numberOrDash, tradeMetric, runButtonGuard } = require('../src/delta_bot/api/static/dashboard-utils.js');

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
