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


test('N12 research popup never exposes user text and requires an OS acknowledgement', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const banners = [];
  let clicks = 0;
  class Notice extends EventEmitter {
    static isSupported() { return true; }
    constructor(options) { super(); banners.push(this); this.options = options; }
    show() {}
    close() { this.closed = true; }
  }
  const sender = createTaskNotifications(Notice);
  const send = key => sender.research({id:'research:sha256:'+key.repeat(64), purpose:'digest',
    title:'SENSITIVE',body:'private-path'},()=>clicks++);
  const first = send('a');
  assert.equal(clicks, 0);
  assert.doesNotMatch(JSON.stringify(banners[0].options), /SENSITIVE|private-path/);
  banners[0].emit('show');
  assert.equal(await first,'displayed');
  assert.equal(await send('a'),'suppressed');
  banners[0].emit('click');
  assert.equal(clicks,1);
  const lost = send('b');
  t.mock.timers.tick(12000);
  assert.equal(await lost,'unknown');
  banners[1].emit('click');
  assert.equal(clicks,1);
  const closed = send('c');
  banners[2].emit('close');
  assert.equal(await closed,'unknown');
  const denied = send('d');
  banners[3].emit('failed');
  assert.equal(await denied,'failed');
  Notice.isSupported = () => false;
  assert.equal(await send('e'),'unsupported');
  assert.equal(banners.length,4);
});


test('N12 permission reads cannot prompt and background/foreign frames cannot request access', async () => {
  const {registerResearchNotifications}=require('../task-notifications.cjs');
  for(const [background,focused] of [[true,true],[false,false],[false,true]]) {
    const calls=[], handlers={};
    let showCount=0;
    const receiver={sender:{isDestroyed:()=>false}};
    const validate=e=>{if (e!==receiver) throw Error('foreign');};
    registerResearchNotifications({handle:(k,fn)=>{handlers[k]=fn;}},
      {research:async()=>{showCount++;return 'displayed';}},validate,()=>{},background,{
        canRequest:()=>focused,readAccess:async request=>{calls.push(request);return JSON.stringify({state:'not_determined'});},
      });
    const permission=handlers['desktop:research-notification-access'];
    await assert.rejects(permission({},true), /foreign/);
    assert.equal(await permission(receiver,false),'not_determined');
    assert.equal(await permission(receiver,'yes'),'not_determined');
    assert.equal(await permission(receiver,true),'not_determined');
    assert.deepEqual(calls,[false,false,focused&&!background]);
    assert.equal(await handlers['desktop:research-notice'](receiver,value),'suppressed');
    assert.equal(showCount,0);
    if (!background) assert.equal(calls.at(-1),false);
  }
});


test('N12 a missing macOS authorization result is fail-closed, only an allowed state shows',async()=>{
  const {registerResearchNotifications}=require('../task-notifications.cjs');
  for (const access of ['denied','quiet','unknown','unexpected','broken','allowed','system']) {
    const handlers={};
    let shows=0;
    const readAccess=access==='system' ? undefined : async request=>{
      assert.equal(request,false);
      if (access==='broken') throw Error('bridge unavailable');
      return JSON.stringify({state:access});
    };
    registerResearchNotifications({handle:(k,fn)=>{handlers[k]=fn;}},
      {research:async()=>{shows++;return 'displayed';}},()=>{},()=>{},false,{readAccess});
    const expected=['system','allowed'].includes(access);
    assert.equal(await handlers['desktop:research-notice']({sender:{}},value), expected?'displayed':'suppressed');
    assert.equal(shows,Number(expected));
  }
});
