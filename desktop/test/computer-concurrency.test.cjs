const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { randomBytes } = require('node:crypto');
const { ComputerBroker } = require('../computer.cjs');
const { ComputerDispatch, inputRequest } = require('../computer-dispatch.cjs');
const { TaskCursors, nativePoint } = require('../task-cursors.cjs');
const tick = () => new Promise(resolve => setImmediate(resolve));
const id = () => randomBytes(16).toString('hex');
function gate() {
  let release;
  const promise = new Promise(resolve => { release = resolve; });
  return { promise, release };
}

function fixture(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-dispatch-'));
  const held = gate();
  const calls = [];
  const driver = {
    call: async (tool, args) => {
      if (tool === 'check_permissions') return {
        accessibility: true, screen_recording: true, direct_capture_status: 'not_checked',
        source: { attribution: 'host', embedded: true, host_bundle_id: 'com.tcode.desktop' },
        _driver_identity: { embedded: true, pid: 77, generation: 'fixture', host_bundle_id: 'com.tcode.desktop',
          permission_mode: 'standard', binary_path: '' },
      };
      calls.push([tool, args.pid]);
      if (calls.length === 1) await held.promise;
      return {};
    },
  };
  const broker = new ComputerBroker({ runtimeRoot: root, backgroundOnly: true, driver });
  t.after(() => { held.release(); broker.revoke(); fs.rmSync(root, { recursive: true, force: true }); });
  const send = (task, pid, op = 'scroll') => broker.handle({
    type: 'request', request_id: id(), action_id: id(), operation: op,
    broker_session_id: broker.brokerSessionId, driver_generation: broker.generation, control_epoch: broker.epoch,
    payload: { task_id: task, delivery_mode: 'background', app: { bundle_id: 'fixture.' + pid, pid, process_start_identity: 'test-' + pid },
      window: { window_id: pid + 100 }, ...(op === 'scroll' ? { delta_y: 3 } : { text: 'x' }) },
  }, { id: task });
  async function approve(task) {
    await tick();
    const prompt = broker.publicState().pending_approval;
    assert.equal(prompt?.task_id, task);
    broker.grantPending(prompt);
    await tick();
  }
  return { broker, calls, send, approve, held };
}

test('two prompts stay separate and two app processes enter the driver together', async t => {
  const { broker, calls, send, approve, held } = fixture(t);
  const a = send('a', 1), b = send('b', 2);
  await approve('a');
  assert.deepEqual(calls, [['scroll', 1]]);
  assert.equal(broker.publicState().status, 'waiting_for_approval');
  await approve('b');
  assert.deepEqual(calls, [['scroll', 1], ['scroll', 2]]);
  assert.equal((await b).status, 'completed_known');
  held.release();
  assert.equal((await a).status, 'completed_known');
  assert.equal(broker.dispatch.running.size, 0);
});

test('same-process pointers share admission but cannot interleave native gestures', async t => {
  const { broker, calls, send, approve, held } = fixture(t);
  const a = send('a', 1), b = send('b', 1);
  await approve('a');
  await approve('b');
  assert.equal(broker.dispatch.running.size, 2);
  assert.equal(calls.length, 1);
  held.release();
  assert.deepEqual((await Promise.all([a, b])).map(r => r.status), ['completed_known', 'completed_known']);
  assert.equal(calls.length, 2);
});

test('a pending keyboard request blocks younger pointer jobs until it releases', async t => {
  const { calls, send, approve, held } = fixture(t);
  const a = send('a', 1), b = send('b', 2, 'type_text'), c = send('c', 3);
  for (const task of ['a', 'b', 'c']) await approve(task);
  assert.deepEqual(calls, [['scroll', 1]]);
  held.release();
  await Promise.all([a, b, c]);
  assert.deepEqual(calls, [['scroll', 1], ['type_text', 2], ['scroll', 3]]);
});

test('foreign input invalidates just the matching window and drops queued gestures on disconnect', async t => {
  const { broker, calls, send, approve, held } = fixture(t);
  broker.captures.set('same', { pid: 1, window: '101', task_id: 'b' });
  broker.observations.set('other', { pid: 1, window: '102', task_id: 'b' });
  broker.observations.set('same', { pid: 1, window: '101', task_id: 'b' });
  const a = send('a', 1), b = send('b', 1), c = send('c', 2);
  await approve('a');
  await approve('b');
  assert.equal(broker.captures.get('same').consumed, true);
  assert.deepEqual([...broker.observations.keys()], ['other']);
  broker.cancelOwner('b');
  broker.cancelOwner('c');
  assert.equal((await b).error_code, 'caller_disconnected');
  assert.equal((await c).error_code, 'caller_disconnected');
  held.release();
  await a;
  assert.deepEqual(calls, [['scroll', 1]]);
});

test('a user switching to the waiting target blocks the next background gesture', async t => {
  const { broker, calls, send, approve, held } = fixture(t);
  const a = send('a', 1), b = send('b', 1);
  await approve('a');
  await approve('b');
  broker.runningProcess = pid => ({ pid, active: true });
  held.release();
  await a;
  assert.equal((await b).error_code, 'background_unavailable');
  assert.equal(calls.length, 1);
});

test('global fallback, indexed controls and same task cannot race', async () => {
  const payload = { task_id: 'one', app: { pid: 1, process_start_identity: 'id' },
    window: { window_id: 2 }, delivery_mode: 'background' };
  for (const op of ['type_text', 'press_key', 'set_value', 'open_menu', 'activate_app']) {
    assert.equal(inputRequest(op, payload).pid, null);
  }
  for (const changes of [{ window: null }, { app: { pid: 2 } }, { delivery_mode: 'foreground' }]) {
    assert.equal(inputRequest('scroll', { ...payload, ...changes }).pid, null);
  }
  assert.equal(inputRequest('scroll', { ...payload, element_id: 'token' }).pointer, false);
  const queue = new ComputerDispatch();
  const a = await queue.acquire(inputRequest('scroll', payload));
  const b = queue.acquire({ task: 'one', pid: 2, pointer: true });
  assert.equal(queue.waiting.length, 1);
  queue.cancel(item => item.pid === 2, 'task_ended');
  assert.equal((await b).cancelled, 'task_ended');
  a.release();
});

test('revocation settles both prompts and never delivers queued work', async t => {
  const {broker, send, calls} = fixture(t);
  const pending = [send('one',1), send('two',2), send('three',3)];
  await tick();
  const current = broker.publicState().pending_approval;
  assert.equal(broker.approvalQueue.length, 2);
  broker.revoke('emergency_stop');
  const results = await Promise.all(pending);
  assert.ok(results.every(r => !r.executed && r.error_code === 'control_revoked'));
  assert.equal(broker.pendingApproval, null);
  assert.equal(broker.approvalQueue.length, 0);
  assert.throws(() => broker.grantPending(current));
  assert.deepEqual(calls, []);
});

test('an earlier waiting exclusive action takes precedence, with four active slots at most', async () => {
  const queue = new ComputerDispatch();
  const request = pid => ({task:'task-'+pid, pid, pointer:true});
  const first = await Promise.all([1,2,3,4].map(pid => queue.acquire(request(pid))));
  const exclusive = queue.acquire({task:'keys', pid:null, pointer:false});
  const later = queue.acquire(request(5));
  assert.equal(queue.running.size, 4);
  first.slice(0,3).forEach(lease => lease.release());
  assert.equal(queue.running.size, 1);
  assert.equal(queue.waiting.length, 2);
  first[3].release();
  const keys = await exclusive;
  assert.equal(queue.running.size, 1);
  assert.equal(queue.waiting.length, 1);
  keys.release();
  (await later).release();
  assert.equal(queue.running.size, 0);
});

test('independent cursor reservations survive slow pages, obscured points and per-task cleanup', () => {
  const calls = [];
  const cursors = new TaskCursors((...args) => calls.push(args));
  const a = {}, b = {}, target = {pid:42,windowId:81};
  cursors.reserve(a);
  cursors.reserve(b);
  cursors.move(b, target, {x:0.8,y:0.5});
  cursors.move(a, target, {x:0.1,y:0.3});
  const tips = cursors.visible(42,81);
  assert.deepEqual(tips.map(t => t.number), [1,2]);
  assert.notEqual(tips[0].color, tips[1].color);
  assert.deepEqual(cursors.visible(42,82), []);
  assert.deepEqual(cursors.visible(43,81), []);
  cursors.remove(a);
  assert.deepEqual(calls.at(-1), [1]);
  assert.deepEqual(cursors.visible(42,81), [tips[1]]);
  cursors.move(b, null, {x:0.4,y:0.6});
  assert.deepEqual(calls.at(-1), [2]);
  assert.deepEqual(cursors.visible(42,81), []);
  cursors.move(b, target, {x:0.5,y:0.5});
  assert.equal(calls.at(-1)[0], 2);
  cursors.move(b, target, {x:NaN,y:0.5});
  assert.deepEqual(cursors.visible(42,81), []);
  cursors.remove(b);
  assert.equal(cursors.slots.size, 0);
});

test('cursor geometry follows the observed control, never the live user pointer', () => {
  const view = {bounds:{x:-180,y:20,width:300,height:200},
    controls:[{token:'tab',frame:{x:-140,y:100,width:40,height:40}}]};
  assert.deepEqual(nativePoint('click_element', {element_id:'tab'}, view), {x:0.2,y:0.5});
  assert.deepEqual(nativePoint('click_at', {x:150,y:150}, null,
    {delivered_width:300,delivered_height:200}), {x:0.5,y:0.75});
  assert.equal(nativePoint('click_element', {element_id:'missing'}, view), null);
  assert.equal(nativePoint('type_text', {}, null), null);
  assert.equal(nativePoint('scroll', {}, null).scroll, true);
});
