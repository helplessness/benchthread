const { test } = require('node:test');
const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const { addresses, mobileControls } = require('../mobile-access.cjs');

const makeInterface = (address, family = 'IPv4', internal = false) => ({ address, family, internal });
const address = '192.168.9.21';
const selection = { session: 'existing', workspace: 'notes', generation: 4, created: 152 };
const start = { action: 'start', address, hostname: '', port: 18443, dedicated: true, selection };

function fixture() {
  const events = new EventEmitter();
  const net = { en0: [makeInterface(address)] };
  const state = { locked: false, valid: true, ready: false, paths: ['test.crt', 'test.key'] };
  const requests = [], dialogs = [];
  const validate = () => { if (!state.valid) throw new Error('changed account'); };
  const request = async (route, method, body) => {
    validate();
    assert.equal(route, '/api/desktop/mobile');
    assert.equal(method, 'POST');
    requests.push(body);
    if (body.action === 'start') state.ready = true;
    if (body.action === 'stop') state.ready = false;
    return { enabled: state.ready };
  };
  request.check = validate;
  const invoke = mobileControls({
    requests: async () => request,
    powerMonitor: events, interfaces: () => net, unlocked: () => !state.locked,
    choose: async (...args) => {
      dialogs.push(args);
      state.duringPicker?.();
      return state.paths.shift();
    },
  });
  return { events, requests, dialogs, state, net, act: arg => invoke(arg, validate) };
}

test('only non-internal private IPv4 interfaces are offered', () => {
  assert.deepEqual(addresses({
    a: [makeInterface('127.0.0.1'), makeInterface('192.0.2.3'), makeInterface(address),
        makeInterface('10.20.0.1','IPv4',true), makeInterface('10.20.0.1','IPv6')],
    b: [makeInterface(address), makeInterface('172.31.9.9'), makeInterface('172.32.9.9')],
  }), [address, '172.31.9.9']);
});

test('startup, power signals and invalid requests never open a listener or picker', async () => {
  const { events, requests, dialogs, act } = fixture();
  events.emit('suspend'); events.emit('resume');
  for (const body of [{ action:'power' }, { action:'command' }, { ...start, port:443 },
    { ...start, address: '0.0.0.0' }, { ...start, address:'192.168.9.22' },
    { ...start, dedicated:false }, { ...start, selection:null }]) await assert.rejects(act(body));
  assert.deepEqual(dialogs, []); assert.deepEqual(requests, []);
  assert.equal((await act({ action:'status', unlocked:true })).enabled, false);
});

test('an active phone may keep its own Cloudflare deployment, but cannot change issuer', async () => {
  const original = 'https://directory.test.workers.dev';
  const state = { enabled:true, routeMode:'cloudflare', directory:original, devices:[{id:'phone'}], configRevision:7 };
  const calls = [];
  const request = async (_path, _verb, data) => {
    calls.push(data);
    return state;
  };
  request.check = () => {};
  const act = mobileControls({
    powerMonitor:new EventEmitter(), unlocked:()=>true, interfaces:()=>({}), requests:async()=>request,
    deployment:{ start:async (_data,{current,apply}) => {
      assert.equal(current,original);
      return apply({action:'route-check'});
    } },
  });
  const update = () => act({action:'route-deploy', channel:'quick',method:'login'},()=>{});
  assert.deepEqual((await update()).devices,state.devices);
  assert.deepEqual(calls.map(c => c.action), ['status','route-check']);
  assert.equal(calls[1].configRevision,7);
  state.routeMode = 'existing';
  await assert.rejects(update(),/解绑/);
  assert.deepEqual(calls.map(c => c.action), ['status','route-check','status']);
});

test('managed test enrollment is native, revision-bound and accepts no location or secrets', async () => {
  const { act, state, requests, dialogs } = fixture();
  const base = {action:'official-request', channel:'quick', configRevision:4};
  for (const extra of [{channel:'lan'}, {channel:undefined}, {configRevision:-1}, {configRevision:1.5},
      {url:'https://wrong.test'}, {token:'wrong'}, {credential:'wrong'}, {unlocked:true},
      {command:'anything'}, {action:'official-export'}])
    await assert.rejects(act({...base,...extra}));
  state.locked = true;
  await assert.rejects(act(base), /解锁/);
  state.locked = false;
  assert.deepEqual(requests, []);
  for (const name of ['request','activate','refresh','rotate','release']) {
    const msg = {...base,action:'official-' + name};
    await act(msg);
    assert.deepEqual(requests.at(-1), {...msg,unlocked:true});
  }
  assert.deepEqual(dialogs, []);
});

test('a pending managed binding prevents even the first step of Worker deployment', async () => {
  let started = false;
  const request = Object.assign(async () => ({routeMode:'official',enabled:false}), {check() {}});
  const act = mobileControls({requests:async () => request, unlocked:() => true,
    powerMonitor:new EventEmitter(), deployment:{start:async () => { started = true; }}});
  await assert.rejects(act({action:'route-deploy',channel:'quick',method:'login'},()=>{}), /解绑/);
  assert.equal(started,false);
});

test('native choices and the selected scope are the only allowed inputs', async () => {
  const { act, requests, dialogs } = fixture();
  const result = await act({ ...start, chain:'untrusted', key:'untrusted',
    selection: { ...selection, title:'sensitive', desktop:true }, token:'not-for-backend', restore:['two','one'] });
  assert.equal(dialogs.length, 2);
  assert.deepEqual(result, { enabled:true, addresses:[address] });
  assert.deepEqual(requests[0], { action:'start', address, hostname:'', port:18443, chain:'test.crt', key:'test.key',
    selection, unlocked:true, restore:['one','two'] });
  await act({action:'decide', id:'pending', approve:'true'});
  assert.equal(requests[1].approve, false);
});

test('a phone grant must match the selected scope, without enabling native tools', async () => {
  const { act, requests, dialogs } = fixture();
  await assert.rejects(act({ ...start, access: 'admin' }), /手机权限/);
  assert.equal(dialogs.length, 0);
  await act({ ...start, access: 'continue', tools: ['execute'] });
  await act({ action: 'decide', id: 'pending', approve: true, access: 'continue' });
  await act({ action: 'invite', selection, access: 'chat' });
  await act({ action: 'invite', selection, access: 'view' });
  await assert.rejects(act({ action: 'decide', id: 'pending', approve: true, access: true }), /手机权限/);
  assert.deepEqual(requests.map(r => r.access), ['continue', 'continue', 'chat', 'view']);
  assert.ok(requests.every(r => !Object.hasOwn(r, 'tools')));
  assert.equal(requests[1].approve, true);
});

test('locked settings do not ask for conversations or disclose a previous pairing', async () => {
  const { events, act, requests } = fixture();
  events.emit('lock-screen');
  assert.deepEqual(await act({ action:'choices' }), { locked:true });
  assert.deepEqual(await act({ action:'status' }), { locked:true });
  assert.equal(requests.length, 0);
  events.emit('unlock-screen');
  assert.equal((await act({ action:'choices' })).enabled, false);
  assert.equal(requests.length, 1);
});

test('cancel, lock, change of login or loss of network while choosing prevents activation', async () => {
  for (const reason of ['cancel','account','lock','network']) {
    const { state, net, act, requests } = fixture();
    if (reason === 'cancel') state.paths = ['test.crt',null];
    if (reason === 'account') state.duringPicker = () => { state.valid = false; };
    if (reason === 'lock') state.duringPicker = () => { state.locked = true; };
    if (reason === 'network') state.duringPicker = () => { net.en0 = []; };
    if (['account','network'].includes(reason)) await assert.rejects(act(start));
    else assert.deepEqual(await act(start), {cancelled:true});
    assert.deepEqual(requests, []);
  }
});

test('power events freeze pairing; existing device reads suspend only during sleep and user switches', async () => {
  const { events, requests, act } = fixture();
  await act(start);
  events.emit('lock-screen');
  await assert.rejects(act({ action:'invite', selection }), /解锁/);
  events.emit('suspend'); events.emit('resume'); events.emit('unlock-screen');
  events.emit('user-did-resign-active');
  await assert.rejects(act({action:'decide', id:'pending', approve:true}));
  events.emit('user-did-become-active');
  await act({action:'remove', id:'old-device'});
  await act({action:'stop'});
  events.emit('lock-screen');
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(requests.filter(r => r.action === 'power').map(({unlocked,suspended}) => [unlocked,suspended]),
    [[false,false], [false,true], [false,false], [true,false], [false,true], [true,false]]);
  assert.equal(requests.at(-1).action, 'stop');
});

const quick = { action: 'start', channel: 'quick', selection, consent: true, access: 'chat' };

test('remote requires consent, never presents a picker and drops connector overrides', async () => {
  const { act, requests, dialogs, events } = fixture();
  for (const bad of [{ consent: 1 }, { selection: null }, { channel: 'external' }, { access: 'shell' }]) {
    await assert.rejects(act({ ...quick, ...bad }));
  }
  assert.deepEqual(requests, []);
  await act({ ...start, ...quick, restore: ['lan'], origin: 'untrusted', program: 'custom', key: 'secret' });
  await act({ action: 'invite', channel: 'quick', selection, access: 'view' });
  await act({ action: 'remove', channel: 'quick', id: 'device' });
  assert.deepEqual(requests[0], { ...quick, unlocked: true });
  assert.ok(requests.every(r => r.channel === 'quick'));
  assert.deepEqual(dialogs, []);
  events.emit('lock-screen');
  await assert.rejects(act(quick), /解锁/);
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(requests.at(-1), { action: 'power', unlocked: false, suspended: false });
});

test('cancel wins while native user verification or an earlier quick POST is delayed', async () => {
  for (const phase of ['identity', 'post']) {
    const calls = [], wait = Promise.withResolvers(), started = Promise.withResolvers();
    const invoke = mobileControls({
      powerMonitor: new EventEmitter(), unlocked: () => true, interfaces: () => ({}),
      requests: async auth => {
        if (auth && phase === 'identity') { started.resolve(); await wait.promise; }
        return async (_, __, body) => {
          if (body.action === 'start') { started.resolve(); await wait.promise; }
          calls.push(body.action);
          return { enabled: body.action === 'start' };
        };
      },
    });
    const pending = invoke(quick, () => {});
    await started.promise;
    await invoke({ channel: 'quick', action: 'stop' }, () => {});
    wait.resolve();
    assert.deepEqual(await pending, { cancelled: true });
    assert.deepEqual(calls, phase === 'identity' ? ['stop'] : ['stop', 'start', 'stop']);
  }
});

test('stopping one mode keeps screen lock events for the other', async () => {
  const { act, requests, events } = fixture();
  await act(start);
  await act(quick);
  await act({ action: 'stop', channel: 'quick' });
  events.emit('suspend');
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(requests.at(-1), { action: 'power', unlocked: false, suspended: true });
});


test('phone deletion and remembering are independent and never inherited by an earlier grant', async () => {
  const { act, requests } = fixture();
  const options = { scope: 'workspace', approvals: false, computer: false, screen: false };
  const grant = { action: 'decide', channel: 'quick', id: 'invited', approve: true, access: 'agent', options };
  await act(grant);
  assert.equal(requests.at(-1).remember, undefined);
  assert.equal(requests.at(-1).options.delete_sessions, undefined);
  const edit = { ...options, delete_sessions: true };
  await act({ ...grant, options: edit, remember: true });
  assert.equal(requests.at(-1).remember, true);
  assert.deepEqual(requests.at(-1).options, edit);
  for (const access of ['view', 'chat', 'continue']) {
    await assert.rejects(act({ ...grant, options: edit, access }), /权限/);
  }
  await assert.rejects(act({ ...grant, options: { ...edit, delete_sessions: 'true' } }), /权限/);
  await act({ action: 'restore-apps', channel: 'quick', approve: true, options: edit, remember: true });
  assert.deepEqual(requests.at(-1), { action: 'restore-apps', channel: 'quick', unlocked: true });
});

test('agent access is explicit and sleep prevention ends with the grant, never keeps the display on', async () => {
  const events = new EventEmitter(), blocked = [], calls = [];
  let enabled = true, keepAwake = false;
  const act = mobileControls({
    powerMonitor: events, unlocked: () => true,
    powerSaveBlocker: {
      start: kind => { assert.equal(kind, 'prevent-app-suspension'); blocked.push(22); return 22; },
      stop: id => assert.equal(blocked.pop(), id),
    },
    requests: async () => async (_, __, body) => {
      calls.push(body);
      if (body.action === 'stop') enabled = false;
      if (body.action === 'awake') keepAwake = body.enabled;
      return {enabled, devices: enabled ? [{}] : [], keepAwake};
    },
  });
  const options = {scope:'workspace', computer:true, screen:true, approvals:false};
  const send = payload => act(payload, () => {});
  await assert.rejects(send({action:'invite', selection, access:'chat', options}));
  await send({action:'invite', selection, access:'agent', options});
  assert.deepEqual(calls[0].options, options);
  assert.deepEqual(blocked, []);
  await send({action:'awake', enabled:true});
  assert.deepEqual(blocked, [22]);
  events.emit('suspend');
  assert.deepEqual(blocked, []);
  events.emit('resume');
  await send({action:'awake', enabled:true});
  await send({action:'stop'});
  assert.deepEqual(blocked, []);
});


test('delayed external DNS keeps one connector and mints an invite only after verification', async () => {
  const history = [];
  const request = async (_route, _method, body) => {
    history.push(body);
    if (body.action === 'start') return {enabled:false, progress:{phase:'connect', percent:0}};
    if (body.action === 'status') return {enabled:true};
    if (body.action === 'invite') return {enabled:true, invitation:'verified'};
    assert.fail(body.action);
  };
  request.check = () => {};
  const invoke = mobileControls({requests:async () => request, powerMonitor:new EventEmitter(),
    unlocked:() => true, interfaces:() => ({})});
  const result = await invoke(quick, () => {});
  assert.equal(result.invitation, 'verified');
  assert.deepEqual(history.map(body => body.action), ['start','status','invite']);
  assert.deepEqual(history[2], {action:'invite', access:'chat', channel:'quick', selection, unlocked:true});
});
