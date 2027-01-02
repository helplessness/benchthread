const assert = require('node:assert/strict');
const { test } = require('node:test');
const { createHash } = require('node:crypto');
const { PassThrough, Duplex } = require('node:stream');
const { once } = require('node:events');
const { relay } = require('../site-inference.cjs');
const { connect } = require('../inference-channel.cjs');

const rid = '0'.repeat(32);
const digest = value => 'sha256:' + createHash('sha256').update(value).digest('hex');
const model = { id: 'lab/equal', version: digest('version'), name: 'equal', recipient: 'lab',
  purpose: 'chat', inputs: ['text'], tools: true, streaming: true };
const body = JSON.stringify({ inference_id: rid, purpose: 'chat', profile: 'jcs-v1',
  version: model.version, model: model.id, messages: [{ role: 'user', content: 'private text' }] });

function fixture() {
  const init = id => [id, {
    id, origin: 'https://' + id + '.test', instance: 'instance-' + id, device: 'device-' + id,
    subject: { userId: 'member', tenant: 'lab', email: 'user@example.test' },
    live: { access: 'secret-' + id, expires: 400 },
  }];
  const rows = new Map(['one', 'two', 'empty'].map(init));
  const host = new AbortController(), posts = [], requests = [], updates = [];
  const state = { rows, posts, requests, updates };
  const target = relay({
    profile: 'host', clock: () => 100, signal: host.signal, rows,
    summary: row => ({ origin: row.origin, status: 'online', name: 'lab' }),
    async check(row, minimum) {
      updates.push([row.id, minimum]);
      if (!state.locked) row.live = { ...row.live, expires: 400, access: row.live.access + '-new' };
    },
    async send(origin, path, options) {
      const row = [...rows.values()].find(v => v.origin === origin);
      assert.equal(options.bearer, row.live.access);
      requests.push([row.id, path]);
      assert.ok(path.startsWith('/api/v1/inference/'));
      if (path.endsWith('/models')) return { instance_id: row.instance, balance: state.balance,
        models: row.id === 'empty' ? [] : [state.exposed || (state.changed ? { ...model, version: digest('two') } : model)] };
      if (path.endsWith('/authorize')) {
        assert.ok(!JSON.stringify(options).includes('private text'));
        state.authorized = options.body;
        if (state.receipt) return { receipt: { status: 'unknown' } };
        return { inference_id: rid, permit: 'p'.repeat(43) };
      }
      assert.ok(path.endsWith('/requests'));
      assert.equal(options.stream.permit, 'p'.repeat(43));
      posts.push([origin, options.body]);
      options.stream.frame({ type: 'accepted', seq: 1 });
      if (state.wait) await once(options.signal, 'abort');
    },
  });
  state.detach = target.detach;
  state.run = (action, dest, extra = {}) => target.run({ action, target: dest, rid, ...extra },
    () => {}, new AbortController().signal);
  state.auth = dest => state.run('authorize', dest, { signature: digest(body) });
  return state;
}

test('same ID on two sites, empty directory and no credential in model metadata', async () => {
  const f = fixture();
  const list = await f.run('models');
  assert.ok(!JSON.stringify(list).includes('secret-'));
  const [a, b, empty] = list.map(item => item.models[0]);
  assert.notEqual(a.ref, b.ref);
  assert.equal(empty, undefined);
  for (const t of [a, b]) {
    await f.run('check', t);
    await f.auth(t);
    await f.run('send', t, { body });
    await assert.rejects(f.run('send', t, { body }));
  }
  assert.deepEqual(f.posts, [['https://one.test', body], ['https://two.test', body]]);
  await assert.rejects(f.run('send', { ...a, site: 'two' }, { body }));
  await assert.rejects(f.run('write', a, { body }));
  assert.equal(f.posts.length, 2);
});

test('catalog selection follows the payer and version, never forwards the directory to a model', async () => {
  const f = fixture();
  const catalog = { ref: digest('offer'), version: 1, revision: 2, product: 'sample', payer: 'Lab',
    label: 'Sample', expires_at: 2000000000 };
  f.balance = { percent: 76, low: false, settling: false, total: 1000 };
  f.exposed = { ...model, catalog: { ...catalog, remaining: 4, subject: 'omit', internal: 'omit',
    tokens: { percent: 76, total: 1000, remaining: 760 } } };
  const selected = (await f.run('models'))[0].models[0];
  assert.deepEqual(selected.catalog, catalog);
  await f.auth(selected);
  assert.equal(f.authorized.catalog_ref, catalog.ref);
  assert.equal(f.authorized.payer, undefined);
  await f.run('send', selected, { body });
  assert.deepEqual(f.posts, [['https://one.test', body]]);
  f.balance.percent = 65;
  const group = (await f.run('models'))[0];
  assert.deepEqual(group.balance, { percent:65, low:false, settling:false });
  assert.equal(group.models[0].ref, selected.ref);
  assert(!('tokens' in group.models[0].catalog));
  delete f.balance;
  delete f.exposed.catalog.tokens;
  const legacy = (await f.run('models'))[0].models[0];
  assert(!('remaining' in legacy.catalog) && !('tokens' in legacy.catalog));
  await f.run('check', selected);
  const reasoning = { efforts: ['low', 'xhigh'], default: 'low' };
  Object.assign(f.exposed.catalog, { binding_label: catalog.label, label: 'Renamed', reasoning });
  const renamed = (await f.run('models'))[0].models[0];
  assert.equal(renamed.catalog.label, 'Renamed');
  assert.deepEqual(renamed.catalog.reasoning, reasoning);
  assert.equal(renamed.ref, selected.ref);
  await f.run('check', selected);
  f.exposed.catalog.reasoning = { ...reasoning, default: 'high' };
  assert.equal((await f.run('models'))[0].models.length, 0);
  f.exposed.catalog.reasoning = reasoning;
  f.exposed.catalog.ref = digest('changed');
  await assert.rejects(f.run('check', selected), { status: 403 });
  await assert.rejects(f.auth({ ...selected, catalog: { ...catalog, payer: 'Other' } }));
  f.exposed.catalog.ref = 'invalid';
  assert.equal((await f.run('models'))[0].models.length, 0);
});

test('renew before grant, never replay previous receipt or transfer on token rotation', async () => {
  const f = fixture(), a = (await f.run('models'))[0].models[0], row = f.rows.get('one');
  row.live.expires = 120;
  f.locked = true;
  await assert.rejects(f.auth(a), { status: 401 });
  f.locked = false;
  await f.auth(a);
  assert.deepEqual(f.updates, [['one', 210], ['one', 210]]);
  row.live.access += '-rotated';
  await assert.rejects(f.run('send', a, { body }), { status: 409 });
  f.receipt = true;
  assert.deepEqual(await f.auth(a), { prior: true });
  await assert.rejects(f.run('send', a, { body }));
  assert.deepEqual(f.posts, []);
});

test('grant cannot follow changes to body, recipient account, device or model', async () => {
  const f = fixture(), a = (await f.run('models'))[0].models[0];
  await f.auth(a);
  await assert.rejects(f.run('send', a, { body: body + ' ' }));
  await f.auth(a);
  f.detach('one');
  await assert.rejects(f.run('send', a, { body }));
  f.changed = true;
  await assert.rejects(f.run('check', a), { status: 403 });
  const row = f.rows.get('one');
  f.rows.set('one', { ...row, subject: { ...row.subject, userId: 'other' } });
  await assert.rejects(f.auth(a), { status: 409 });
  f.rows.set('one', { ...row, device: 'other' });
  await assert.rejects(f.auth(a), { status: 409 });
  assert.deepEqual(f.posts, []);
});

test('detaching another site leaves the live stream alone, logout aborts its own', async () => {
  const f = fixture(), a = (await f.run('models'))[0].models[0];
  f.wait = true;
  await f.auth(a);
  let done = false;
  const run = f.run('send', a, { body }).finally(() => { done = true; });
  f.detach('two');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(done, false);
  f.detach('one');
  await run;
  assert.equal(f.posts.length, 1);
});

test('inherited pipe dispatches by request ID and returns only stable errors', async () => {
  const input = new PassThrough(), output = new PassThrough();
  const pipe = Duplex.from({ readable: input, writable: output });
  connect(pipe, () => ({ run: async ({ action }) => {
    throw Object.assign(Error('private text'), { status: action === 'check' ? 403 : 401 });
  } }));
  for (const [id, action, error] of [[rid, 'check', 'authorization_revoked'], ['1'.repeat(32), 'status', 'credential_expired']]) {
    const reply = once(output, 'data');
    const data = JSON.stringify({ id, action }) + '\n';
    input.write(data.slice(0, 8));
    input.write(data.slice(8));
    assert.deepEqual(JSON.parse((await reply)[0]), { id, error });
  }
  pipe.destroy();
});

test('host hashes the exact UTF-8 JCS bytes confirmed by the device', () => {
  const vectors = [
    ['{"a":"示例","b":2,"files":[]}', 'cb53b1f0b9c760c825e90abe7faa0bde0b2556492989a89831a763e515c89bdc'],
    ['{"a":"示例","b":2,"files":["x","y"]}', 'e1fcd7cb2b2a479cdd9ca474e797a6b865e7d1f5f351f4599123057137030836'],
    ['{"a":"示例","b":2,"files":["y","x"]}', 'cad04154a3c339a51b638d8fe3c433260c52c637107c4da1122a114a0325a4fb'],
    ['{"x":0,"\u{10000}":1,"\uE000":2}', '6f0459f3cd3b3c85b2614abb13cd2a4030a7e6fa1cc5cbb9b4f270bbb39dfd8b'],
  ];
  for (const [bytes, expected] of vectors) assert.equal(digest(bytes), 'sha256:' + expected);
});

test('an offline probe does not mislabel an intact file grant as expired or send the file', async () => {
  const { rows, run, requests } = fixture();
  const row = rows.get('one');
  row.offline = true;
  const [target] = await run('file-sites');
  await assert.rejects(run('file', target, { op: 'read', body: {} }), { status: 503 });
  assert.equal(requests.length, 0);
  row.live = undefined;
  await assert.rejects(run('file', target, { op: 'read', body: {} }), { status: 401 });
  assert.equal(requests.length, 0);
});
