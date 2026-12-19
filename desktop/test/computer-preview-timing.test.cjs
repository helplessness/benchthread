const test = require('node:test');
const assert = require('node:assert/strict');
const { motionClock } = require('../computer-preview.cjs');

test('an action can use a frame captured after dispatch but before its receipt', async () => {
  let time = 1000;
  const clock = motionClock(() => time);
  const stream = clock.reset();
  const wait = clock.watch(() => true);
  time += 25;
  clock.record(stream, time - 4);
  time += 270;
  assert.equal(await wait(), 'changed');
});

test('stale, delayed and invalid notifications do not restart the feedback budget', async () => {
  let time = 500;
  const clock = motionClock(() => time);
  const stream = clock.reset();
  const wait = clock.watch(() => true);
  time += 300;
  for (const at of [499, 500, 805, NaN, Infinity, '800']) clock.record(stream, at);
  clock.record(stream - 1, time);
  assert.equal(await wait(), 'timeout');
});

test('restarting a preview invalidates the old stream and any pending waits', async () => {
  let time = 1;
  const clock = motionClock(() => time);
  assert.equal(clock.watch(() => true), null);
  const first = clock.reset();
  const wait = clock.watch(() => true)();
  const next = clock.reset();
  assert.equal(await wait, 'unavailable');
  const stale = clock.watch(() => true);
  time += 500;
  clock.record(first, time);
  assert.equal(await stale(), 'timeout');
  const revoked = clock.watch(() => false);
  clock.record(next, ++time);
  assert.equal(await revoked(), 'unavailable');
});
