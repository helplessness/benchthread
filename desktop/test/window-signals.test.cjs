const test = require('node:test');
const assert = require('node:assert/strict');
const {WindowSignals} = require('../window-signals.cjs');

function host(t) {
  let handle = 0;
  const rows = new Map();
  const pool = new WindowSignals((...args) => {
    if (args.length === 3) {
      rows.set(++handle,{frames:0, changes:0});
      return handle;
    }
    if (args.length === 1) { rows.delete(args[0]); return; }
    return JSON.stringify(rows.get(args[0]));
  });
  t.after(() => pool.release());
  const bind = (task, windowId, extra) => pool.bind({task, ref:'w'+windowId, windowId,
    app:{pid:100, process_start_identity:'mac:1:2'}, expiry:Date.now()+5000, valid:()=>true,...extra});
  return {pool, rows, bind};
}

test('windows in one process have independent feeds, shared readers do not share authority', t => {
  const {pool,rows,bind} = host(t);
  const a = bind('one',1), b = bind('two',1), c = bind('one',2);
  assert.equal(rows.size,2);
  rows.get(1).ax = true;
  assert.equal(pool.status(a),'changed');
  assert.equal(pool.status(c),'idle');
  pool.release('one','w1');
  assert.equal(pool.status(a),'revoked');
  assert.equal(pool.status(b),'changed');
  pool.release('two');
  assert.equal(rows.size,1);
  assert.equal(pool.status(c),'idle');
  pool.release();
  assert.equal(pool.timer,null);
  assert.equal(rows.size,0);
});

test('camera noise, a repeating region, layout changes and real movement are distinguished', t => {
  const {pool,bind,rows} = host(t);
  const a = bind('reader',1);
  const row = rows.get(1);
  Object.assign(row,{frames:1,changes:1,pixels:3,rect:[0,0,.05,.02]});
  assert.equal(pool.status(a), 'motion');
  Object.assign(row,{frames:2,changes:2,pixels:960,rect:[0,.2,.45,.7]});
  assert.equal(pool.status(a), 'changed');
  const b = bind('reader',1);
  assert.equal(pool.status(a),'revoked');
  Object.assign(row,{frames:3,changes:3,pixels:412,rect:[0,.2,.35,.6]});
  assert.equal(pool.status(b),'motion');
  row.structural = true;
  assert.equal(pool.status(b),'layout');
});

test('pre-input animation cannot mask a control, progress change, AX event or a new region', t => {
  const {pool,rows,bind} = host(t);
  const a = bind('plan',1);
  const row = rows.get(1), rect = [.1,.1,.2,.25];
  const sample = box => {
    Object.assign(row,{frames:row.frames+1,changes:row.changes+1,pixels:510,rect:box});
    pool.poll(a.owner.feed);
  };
  sample(rect); sample(rect);
  const mark = pool.mark(a.owner);
  const busy = bind('wait',1,{busy:[rect]});
  for (let i=0; i<55; i++) sample(rect);
  assert.equal(a.owner.feed.history.length,20);
  assert.equal(mark.damage.length,1);
  assert.equal(pool.status(mark),'idle');
  assert.equal(pool.status(mark,true,rect),'changed');
  assert.equal(pool.status(busy),'changed');
  sample([.4,.4,.8,.8]);
  for (let i=0; i<55; i++) sample(rect);
  assert.equal(pool.status(mark),'changed');
  const b = pool.mark(a.owner);
  row.ax=true;
  assert.equal(pool.status(b),'changed');
  row.ax=false;
  row.structural=true;
  assert.equal(pool.status(mark),'revoked'); // superseded pre-dispatch mark
  assert.equal(pool.status(b),'layout');
  row.structural=false;
  assert.equal(pool.status(b),'layout'); // even after the menu disappears
  assert.equal(pool.status(a),'layout'); // the original observation stays fenced too
});

test('late screen frames never wake writes and a fresh unchanged frame only wakes settle', async t => {
  const {pool,rows,bind} = host(t);
  const a = bind('plan',1), row = rows.get(1);
  Object.assign(row,{video:true,frameMs:98,changeMs:0,hostMs:100,frames:1});
  pool.poll(a.owner.feed);
  const mark=pool.mark(a.owner);
  Object.assign(row,{frameMs:99,changeMs:99,hostMs:108,changes:1,frames:2,pixels:880});
  assert.equal(pool.status(mark),'idle');
  Object.assign(row,{frameMs:110,hostMs:111,frames:3});
  assert.equal(await pool.wait(mark,15,'condition'),'timeout');
  mark.at-=100;
  assert.equal(await pool.wait(mark,50,'settle'),'fresh');
  assert.equal(await pool.wait(mark,15,'plan'),'timeout');
  Object.assign(row,{frameMs:115,hostMs:116,changeMs:115,frames:4,changes:2});
  assert.equal(pool.status(mark),'changed');
  Object.assign(row,{frameMs:101});
  assert.equal(pool.status(mark),'revoked');
});

test('bounded subscriptions, cooperative cancellation, lease invalidation and native failure', async t => {
  const {pool,bind,rows} = host(t);
  assert.equal(bind('expired',1,{expiry:Date.now()}),undefined);
  let valid = true;
  const a = bind('reader',1,{valid:()=>valid});
  for (let i=2;i<9;i++) assert.ok(bind('reader',i));
  assert.equal(bind('reader',9),undefined);
  const controller = new AbortController();
  const pending = pool.wait(a,5000,'condition',controller.signal);
  controller.abort();
  assert.equal(await pending,'revoked');
  assert.equal(a.owner.feed.waiters.size,0);
  const p = pool.wait(a,5000,'plan');
  valid = false;
  assert.equal(pool.status(a),'revoked');
  assert.equal(await p,'revoked');
  const b = bind('test',9);
  rows.set(9,null);
  assert.equal(pool.status(b),'revoked');
  assert.equal(await pool.wait(bind('test',5),10,'condition'),'timeout');
});

test('settle starts before dispatch, coalesces small changes, and never waits for an idle animation forever', async t => {
  const {pool,bind,rows} = host(t);
  bind('task',1);
  const wait = pool.beforeInput('task','w1');
  const moving = setInterval(()=>{ rows.get(1).changes++; },20);
  t.after(()=>clearInterval(moving));
  const start = performance.now();
  assert.equal(await wait(),'motion');
  assert.ok(performance.now()-start < 800);
});
