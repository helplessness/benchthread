const assert = require('node:assert/strict');
const { test } = require('node:test');
const { relay } = require('../site-inference.cjs');
const { computeRoute } = require('../site-transport.cjs');

const root = '/api/v1/compute/';

function fixture() {
  const rows = new Map(
    ['s1', 's2'].map((id) => [
      id,
      {
        id,
        origin: 'https://' + id + '.test',
        instance: id + '-instance',
        device: id + '-device',
        subject: { userId: 'member', tenant: 'lab', email: 'member@example.test' },
        live: { access: 'old-' + id, expires: 101 },
      },
    ])
  );
  const log = [],
    renewals = [];
  const state = { rows, log, renewals, beforeReturn() {} };
  const api = relay({
    rows,
    profile: 'fixture',
    clock: () => 100,
    signal: new AbortController().signal,
    summary: (row) => ({ origin: row.origin, name: 'Lab', status: 'online' }),
    async check(row) {
      renewals.push(row.id);
      row.live = { access: 'new-' + row.id, expires: 600 };
    },
    async send(origin, path, { body, bearer, signal }) {
      const row = [...rows.values()].find((x) => x.origin === origin);
      assert.equal(bearer, 'new-' + row.id);
      log.push([row.id, path, body]);
      state.beforeReturn(row);
      signal.throwIfAborted();
      return { status: body ? 201 : 200, value: { instance_id: row.instance } };
    },
  });
  state.send = (action, opts = {}) =>
    api.run({ action, ...opts }, () => assert.fail('no model streaming'), new AbortController().signal);
  state.detach = (id) => api.detach(id);
  return state;
}

test('P4-A-13 use the original device after refresh and reject retired site bindings', async () => {
  const t = fixture();
  const [first, second] = await t.send('compute-sites');
  assert.equal(first.label, second.label);
  assert.notEqual(first.binding, second.binding);
  assert.ok(!JSON.stringify(first).includes('old-s1'));
  const body = { action: 'cancel', operation_id: 'same' };
  // The desktop's local relay only manages existing station jobs.
  await assert.rejects(t.send('compute', { target: first, op: 'targets' }));
  await assert.rejects(t.send('compute', { target: first, op: 'targets/example' }));
  await assert.rejects(t.send('compute', { target: first, op: 'jobs', body: { request_id: 'same' } }));
  assert.equal(t.log.length, 0);
  const receipt = await t.send('compute', { target: first, op: 'jobs/exec-a/actions', body });
  assert.equal(receipt.status, 201);
  const lookup = await t.send('compute', { target: first, op: 'requests/same' });
  assert.equal(lookup.value.instance_id, receipt.value.instance_id);
  assert.deepEqual(t.renewals, ['s1']);
  assert.deepEqual(t.log, [
    ['s1', root + 'jobs/exec-a/actions', body],
    ['s1', root + 'requests/same', undefined],
  ]);
  await assert.rejects(t.send('compute', { target: { ...first, site: 's2' }, op: 'jobs/exec-a/actions', body }));
  t.rows.get('s1').subject = { ...t.rows.get('s1').subject, userId: 'changed' };
  await assert.rejects(t.send('compute', { target: first, op: 'requests/same' }));
  assert.equal(t.log.length, 2);
});

test('P4-A-13 invalidate a late reply after logout, detach, or switching accounts', async () => {
  for (const action of ['logout', 'detach', 'switch']) {
    const t = fixture();
    const [target] = await t.send('compute-sites');
    t.beforeReturn = (row) => {
      if (action === 'logout') row.live = null;
      else if (action === 'detach') t.detach('s1');
      else t.rows.set(row.id, { ...row, device: 'new-device' });
    };
    await assert.rejects(t.send('compute', { target, op: 'jobs?after=0&limit=10' }));
    assert.equal(t.log.length, 1);
  }
});

test('P4-A authenticated relay is limited to named job operations', async () => {
  const t = fixture();
  const [target] = await t.send('compute-sites');
  for (const op of [
    'targets',
    'targets/example.run',
    'jobs/exec-a/events',
    'jobs/exec-a/artifacts',
    'jobs/exec-a/actions/c1',
    'requests/local-1',
    'jobs?after=2&limit=10',
  ])
    assert.equal(computeRoute(root + op, 'GET'), true, op);
  assert.equal(computeRoute(root + 'jobs/exec-a/actions', 'POST'), true);
  for (const op of [
    '../space/list',
    '/other',
    'https://s2.test',
    'jobs?x=1',
    'jobs?after=0&limit=11',
    'jobs?after=1&limit=10\n',
    'targets/.',
    'jobs/..',
    'targets/%2F',
    'jobs/x/actions',
    'models',
  ]) {
    await assert.rejects(t.send('compute', { target, op }));
  }
  for (const op of ['jobs?after=0&limit=10', 'targets', 'requests/request', 'jobs/x/events', 'file'])
    await assert.rejects(t.send('compute', { target, op, body: {} }));
  await assert.rejects(t.send('compute', { target, op: 'jobs/exec-a/actions', body: { value: 'x'.repeat(262145) } }));
  assert.equal(t.log.length, 0);
});
