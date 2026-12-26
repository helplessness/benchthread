const { test } = require('node:test');
const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const { createTaskNotifications } = require('../task-notifications.cjs');

const value = { id: 'site-task:' + 'a'.repeat(64), title: '任务已完成', body: '查看结果' };
function fixture() {
  const notices = [];
  let clicks = 0;
  class Notice extends EventEmitter {
    static isSupported() { return true; }
    constructor(options) { super(); this.options = options; notices.push(this); }
    show() {}
    close() { this.closed = true; }
  }
  const notifier = createTaskNotifications(Notice);
  return {
    Notice, notices, clicks: () => clicks,
    show: (payload = value) => notifier.show(payload, () => clicks++),
    dismiss: () => notifier.dismiss(value.id),
  };
}

test('delivery waits for native acknowledgement and coalesces outstanding requests', async () => {
  const f = fixture();
  const a = f.show();
  const b = f.show();
  let settled = false;
  a.then(() => { settled = true; });
  await Promise.resolve();
  assert.equal(settled, false);
  assert.equal(f.notices.length, 1);
  f.notices[0].emit('show');
  assert.deepEqual(await Promise.all([a, b]), [true, true]);
  assert.equal(await f.show(), false);
  f.notices[0].emit('click');
  assert.equal(f.clicks(), 1);
});

test('synchronous show error does not poison the next attempt', async () => {
  const f = fixture();
  f.Notice.prototype.show = () => { throw Error('system error'); };
  await assert.rejects(f.show(), /未送达/);
  f.Notice.prototype.show = function() { this.emit('show'); };
  assert.equal(await f.show(), true);
  f.notices[0].emit('click');
  assert.equal(f.clicks(), 0);
  assert.equal(f.notices.length, 2);
});

test('late close and click after failed delivery cannot retire or open its replacement', async () => {
  const f = fixture();
  const first = f.show();
  f.notices[0].emit('failed', {}, 'platform detail');
  await assert.rejects(first, /未送达/);
  const next = f.show();
  f.notices[0].emit('close');
  f.notices[0].emit('click');
  assert.equal(f.clicks(), 0);
  f.notices[1].emit('show');
  assert.equal(await next, true);
  f.dismiss();
  assert.equal(f.notices[1].closed, true);
  f.notices[1].emit('click');
  assert.equal(f.clicks(), 0);
});

test('dismissing a pending banner suppresses stale activation and does not claim success', async () => {
  const f = fixture();
  const task = f.show();
  f.dismiss();
  f.notices[0].emit('show');
  f.notices[0].emit('click');
  assert.equal(await task, false);
  assert.equal(f.clicks(), 0);
  assert.equal(f.notices[0].closed, true);
});

test('lost native acknowledgement releases local receipt for retry without a second live banner', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const f = fixture();
  const local = { ...value, id: 'local-task:' + '2'.repeat(64) };
  const receipt = f.show(local);
  t.mock.timers.tick(12000);
  await assert.rejects(receipt, /未送达/);
  assert.equal(f.notices[0].closed, true);
  const second = f.show(local);
  f.notices[1].emit('show');
  assert.equal(await second, true);
  f.notices[1].emit('close');
  assert.equal(await f.show(local), false);
});

test('unavailable platform signals the in-app fallback without acknowledging delivery', async () => {
  const f = fixture();
  f.Notice.isSupported = () => false;
  await assert.rejects(f.show(), /未送达/);
  assert.equal(f.notices.length, 0);
  f.Notice.isSupported = () => true;
  const retry = f.show();
  f.notices[0].emit('show');
  assert.equal(await retry, true);
});
