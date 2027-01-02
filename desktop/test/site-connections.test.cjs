const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { connections } = require('../server-connections.cjs');
const { id } = require('../site-store.cjs');
const { addresses, canonical, CertificateFailure, CertificateReview, SiteTimeout } = require('../site-transport.cjs');
const { digest } = require('../site-store.cjs');
const credentials = { email: 'same@example.test', password: 'synthetic-private-demo' };

const A = 'https://one.test', B = 'https://two.test';
const T = 'team', INITIAL = 1800000000;
const wait = () => Promise.withResolvers();

function scenario(t, options = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'account-test-'));
  const profile = id();
  const calls = [], urls = [], vault = new Map(), servers = new Map();
  const server = origin => {
    if (!servers.has(origin)) servers.set(origin, {
      instance: id(), origin, user: 'alpha', tenant: T, protocol: 1, count: 0,
    });
    return servers.get(origin);
  };
  let at = INITIAL;
  const secure = {
    isEncryptionAvailable: () => true, getSelectedStorageBackend: () => 'keychain',
    encryptString(raw) { const ref = id(); vault.set(ref, raw); return Buffer.from(ref); },
    decryptString(bytes) { return vault.get(bytes.toString()); },
  };
  async function send(origin, route, { body, bearer } = {}) {
    const s = server(origin);
    calls.push([origin, route, !!body || !!bearer]);
    if (s.offline) throw new SiteTimeout('offline');
    if (route.startsWith('/.well-known/') && s.discovery) await s.discovery();
    const user = { user_id: s.user, email: 'same@example.test', tenant_id: s.tenant, role: 'member' };
    if (route.startsWith('/.well-known/')) return {
      origin, instance_id: s.instance, issuer: s.issuer || origin, display_name: 'lab',
      registration: 'invite', protocol_min: s.protocol, protocol_max: s.protocol, desktop_login: 1, refresh_receipt: s.receipts ? 1 : undefined,
    };
    if (bearer) {
      if (bearer !== s.access || s.revoked) throw Object.assign(Error('revoked'), { status: 401 });
      if (s.readFault) await s.readFault(route);
      if (route.endsWith('me')) return { user: { ...user, instance_id: s.instance, device_id: s.device } };
      if (route.endsWith('tenants')) return { current_tenant_id: s.tenant,
        tenants: [{ tenant_id: s.tenant, status: 'active', membership_status: 'active' }] };
      if (route === '/api/v1/inference/models') return { instance_id: s.instance, models: [] };
      if (route === '/api/v1/space/open') return { available: true };
      if (route === '/api/v1/compute/requests/original') return { jobs: [] };
      if (route === '/api/v1/workbench') {
        const answer = { instance_id: s.instance, tenant_id: s.tenant, user_id: s.user, device_id: s.device,
          projects: [{ name: 'demo', workspace_id: 'demo', generation: 1, sessions: [] }] };
        return s.workbench ? s.workbench(answer, body) : answer;
      }
      if (s.lostRevoke) throw Error('unknown');
      return { revoked: true };
    }
    assert.equal(body.instance_id, s.instance);
    assert.equal(body.audience, origin);
    if (route.endsWith('refresh-receipt')) {
      assert.equal(body.generation, s.generation);
      assert.ok(!('refresh_token' in body));
      assert.equal(body.receipt_key, s.receiptKey);
      return s.readReceipt(s.committed);
    }
    if (route.endsWith('refresh')) {
      if (s.noSocket) throw Object.assign(new SiteTimeout('no delivery'), {beforeDelivery: true});
      assert.equal(body.refresh_token, s.refresh);
      assert.equal(body.generation, s.generation);
      s.count++;
      s.generation++;
      if (s.pause) {
        s.started.resolve();
        await s.pause.promise;
      }
      if (s.loss) throw Error('lost HTTPS response');
    } else {
      assert.ok(['/api/devices/login', '/api/devices/register'].includes(route));
      assert.equal(body.email, credentials.email);
      if (body.password !== credentials.password) throw Object.assign(Error('邮箱或密码不正确'), {status:401});
      if (s.login) return s.login(body);
      s.device = id();
      s.generation = 1;
    }
    s.access = digest(id());
    s.refresh = digest(id());
    const workspace = s.web !== false && body.workspace_session === 'web';
    const grant = { user, instance_id: s.instance, issuer: origin, audience: origin, device_id: s.device, generation: s.generation,
      ...(workspace ? {workspace_session:'web'} : {}),
      access_token: s.access, refresh_token: s.refresh, expires_at: at + (s.ttl || (s.web ? 604800 : 300)),
      refresh_until: at + (workspace || s.ttl ? 2592000 : 2000), scope: 'account' };
    if (s.readReceipt && route.endsWith('refresh')) {
      s.committed = grant;
      s.receiptKey = body.receipt_key;
      throw new SiteTimeout('lost reply');
    }
    return grant;
  }
  async function open(url) { urls.push(url); }
  const start = () => connections({ root, profile, secure, open, confirm: async () => false,
    send, clock: () => at, ...options });
  let current = start();
  const act = (action, id, params = {}) => current.act({ action, id, ...(action === 'login' ? credentials : {}), ...params });
  const add = async origin => (await act('discover', null, { origin })).candidate.id;
  t.after(() => { current.close(); fs.rmSync(root, { recursive: true, force: true }); });
  return {
    act, calls, add, urls, server, secure,
    pages: () => current.pages.size,
    access: (id, binding) => current.inference.pageAccess(id, binding, new AbortController().signal),
    run: cmd => current.inference.run(cmd, null, new AbortController().signal),
    async login(origin, remember = true) {
      const id = await add(origin);
      await act('login', id, { remember });
      return id;
    },
    elapse: (seconds = 310) => { at += seconds; },
    restart() { current.close(); current = start(); },
    raw: () => fs.readFileSync(path.join(root, 'site-accounts.' + profile + '.json'), 'utf8'),
  };
}

test('P1-B-7 canonical host, explicit networks, DNS mixtures and mapped/metadata addresses', () => {
  assert.equal(canonical('HTTPS://BÜCHER.example:443/'), 'https://xn--bcher-kva.example');
  for (const name of ['http://a.b','https://a.b:','https://a.b.', 'https://a.b/%2F',
    'https://a.b@c.d', 'https://127.0.0.1', 'https://127.1', 'https://a.b/../', 'https://a.b?a']) {
    assert.throws(() => canonical(name), /HTTPS/);
  }
  const ip = address => ({address});
  const rule = { networks: ['10.20.0.0/16'] };
  assert.equal(addresses([ip('10.20.0.2')], rule), '10.20.0.2');
  assert.throws(() => addresses([ip('10.21.0.2')], rule));
  for (const item of ['10.1.0.1', '::ffff:10.0.0.1','127.0.0.1','::1','fc00::1','192.168.1.1',
    '100.100.100.200','169.254.169.254','168.63.129.16','fe80::1','0.0.0.0','224.0.0.1','2001:db8::1']) {
    assert.throws(() => addresses([ip('1.1.1.1'), ip(item)]), /未获准/);
  }
});

test('P1-B-2,7 conflicting port and duplicate, wrong issuer, new instance and incompatible site', async t => {
  const f = scenario(t);
  const a = await f.login(A);
  assert.equal(await f.add('HTTPS://ONE.TEST:443/'), a);
  const sent = f.calls.length;
  await assert.rejects(f.add(A + ':9443'), /主机名/);
  assert.equal(f.calls.length, sent);
  f.server(B).protocol = 2;
  await assert.rejects(f.add(B), /版本/);
  f.server(B).protocol = 1;
  f.server(B).issuer = A;
  await assert.rejects(f.add(B), /身份/);
  assert.equal((await f.act('list')).sites[0].status, 'online');
  f.server(A).instance = id();
  await assert.rejects(f.add(A), /实例/);
  assert.equal((await f.act('check')).sites[0].status, 'review');
  assert.equal(f.urls.length, 0);
  assert.ok(f.calls.slice(sent).every(c => !c[2]));
});

test('P1-B-7 an explicit recheck of the original instance releases review but never restores the previous grant', async t => {
  const f = scenario(t);
  const a = await f.login(A), b = await f.login(B);
  const s = f.server(A), original = s.instance;
  const view = async () => (await f.act('list')).sites.find(item => item.id === a);
  const before = (await view()).binding;
  const sent = f.calls.length;
  s.instance = id();
  await f.act('check', a);
  assert.equal((await view()).status, 'review');
  await assert.rejects(f.add(A), /实例/);
  f.restart();
  await assert.rejects(f.act('login', a));
  s.instance = original;
  await f.act('check', a, {background:true});
  assert.equal((await view()).status, 'review');
  assert.equal(await f.add(A), a);
  assert.equal((await view()).status, 'reauth');
  assert.equal((await view()).binding, undefined);
  assert.equal((await view()).warning, true);
  await f.act('cancel', a);
  f.restart();
  assert.equal((await view()).status, 'reauth');
  assert.ok(f.calls.slice(sent).every(([, , secret]) => !secret));
  await f.act('login', a, {remember:true});
  assert.equal((await view()).status, 'online');
  assert.notEqual((await view()).binding, before);
  assert.equal((await view()).warning, false);
  assert.equal(f.calls.slice(sent).filter(([, route]) => route.endsWith('/login')).length, 1);
  assert.equal((await f.act('check', b)).sites.find(item => item.id === b).status, 'online');
});

test('P1-B-7 a certificate verification failure requires review, while a temporary outage does not', async t => {
  const f = scenario(t);
  const a = await f.login(A), s = f.server(A);
  const first = (await f.act('list')).sites[0];
  s.offline = true;
  const offline = (await f.act('check', a)).sites[0];
  assert.equal(offline.status, 'offline');
  assert.equal(offline.binding, first.binding);
  s.offline = false;
  const start = f.calls.length;
  s.discovery = () => { throw new CertificateFailure('certificate'); };
  const blocked = (await f.act('check', a)).sites[0];
  assert.equal(blocked.status, 'review');
  assert.equal(blocked.binding, undefined);
  assert.equal(blocked.remember, false);
  await assert.rejects(f.add(A), /certificate/);
  assert.ok(!f.raw().includes('sealed'));
  delete s.discovery;
  assert.equal(await f.add(A), a);
  s.instance = id();
  await assert.rejects(f.act('login', a), /实例/);
  assert.ok(f.calls.slice(start).every(([, , secret]) => !secret));
});

test('P1-B-7 a late identity recheck cannot recreate a removed site', async t => {
  const f = scenario(t);
  const a = await f.login(A), s = f.server(A);
  s.protocol = 2;
  await f.act('check', a);
  assert.equal((await f.act('list')).sites[0].status, 'review');
  s.protocol = 1;
  const called = wait(), pending = wait();
  s.discovery = () => { called.resolve(); return pending.promise; };
  const checking = f.add(A);
  await called.promise;
  delete s.discovery;
  await f.act('remove', a);
  pending.resolve();
  await assert.rejects(checking);
  f.restart();
  assert.deepEqual((await f.act('list')).sites, []);
});

test('P1-B-7 dismissing a site during certificate confirmation cannot restore the forgotten pin', async t => {
  const asked = wait(), decision = wait();
  const f = scenario(t, { confirmTrust: () => { asked.resolve(); return decision.promise; } });
  const a = await f.login(A);
  const cert = new (require('node:crypto').X509Certificate)(require('node:tls').rootCertificates[0]);
  const review = new CertificateReview(A, cert);
  let remembered = false;
  review.remember = () => { remembered = true; };
  const s = f.server(A);
  s.discovery = () => { throw review; };
  const attempt = f.add(A);
  await asked.promise;
  await f.act('remove', a);
  delete s.discovery;
  decision.resolve(true);
  await assert.rejects(attempt);
  assert.equal(remembered, false);
  assert.deepEqual((await f.act('list')).sites, []);
});

test('P1-B-2,3 login stays in the app, tenant selection is explicit, and cancellation discards late replies', async t => {
  const f = scenario(t);
  const a = await f.add(A);
  await assert.rejects(f.act('login', a, {password: 'wrong'}), /密码/);
  const s = f.server(A);
  s.login = () => ({spaces:[{id:'a',name:'One'}, {id:'b',name:'Two'}]});
  const result = await f.act('login', a);
  assert.equal(result.spaces.length, 2);
  assert.equal(result.sites.length, 0);
  const started = wait(), pending = wait();
  s.login = () => { started.resolve(); return pending.promise; };
  const finish = f.act('login', a);
  await started.promise;
  await f.act('cancel', a);
  pending.resolve({});
  await assert.rejects(finish);
  assert.equal((await f.act('list')).sites.length, 0);
  assert.deepEqual(f.urls, []);
});

test('P1-B-5,7 parallel native logins, no secrets in summary/disk/URL, remember one, deny replaced account', async t => {
  const f = scenario(t);
  const [a, b] = await Promise.all([f.login(A), f.login(B, false)]);
  const summary = await f.act('list');
  assert.equal(new Set(summary.sites.map(s => s.name)).size, 1);
  assert.ok(summary.sites.every(s => s.status === 'online'));
  const visible = f.raw() + JSON.stringify([summary, f.urls]);
  for (const s of [f.server(A), f.server(B)]) {
    for (const k of [s.access, s.refresh, credentials.password]) assert.ok(!visible.includes(k));
  }
  // Each principal has its own server session. A cancelled switch revokes
  // only the new one. Restore the test server's view of the first principal.
  const original = { ...f.server(A) };
  f.server(A).user = 'beta';
  await assert.rejects(f.act('login', a), /取消/);
  assert.ok(f.calls.some(([,route]) => route === '/api/devices/' + f.server(A).device));
  Object.assign(f.server(A), original);
  f.restart();
  const sites = (await f.act('check')).sites;
  assert.equal(sites.find(s => s.id === a).subject.userId, 'alpha');
  assert.equal(sites.find(s => s.id === a).status, 'online');
  assert.equal(sites.find(s => s.id === b).status, 'reauth');
  assert.equal(f.server(A).count, 0);
  assert.equal(f.server(B).count, 0);
});

for (const switchUser of [false, true]) {
  test('P7-A-6 pending login pauses the original page until confirmation, replace=' + switchUser, async t => {
    const decision = wait(), shown = wait();
    const f = scenario(t, {
      studio: () => ({ owner: 'http://127.0.0.1:9301', assets: __dirname }),
      confirm: async () => { shown.resolve(); return decision.promise; },
    });
    const id = await f.login(A);
    const { binding } = (await f.act('list')).sites[0];
    const original = await f.access(id, binding);
    const page = (await f.act('mount', id, { binding })).page;
    f.server(A).user = 'beta';
    const attempt = f.act('login', id);
    await shown.promise;
    assert.equal((await f.act('list')).sites[0].status, 'authorizing');
    assert.equal(f.pages(), 1);
    const before = f.calls.length;
    await assert.rejects(f.access(id, binding), { status: 503 });
    // A periodically refreshed sidebar must pause, not retire the live editor.
    await assert.rejects(f.act('workspace', id, { binding }), { status: 503 });
    await assert.rejects(f.act('mount', id, { binding }), { status: 503 });
    await assert.rejects(f.act('workspace', id, { binding: 'obsolete' }), { status: 409 });
    assert.equal(f.calls.length, before);
    assert.equal(f.pages(), 1);
    decision.resolve(switchUser);
    if (switchUser) {
      const { sites: [next] } = await attempt;
      assert.notEqual(next.binding, binding);
      assert.equal(f.pages(), 0);
      await assert.rejects(f.access(id, binding), { status: 401 });
    } else {
      await assert.rejects(attempt, /取消/);
      assert.equal((await f.act('list')).sites[0].status, 'online');
      assert.equal((await f.act('mount', id, { binding })).page, page);
      assert.equal(await f.access(id, binding), original);
    }
  });
}

test('P1-B-2 three waiters rotate once, lost reply does not replay after restart', async t => {
  const f = scenario(t);
  const a = await f.login(A), b = await f.login(B);
  f.elapse();
  const results = await Promise.all([1,2,3].map(() => f.act('check', a)));
  assert.ok(results.every(result => result.sites[0].status === 'online'));
  assert.equal(f.server(A).count, 1);
  f.elapse();
  f.server(A).loss = true;
  assert.equal((await f.act('check', a)).sites[0].status, 'reauth');
  f.restart();
  const sites = (await f.act('check')).sites;
  assert.equal(sites.find(row => row.id === b).status, 'online');
  assert.equal(f.server(A).count, 2);
});

test('P7-A a Web workspace retains the same live grant across idle, network recovery, reads and expiry', async t => {
  const f = scenario(t), s = f.server(A);
  s.web = true;
  const id = await f.login(A, false);
  const [target] = await f.run({action:'compute-sites'});
  const initial = s.access;
  for (let i = 1; i <= 3; ++i) {
    f.elapse(301);
    s.readFault = () => { throw new SiteTimeout('interrupted'); };
    assert.equal((await f.act('check',id)).sites[0].status, 'offline');
    delete s.readFault;
    const [workspace, files, models, status] = await Promise.all([
      f.act('workspace',id,{binding:target.binding}),
      f.run({action:'file',op:'open',target,body:{}}),
      f.run({action:'models'}),
      f.act('check',id),
    ]);
    assert.equal(workspace.workspace.projects[0].workspace_id,'demo');
    assert.equal(status.sites[0].binding,target.binding);
    assert.equal(files.available,true);
    assert.ok(!models[0].error);
    assert.equal(s.count,0);
    assert.equal(s.access,initial);
    assert.ok(!f.raw().includes(initial));
  }
  f.elapse(604800-3*301-20);
  await Promise.all([f.act('check',id),f.act('workspace',id,{binding:target.binding}),f.run({action:'models'})]);
  assert.equal(s.count,1);
  assert.notEqual(s.access,initial);
  assert.equal((await f.act('list')).sites[0].validUntil, (INITIAL+2*604800-20)*1000);
  s.revoked = true;
  assert.equal((await f.act('check',id)).sites[0].status,'reauth');
});
test('long session bounds apply only to the negotiated workspace mode', async t => {
  const f = scenario(t);
  f.server(A).web = false;
  f.server(A).ttl = 604800;
  await assert.rejects(f.login(A,false));
  f.server(B).web = true;
  f.server(B).ttl = 8*86400;
  await assert.rejects(f.login(B,false));
});

test('P7-A-10 requests inside the background refresh window wait for the new grant', async t => {
  const f = scenario(t);
  const id = await f.login(A);
  const [target] = await f.run({ action: 'compute-sites' });
  f.elapse(275); // 25s remaining. The background check already considers this grant due.
  const baseline = f.calls.length;
  // Looking for official models must not query or rotate a private server.
  assert.deepEqual(await f.run({ action: 'models', official: true }), []);
  assert.equal(f.calls.length, baseline);
  const calls = await Promise.all([
    f.run({ action: 'file', target, op: 'open', body: {} }),
    f.run({ action: 'compute', target, op: 'requests/original' }),
    f.act('workspace', id, { binding: target.binding }),
    f.run({ action: 'models', official: false }),
    f.act('check', id),
  ]);
  assert.equal(f.server(A).count, 1);
  const order = f.calls.slice(baseline).map(c => c[1]);
  assert.equal(order.filter(name => name.startsWith('/api/v1/')).length, 4);
  assert.ok(order.indexOf('/api/tenants') < order.findIndex(name => name.startsWith('/api/v1/')));
  assert.ok(calls[0].available && calls[1].jobs.length === 0 && !calls[3][0].error);
});

for (const mode of ['saved', 'temporary', 'logout', 'lost']) {
  test('P7-A late workspace, model and file readers share one pending rotation: ' + mode, async t => {
    const f = scenario(t), id = await f.login(A, mode !== 'temporary');
    const s = f.server(A);
    const [target] = await f.run({ action: 'file-sites' });
    s.started = wait();
    s.pause = wait();
    s.loss = mode === 'lost';
    f.elapse();
    const rotating = f.act('check', id);
    await s.started.promise;
    assert.ok(!f.raw().includes('sealed'));
    const during = (await f.act('list')).sites[0];
    assert.equal(during.binding, target.binding);
    assert.equal(during.status, 'checking');
    assert.equal(during.remember, mode !== 'temporary');
    assert.equal(during.warning, false);
    const calls = f.calls.length;
    const delayed = Promise.allSettled([
      f.act('workspace', id, { binding: target.binding }),
      f.run({ action: 'models' }),
      f.run({ action: 'file', target, op: 'open', body: {} }),
      f.run({ action: 'compute', target, op: 'requests/original' }),
    ]);
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(f.calls.length, calls);
    if (mode === 'logout') await f.act('logout', id);
    s.pause.resolve();
    await rotating;
    const [page, models, files, jobs] = await delayed;
    assert.equal(s.count, 1);
    if (mode === 'lost' || mode === 'logout') {
      assert.equal(page.status, 'rejected');
      assert.ok(models.value[0].error);
      assert.equal(files.status, 'rejected');
      assert.equal(jobs.status, 'rejected');
      assert.equal(f.calls.length, calls);
      f.restart();
      assert.equal((await f.act('check')).sites[0].status, 'reauth');
      assert.equal(s.count, 1);
    } else {
      assert.equal(page.value.workspace.projects[0].name, 'demo');
      assert.ok(!models.value[0].error);
      assert.ok(files.value.available);
      assert.deepEqual(jobs.value.jobs, []);
      assert.equal((await f.act('list')).sites[0].binding, target.binding);
    }
  });
}

for (const mode of ['saved', 'temporary', 'restart', 'denied', 'logout', 'stale', 'unadvertised']) {
  test('P7-A-10 only a confirmed current receipt recovers a lost reply: ' + mode, async t => {
    const f = scenario(t);
    const id = await f.login(A, mode !== 'temporary');
    await f.login(B);
    const target = (await f.act('list')).sites[0];
    const a = f.server(A);
    a.receipts = mode !== 'unadvertised';
    const started = wait(), resume = wait();
    let reads = 0;
    a.readReceipt = async value => {
      ++reads;
      if (mode === 'denied') throw Object.assign(Error('denied'), { status: 401 });
      if (mode === 'stale') return { ...value, generation: 1 };
      if (mode === 'logout') { started.resolve(); await resume.promise; }
      return value;
    };
    f.elapse();
    if (mode === 'restart') f.restart();
    const rotate = f.act('check', id);
    if (mode === 'logout') {
      await started.promise;
      await f.act('logout', id);
      resume.resolve();
    }
    const [site] = (await rotate).sites;
    const ok = ['saved', 'temporary', 'restart'].includes(mode);
    assert.equal(site.status, ok ? 'online' : 'reauth');
    assert.equal(a.count, 1);
    assert.equal(reads, a.receipts ? 1 : 0);
    if (a.receipts) {
      assert.match(a.receiptKey, /^[A-Za-z0-9_-]{43}$/);
      assert.ok(!f.raw().includes(a.receiptKey));
      assert.ok(!JSON.stringify(site).includes(a.receiptKey));
    }
    if (ok) {
      assert.equal(await f.access(id, target.binding), a.access);
      assert.equal(site.binding, target.binding);
    }
    f.restart();
    const [after, second] = (await f.act('check')).sites;
    assert.equal(after.status, ok && mode !== 'temporary' ? 'online' : 'reauth');
    assert.equal(second.status, 'online');
    assert.equal(a.count, 1);
  });
}

test('P7-A-10 a cold receipt waits for both identity checks before releasing or saving the session', async t => {
  const f = scenario(t), id = await f.login(A);
  const a = f.server(A), [before] = (await f.act('list')).sites;
  a.receipts = true;
  a.readReceipt = grant => grant;
  a.readFault = async route => { if (route === '/api/tenants') throw new SiteTimeout('offline'); };
  f.elapse();
  f.restart();
  assert.equal((await f.act('check', id)).sites[0].status, 'offline');
  await assert.rejects(f.access(id, before.binding), { status:503 });
  assert.ok(!f.raw().includes('sealed'));
  a.readFault = null;
  assert.equal(await f.access(id, before.binding), a.access);
  assert.ok(f.raw().includes('sealed'));
  f.restart();
  assert.equal((await f.act('check', id)).sites[0].status, 'online');
  assert.equal(a.count, 1);
});

test('P7-A-10 no delivery before connection preserves the exact offline binding for the next check', async t => {
  const f = scenario(t), id = await f.login(A);
  const a = f.server(A), [before] = (await f.act('list')).sites;
  f.elapse();
  a.receipts = a.noSocket = true;
  const [site] = (await f.act('check', id)).sites;
  assert.equal(site.status, 'offline');
  assert.equal(site.retryable, true);
  assert.equal(site.binding, before.binding);
  assert.equal(a.count, 0);
  f.restart();
  a.noSocket = false;
  const [after] = (await f.act('check', id)).sites;
  assert.equal(after.binding, before.binding);
  assert.equal(after.status, 'online');
  assert.equal(a.count, 1);
});

for (const mode of ['identity', 'membership', 'twice', 'denied', 'logout']) {
  test('P7-A-10 verify an acknowledged refresh with at most one extra account GET: ' + mode, async t => {
    const f = scenario(t);
    const id = await f.login(A);
    const s = f.server(A);
    const target = mode === 'membership' ? '/api/tenants' : '/api/auth/me';
    let reads = 0;
    const started = wait(), release = wait();
    s.readFault = async route => {
      if (route !== target) return;
      ++reads;
      if (mode === 'denied') throw Object.assign(Error('denied'), { status: 403 });
      if (mode === 'logout') { started.resolve(); await release.promise; }
      if (reads === 1 || mode === 'twice') throw new SiteTimeout('identity check timed out');
    };
    f.elapse(); // An unexpired saved session would resume without rotating.
    f.restart();
    const cold = f.act('check', id);
    if (mode === 'logout') {
      await started.promise;
      await f.act('logout', id);
      release.resolve();
    }
    const result = (await cold).sites[0];
    const ok = mode === 'identity' || mode === 'membership';
    assert.equal(s.count, 1);
    assert.equal(reads, ['denied', 'logout'].includes(mode) ? 1 : 2);
    assert.equal(result.status, ok ? 'online' : 'reauth');
    assert.equal(!!result.binding, ok);
    assert.equal(result.remember, ok);
    if (!ok) {
      f.restart();
      assert.equal((await f.act('check')).sites[0].status, 'reauth');
      assert.equal(s.count, 1);
    }
  });
}

for (const mode of ['identity', 'membership', 'both', 'denied', 'cancel']) {
  test('P7-A-10 acknowledged login retries at most one timed-out GET, never credentials: ' + mode, async t => {
    const f = scenario(t);
    const id = await f.add(A);
    const observed = [];
    const first = wait(), resume = wait();
    f.server(A).readFault = async path => {
      if (path !== '/api/auth/me' && path !== '/api/tenants') return;
      observed.push(path);
      if (mode === 'denied') throw Object.assign(Error('denied'), { status: 403 });
      if (mode === 'cancel') { first.resolve(); await resume.promise; }
      if (mode === 'both' || mode === 'cancel' || (mode === 'identity' && observed.length === 1)
          || (mode === 'membership' && observed.length === 2)) throw new SiteTimeout('slow login verification');
    };
    const login = f.act('login', id, { remember: true });
    if (mode === 'cancel') {
      await first.promise;
      await f.act('cancel', id);
      resume.resolve();
    }
    const me = '/api/auth/me', spaces = '/api/tenants';
    if (mode === 'identity' || mode === 'membership') {
      assert.equal((await login).sites[0].status, 'online');
      assert.deepEqual(observed, mode === 'identity' ? [me, me, spaces] : [me, spaces, spaces]);
    } else {
      await assert.rejects(login);
      assert.equal((await f.act('list')).sites.length, 0);
      assert.deepEqual(observed, mode === 'both' ? [me, me] : [me]);
    }
    assert.equal(f.calls.filter(([, route]) => route === '/api/devices/login').length, 1);
    assert.equal(f.calls.filter(([, route]) => route === '/api/devices/refresh').length, 0);
  });
}

test('P7-A-10 one timeout budget covers both account reads, never a second refresh', async t => {
  const f = scenario(t);
  const id = await f.login(A);
  const s = f.server(A);
  const reads = [];
  s.readFault = async route => {
    reads.push(route);
    if (reads.length !== 2) throw new SiteTimeout('network stalled');
  };
  f.elapse();
  f.restart();
  assert.equal((await f.act('check', id)).sites[0].status, 'reauth');
  assert.deepEqual(reads, ['/api/auth/me', '/api/auth/me', '/api/tenants']);
  assert.equal(s.count, 1);
});

test('P1-B-8 network loss and missing revoke ACK clear current binding permanently', async t => {
  const f = scenario(t);
  for (const mode of ['offline', 'lostRevoke']) {
    const a = await f.login(A);
    f.server(A)[mode] = true;
    const result = await f.act('logout', a);
    assert.ok(result.unconfirmed && result.sites[0].warning);
    f.server(A)[mode] = false;
    const count = f.calls.length;
    f.restart();
    assert.equal((await f.act('check')).sites[0].status, 'reauth');
    assert.equal(f.calls.length, count);
    await f.act('remove', a);
  }
});

test('P1-B-8 logout while refresh is in flight erases credentials before receiving the late result', async t => {
  const f = scenario(t);
  const a = await f.login(A);
  const s = f.server(A);
  s.started = wait();
  s.pause = wait();
  f.elapse();
  const result = f.act('check');
  await s.started.promise;
  assert.ok(!f.raw().includes('sealed'));
  await f.act('logout', a);
  s.pause.resolve();
  assert.equal((await result).sites[0].status, 'reauth');
  f.restart();
  assert.equal((await f.act('check')).sites[0].status, 'reauth');
  assert.equal(s.count, 1);
});

test('P1-B-7 only the pinned canonical official origin AND instance qualify', async t => {
  const official = { origin: A, instance: id() };
  const f = scenario(t, { official });
  await assert.rejects(f.add(A), /官方/);
  f.server(B).instance = official.instance;
  await assert.rejects(f.add(B), /官方/);
  f.server(B).instance = id();
  f.server(A).instance = official.instance;
  const a = await f.login(A), b = await f.login(B);
  const { sites } = await f.act('list');
  assert.equal(sites.find(s => s.id === a).official, true);
  assert.equal(sites.find(s => s.id === b).official, false);
  await assert.rejects(f.act('remove', a), /官方/);
  await f.act('logout', a);
  assert.equal((await f.act('list')).sites.find(s => s.id === b).status, 'online');
});

test('P1-B-5 weak keyring falls back to memory, no cleartext remember option', async t => {
  const f = scenario(t);
  f.secure.getSelectedStorageBackend = () => 'basic_text';
  await f.login(A);
  const result = await f.act('list');
  assert.equal(result.secure, false);
  assert.equal(result.sites[0].remember, false);
  assert.equal(result.sites[0].status, 'online');
  assert.ok(!f.raw().includes(f.server(A).refresh));
  f.restart();
  assert.equal((await f.act('check')).sites[0].status, 'reauth');
  assert.equal(f.server(A).count, 0);
});

test('P1-B-2 keyring failure after server rotation never restores a consumed secret', async t => {
  const f = scenario(t);
  await f.login(A);
  f.elapse();
  f.secure.encryptString = () => { throw Error('storage unavailable'); };
  const result = await f.act('check');
  assert.ok(result.sites[0].warning);
  assert.ok(!f.raw().includes('sealed'));
  f.restart();
  assert.equal((await f.act('check')).sites[0].status, 'reauth');
  assert.equal(f.server(A).count, 1);
});

test('P1-B-5 idle, focus, lists and memory-only sessions never request the keychain', async t => {
  const f = scenario(t);
  let probes = 0;
  f.secure.isEncryptionAvailable = () => { probes++; return true; };
  const poll = async () => {
    const before = probes;
    for (let i = 0; i < 5; ++i) {
      await f.act('list');
      await f.act('check');
    }
    assert.equal(probes, before);
  };
  await poll();
  assert.equal(probes, 0);
  const a = await f.add(A);
  assert.equal(probes, 1);
  assert.equal((await f.act('check')).secure, true);
  await f.act('save', a);
  await poll();
  await f.act('login', a, { remember: false });
  f.elapse();
  await poll();
  assert.equal(f.server(A).count, 1);
  assert.equal(probes, 1);
  f.restart();
  await poll();
  assert.equal((await f.act('list')).sites[0].status, 'reauth');
});

test('P7-A a cold start before the server is reachable retries discovery without a live binding', async t => {
  const f = scenario(t);
  const id = await f.login(A);
  f.restart();
  f.server(A).offline = true;
  const check = async () => (await f.act('check', id, { background: true })).sites[0];
  const first = await check();
  assert.equal(first.status, 'offline');
  assert.equal(first.binding, undefined);
  assert.equal(first.retryable, true);
  assert.equal(f.calls.at(-1)[2], false);
  f.server(A).offline = false;
  assert.equal((await check()).status, 'online');
  assert.equal(f.server(A).count, 0);
  f.restart();
  f.server(A).offline = true;
  assert.equal((await check()).retryable, true);
  f.server(A).offline = false;
  f.secure.isEncryptionAvailable = () => false;
  assert.equal((await check()).retryable, undefined);
});

test('P1-B-5 locked vault can recover, misbound vault requires explicit reauthorization', async t => {
  const f = scenario(t);
  const a = await f.login(A);
  f.restart();
  let prompts = 0, unlocked = false;
  f.secure.isEncryptionAvailable = () => { prompts++; return unlocked; };
  for (let i = 0; i < 5; ++i) assert.equal((await f.act('check')).sites[0].status, 'offline');
  assert.equal((await f.act('check', a, { background: true })).sites[0].status, 'offline');
  assert.equal(prompts, 1);
  assert.equal(f.server(A).count, 0);
  unlocked = true;
  assert.equal((await f.act('check', a)).sites[0].status, 'online');
  f.restart();
  f.secure.decryptString = () => '{"binding":["different-profile"]}';
  assert.equal((await f.act('check')).sites[0].status, 'reauth');
  assert.equal(f.server(A).count, 0);
});

test('P1-B-8 removing a memory-only login after restart cannot assert server revocation', async t => {
  const f = scenario(t);
  const a = await f.login(A, false);
  const count = f.calls.length;
  f.restart();
  const result = await f.act('remove', a);
  assert.equal(result.unconfirmed, true);
  assert.equal(result.sites.length, 0);
  assert.equal(f.calls.length, count);
  const address = await f.add(B);
  await f.act('save', address);
  assert.equal((await f.act('remove', address)).unconfirmed, false);
});

test('a recent workspace read avoids redundant probes, never an explicit revocation check', async t => {
  const f = scenario(t);
  const a = await f.login(A, false);
  const { binding } = (await f.act('list')).sites[0];
  await f.act('workspace', a, { binding });
  const before = f.calls.length;
  assert.equal((await f.act('check', a, { background: true })).sites[0].status, 'online');
  assert.equal(f.calls.length, before);
  f.server(A).revoked = true;
  assert.equal((await f.act('check', a)).sites[0].status, 'reauth');
});

test('a rejected live binding checks immediately without probing another login', async t => {
  const f = scenario(t);
  const a = await f.login(A, false);
  const b = await f.login(B, false);
  const { sites } = await f.act('list');
  const binding = id => sites.find(s => s.id === id).binding;
  await f.act('workspace', a, { binding: binding(a) });
  f.server(A).revoked = true;
  const before = f.calls.length;
  await f.act('check', a, { background: true, binding: binding(b) });
  assert.equal(f.calls.length, before);
  const after = await f.act('check', a, { background: true, binding: binding(a) });
  assert.equal(after.sites.find(s => s.id === a).status, 'reauth');
  assert.equal(after.sites.find(s => s.id === b).status, 'online');
});

test('P6 same-name origins, cross-site bindings and late replies after logout', async t => {
  const f = scenario(t);
  const a = await f.login(A, false), b = await f.login(B, false);
  const { sites } = await f.act('list');
  const binding = id => sites.find(s => s.id === id).binding;
  const open = id => f.act('workspace', id, { binding: binding(id) });
  assert.notEqual(binding(a), binding(b));
  const size = f.calls.length;
  await assert.rejects(f.act('workspace', b, { binding: binding(a) }));
  assert.equal(f.calls.length, size);
  assert.equal((await open(a)).workspace.projects[0].name, 'demo');
  const waitFor = wait(), reply = wait();
  f.server(A).workbench = async snapshot => { waitFor.resolve(); await reply.promise; return snapshot; };
  const late = open(a);
  await waitFor.promise;
  assert.equal((await open(b)).workspace.projects[0].name, 'demo');
  await f.act('logout', a);
  reply.resolve();
  await assert.rejects(late);
  assert.equal((await open(b)).workspace.projects[0].name, 'demo');
});

test('P6 native projection rejects foreign responses and never handles file paths, URLs or credentials', async t => {
  const f = scenario(t);
  const id = await f.login(A, false);
  const binding = (await f.act('list')).sites[0].binding;
  const call = command => f.act('workspace', id, { binding, command });
  const selector = { action: 'create', workspace_id: 'demo', generation: 1, operation_id: 'same' };
  const size = f.calls.length;
  for (const extra of [{ path: '/tmp/file' }, { url: 'https://two.test/' }, { action: 'clipboard' },
    { generation: 0 }, { action: 'constructor' }, { workspace_id: '../bad' },
    ...['read','save','send','guide','calls','sides','submit','stop'].map(action => ({ action }))]) {
    await assert.rejects(call({ ...selector, ...extra }));
  }
  assert.equal(f.calls.length, size);
  f.server(A).workbench = row => ({ ...row, device_id: 'old-device' });
  await assert.rejects(call());
  f.server(A).workbench = row => ({ ...row, token: 'discard', projects: [
    { ...row.projects[0], launch: 'file://bad', html: '<script>unsafe</script>' }] });
  assert.deepEqual((await call()).workspace, { projects: [{ name: 'demo', workspace_id: 'demo', generation: 1, sessions: [] }] });
  assert.equal((await f.act('alias', id, { alias: '研发' })).sites[0].alias, '研发');
  assert.equal((await call()).sites[0].binding, binding);
});

test('folder errors distinguish a running task from a stale confirmation without reflecting site text', () => {
  const { friendly } = require('../site-workbench.cjs');
  for (const action of ['review_project', 'change_project']) {
    const conflict = friendly({ status: 409, message: '/server/secret' }, { action, operation: 'trash' });
    const locked = friendly({ status: 423, message: '/server/secret' }, { action, operation: 'clear' });
    assert.match(locked.message, /运行/);
    assert.match(conflict.message, /内容已变化/);
    assert.doesNotMatch(conflict.message + locked.message, /secret/);
  }
});

test('storage is bound to the current account and accepts only a reviewed cleanup', async t => {
  const f = scenario(t);
  const id = await f.login(A, false);
  const binding = (await f.act('list')).sites[0].binding;
  const call = async command => (await f.act('workspace', id, { binding, command })).workspace;
  const size = f.calls.length;
  const confirmation_token = 'a'.repeat(64);
  for (const invalid of [{action:'storage', user_id:'other'}, {action:'clean_history'},
    {action:'clean_history', confirmation_token, path:'/tmp'}, {action:'clean_history', confirmation_token:'bad'}])
    await assert.rejects(call(invalid));
  assert.equal(f.calls.length, size);
  const item = { workspace_id:'demo', generation:1, display_name:'Demo', list_alias:'', files:100, history:25, status:'active' };
  const result = { workspaces:[item], partial:false, warning_bytes:200, retired_bytes:12, batch_bytes:12, count:1, confirmation_token };
  f.server(A).workbench = row => ({ ...row, result: { ...result, workspaces:[{...item, path:'private'}], owner:'private' } });
  assert.deepEqual(await call({action:'storage'}), result);
  item.files = -1;
  await assert.rejects(call({action:'storage'}));
  f.server(A).workbench = row => ({ ...row, result: {cleaned:1, failed:0, freed:8, path:'private'} });
  assert.deepEqual(await call({action:'clean_history', confirmation_token}), {cleaned:1, failed:0, freed:8});
  const ref = {workspace_id:'demo', generation:1, session_id:'history', confirmation_token};
  const chat = {...ref, title:'Old', size:2000, archived:true, protected:false, children:2, updated:123};
  f.server(A).workbench = row => ({ ...row, result: {chats:[{...chat, messages:['private']}] } });
  assert.deepEqual(await call({action:'review_chats'}), {chats:[chat]});
  const remove = {action:'remove_chat', ...ref};
  await assert.rejects(call({...remove, path:'/tmp'}));
  await assert.rejects(call({...remove, confirmation_token:'invalid'}));
  const removed = {status:'deleted', deleted:['history','one','two'], freed:1500};
  f.server(A).workbench = row => ({...row, result:{...removed, path:'private'}});
  assert.deepEqual(await call(remove), removed);
  removed.deleted = ['foreign'];
  await assert.rejects(call(remove));
});

test('station folder views persist only validated references and display fields', async t => {
  const f = scenario(t);
  const id = await f.login(A, false);
  const binding = (await f.act('list')).sites[0].binding;
  const call = async command => (await f.act('workspace', id, { binding, command })).workspace;
  const p = { workspace_id: 'demo', generation: 1 };
  const rename = { action: 'organize', operation: 'rename', projects: [p], label: '项目A' };
  const folder = { alias: '项目A', pinned: true, rank: 0 };
  const size = f.calls.length;
  for (const extra of [{ projects: [] }, { projects: [p, p] }, { projects: [{ ...p, generation: 0 }] },
    { projects: [{ ...p, path: '/home' }] }, { label: 'bad\nname' }, { label: '' }, { operation: 'purge' }, { uid: 'foreign' }])
    await assert.rejects(call({ ...rename, ...extra }));
  assert.equal(f.calls.length, size);
  f.server(A).workbench = row => ({ ...row, result: { status: 'saved', secret: 1 } });
  assert.deepEqual(await call(rename), { status: 'saved' });
  for (const operation of ['pin', 'unpin', 'order'])
    assert.deepEqual(await call({ action: 'organize', operation, projects: [p] }), { status: 'saved' });
  const item = { ...p, name: 'demo', sessions: [], folder };
  f.server(A).workbench = row => ({ ...row, projects: [{ ...item, folder: { ...folder, secret: 1 } }] });
  assert.deepEqual(await call(), { projects: [item] });
  folder.rank = -2;
  await assert.rejects(call());
});

test('folder operations use the current binding, require a separate purge confirmation and never accept paths', async t => {
  const f = scenario(t);
  const id = await f.login(A, false);
  const binding = (await f.act('list')).sites[0].binding;
  const call = async command => (await f.act('workspace', id, { binding, command })).workspace;
  const project = { workspace_id: 'demo', generation: 1 };
  const review = { action: 'review_project', operation: 'clear', ...project };
  const confirmation_token = 'f'.repeat(64);
  const commit = { ...review, action: 'change_project', confirmation_token };
  const size = f.calls.length;
  for (const cmd of [{ ...review, operation: 'purge', path:'/tmp' }, { ...review, operation: 'force' }, { ...review, path: '/tmp' },
    { ...commit, confirmation_token: 'guess' }, { ...commit, operation: 'purge' }, { ...commit, generation: 0 }])
    await assert.rejects(call(cmd));
  assert.equal(f.calls.length, size);
  const reply = result => { f.server(A).workbench = row => ({ ...row, result: { ...result, path: 'hidden' } }); };
  const preview = { total: 2, nested: 1, archived: 1, confirmation_token };
  reply(preview);
  assert.deepEqual(await call(review), preview);
  reply({ ...preview, archived: 3 });
  await assert.rejects(call(review));
  reply({ deleted_count: 3, failed_count: 0 });
  assert.deepEqual(await call(commit), { deleted_count: 3, failed_count: 0 });
  reply({ status: 'deleted' });
  assert.deepEqual(await call({ ...commit, operation: 'trash' }), { status: 'deleted' });
  await assert.rejects(call({ ...commit, operation: 'restore' }));
  const deleted = { ...project, name: 'demo', confirmation_token };
  f.server(A).workbench = row => ({ ...row, projects: [], deleted: [{ ...deleted, path: 'hidden' }] });
  assert.deepEqual(await call(), { projects: [], deleted: [deleted] });
  f.server(A).workbench = row => ({ ...row, deleted: [deleted] });
  await assert.rejects(call());
  reply({ status: 'restored' });
  assert.deepEqual(await call({ ...commit, operation: 'restore' }), { status: 'restored' });
  reply({ confirmation_token, name: 'not the requested name' });
  assert.deepEqual(await call({ ...review, operation: 'purge' }), { confirmation_token });
  const purge = { ...commit, operation: 'purge', confirmed_name: 'demo' };
  await assert.rejects(call(purge)); // acknowledgement missing
  reply({ status: 'purging' });
  await assert.rejects(call({ ...purge, confirmed_name: '' }));
  assert.deepEqual(await call(purge), { status: 'purging' });
  f.server(A).workbench = row => ({ ...row, projects: [], deleted: [{ ...deleted, status: 'purge_failed' }] });
  assert.deepEqual((await call()).deleted, [{ ...project, name: 'demo', status: 'purge_failed' }]);
});

test('P7-B task pages give a direct IP the full transport budget without extending hostnames', async t => {
  const f = scenario(t);
  for (const [origin, ms] of [['https://192.168.50.10:8080', 24000], [A, 12000]]) {
    const id = await f.login(origin, false);
    const binding = (await f.act('list')).sites.find(s => s.id === id).binding;
    f.server(origin).workbench = row => ({ ...row, result: { jobs: [], next: null } });
    const timeout = t.mock.method(AbortSignal, 'timeout');
    try {
      const command = { action: 'jobs', after: 0, limit: 10 };
      const result = await f.act('workspace', id, { binding, command });
      assert.deepEqual(result.workspace.jobs, []);
      assert.deepEqual(timeout.mock.calls.map(c => c.arguments[0]), [ms]);
    } finally {
      timeout.mock.restore();
    }
  }
});

test('P7-B task pages are bounded and reduced to a single verified principal', async t => {
  const f = scenario(t);
  const id = await f.login(A, false);
  const binding = (await f.act('list')).sites[0].binding;
  const cmd = { action: 'jobs', after: 12, limit: 1 };
  const get = extra => f.act('workspace', id, { binding, command: { ...cmd, ...extra } });
  const original = { execution_id: 'exec-' + 'f'.repeat(32), source: 'site', execution_state: 'running',
    revision: 4, attempt: 1, target_label: '文本统计', check_state: 'known', publication_state: 'pending',
    stopping: false, detached: false, file_required: true, allowed_actions: ['cancel'], accepted_ms: 1,
    updated_ms: 3, session: { workspace_id: 'demo', generation: 1, session_id: 'one' } };
  const page = (extra, next = 9, identity = {}) => {
    f.server(A).workbench = (row, body) => {
      assert.deepEqual(body, cmd);
      return { ...row, ...identity, result: { jobs: [{ ...original, ...extra }], next } };
    };
  };
  const count = f.calls.length;
  for (const wrong of [{ path: '/' }, { limit: 101 }, { after: -1 }, { limit: 0 }]) await assert.rejects(get(wrong));
  assert.equal(f.calls.length, count);
  page({ artifact: { files: ['secret'] }, instruction: 'secret', receipt: 'foreign', result: 'secret' });
  assert.deepEqual((await get()).workspace, { jobs: [original], next: 9 });
  const expired = { execution_state: 'failed', publication_state: 'none', reason_code: 'expired_before_send' };
  page(expired);
  assert.equal((await get()).workspace.jobs[0].reason_code, 'expired_before_send');
  page({ ...expired, reason_code: 'invalid_arguments' });
  assert.equal((await get()).workspace.jobs[0].reason_code, 'invalid_arguments');
  for (const change of [{ execution_state:'running' }, { check_state:'unknown' }, { reason_code:'internal' }]) {
    page({ ...expired, ...change });
    assert.equal((await get()).workspace.jobs[0].reason_code, undefined);
  }
  const handoff = { instance_id:f.server(A).instance, execution_id:original.execution_id, attempt:1,
    acceptance:'accepted', revision:4, request_key:'sha256:' + 'a'.repeat(64), handoff_state:'independent',
    time_limits:{queue_deadline_ms:1000,total_deadline_ms:9000},run_deadline_ms:5000 };
  page({ handoff: {...handoff, hidden:'secret'} });
  assert.deepEqual((await get()).workspace.jobs[0].handoff, handoff);
  for (const bad of [{ instance_id:'elsewhere' }, { execution_id:'wrong' }, { attempt:2 }, { revision:5 },
    { request_key:'bad' }, { run_deadline_ms:'unlimited' }]) {
    page({ handoff:{...handoff,...bad} }); await assert.rejects(get());
  }
  for (const bad of [{ source: 'desktop' }, { allowed_actions: ['spawn'] }, { execution_id: '../x' },
    { accepted_ms: '1' }, { session: { ...original.session, generation: -1 } }]) {
    page(bad); await assert.rejects(get());
  }
  page({}, 12); await assert.rejects(get());
  page({}, 1, { user_id: 'other' }); await assert.rejects(get());
});

test('P6 a gateway outage is distinct from an expired login or a forbidden operation', async t => {
  const f = scenario(t);
  const a = await f.login(A, false);
  const binding = (await f.act('list')).sites[0].binding;
  const open = () => f.act('workspace', a, { binding });
  for (const status of [500, 502, 503, 504, 429, 403, 401]) {
    f.server(A).workbench = () => { throw Object.assign(Error('private proxy response'), { status }); };
    const hint = status >= 500 ? '暂时不可用' : status === 429 ? '请求频繁' : status === 403 ? '权限' : '登录已过期';
    await assert.rejects(open(), err => err.status === status && err.message.includes(hint) &&
      !err.message.includes('private proxy'));
  }
  f.server(A).workbench = row => row;
  assert.equal((await open()).workspace.projects[0].name, 'demo');
});

test('Dedicated HTTPS LAN addresses require canonical IPv4, an exact network and a site CA', async t => {
  const { transport, browserBundle, siteChannel } = require('../site-transport.cjs');
  const origin = 'https://10.20.30.40:18663';
  assert.equal(canonical(origin + '/'), origin);
  assert.equal(canonical('HTTPS://192.168.2.1:443/'), 'https://192.168.2.1');
  for (const name of ['https://010.20.30.40', 'https://10.20.30.40.', 'https://10.2',
    'https://0x0A.1.1.1', 'https://168430081', 'https://１０.20.30.40', 'https://10.20.30.40:0443',
    'https://127.0.0.1', 'https://169.254.169.254', 'https://100.100.100.200', 'https://1.1.1.1',
    'http://10.20.30.40', 'https://[::ffff:10.20.30.40]']) assert.throws(() => canonical(name));
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'lan-origin-'));
  t.after(() => fs.rmSync(root, { recursive: true }));
  const grant = { origin, purpose: 'account', networks: ['10.20.30.40/32'] };
  const install = rule => fs.writeFileSync(path.join(root,'site-trust.json'),
    JSON.stringify({ version: 1, sites: [rule] }), { mode: 0o600 });
  const send = transport(root, { resolve: () => assert.fail('literal was resolved') });
  const discover = () => send(origin,'/.well-known/tcode-configuration');
  assert.equal(canonical('10.20.30.40:18663'), origin);
  const channel = await siteChannel(root, origin, new AbortController().signal);
  assert.equal(channel.ip, '10.20.30.40');
  channel.agent.destroy();
  install(grant);
  await assert.rejects(discover(), /证书/);
  const ca = require('node:tls').rootCertificates[0];
  install({ ...grant, ca, networks: ['10.20.30.0/24'] });
  await assert.rejects(discover(), /地址/);
  install({ ...grant, ca, macOSBrowserBundleId: 'org.mozilla.firefox' });
  assert.equal(browserBundle(root, origin+'/'), 'org.mozilla.firefox');
  assert.equal(browserBundle(root, 'https://lab.example.org/'), undefined);
  install({ ...grant, ca, macOSBrowserBundleId: '/Applications/foo.app' });
  assert.throws(() => browserBundle(root, origin), /浏览器/);
});


test('Pinned LAN connections stay inside one profile, credential and CA. No write replay', async t => {
  const { transport } = require('../site-transport.cjs');
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'lan-pool-'));
  t.after(() => fs.rmSync(root, { recursive: true }));
  const endpoint = 'https://10.20.30.40:18663';
  const install = i => fs.writeFileSync(path.join(root, 'site-trust.json'), JSON.stringify({
    version: 1, sites: [{ origin: endpoint, purpose: 'account', networks: ['10.20.30.40/32'],
      ca: require('node:tls').rootCertificates[i] }],
  }), { mode: 0o600 });
  const attempts = [];
  t.mock.method(require('node:https'), 'request', opts => {
    attempts.push(opts.agent);
    throw Error('stop before connecting');
  });
  const pools = new Map();
  const send = transport(root, { pools });
  const write = (bearer, call = send) => assert.rejects(
    call(endpoint, '/api/v1/workbench', { bearer, body: { action: 'save' } }), /无法连接/);
  install(0);
  await write('first');
  const page = await require('../site-transport.cjs').siteChannel(root, endpoint,
    new AbortController().signal, pools, 'first');
  assert.equal(page.agent, attempts[0]);
  const independent = await require('../site-transport.cjs').siteChannel(root, endpoint,
    new AbortController().signal, pools, 'other');
  assert.notEqual(independent.agent, page.agent);
  await write('first');
  await write('other');
  await write('first', transport(root));
  install(1);
  await write('first');
  await assert.rejects(send(endpoint, '/.well-known/tcode-configuration'));
  assert.equal(attempts.length, 6);
  assert.equal(attempts[0].keepAlive, true);
  assert.equal(attempts[0], attempts[1]);
  for (const i of [2, 3, 4]) assert.notEqual(attempts[i], attempts[0]);
  assert.equal(attempts[5].keepAlive, false);
});

for (const saved of [false, true]) {
  test('P7-A-10 an acknowledged live rotation waits offline for verification, then reuses the same device ' + saved, async t => {
    const f = scenario(t);
    const id = await f.login(A, saved);
    const server = f.server(A);
    const [target] = await f.run({action:'compute-sites'});
    for (let i = 1; i <= 3; ++i) {
      f.elapse(260);
      server.readFault = () => { throw new SiteTimeout('membership unavailable'); };
      const offline = (await f.act('check', id)).sites[0];
      assert.equal(offline.status, 'offline');
      assert.equal(offline.retryable, true);
      assert.equal(offline.binding, target.binding);
      assert.ok(!f.raw().includes(server.refresh));
      assert.ok(!f.raw().includes(server.access));
      assert.ok(!JSON.parse(f.raw()).records.some(row => row.sealed));
      const before = f.calls.filter(call => call[1].includes('/space/')).length;
      await assert.rejects(f.run({action:'file', target, op:'open',body:{}}), {status:503});
      assert.equal(f.calls.filter(call => call[1].includes('/space/')).length, before);
      delete server.readFault;
      const recovered = (await f.act('check', id)).sites[0];
      assert.equal(recovered.status, 'online');
      assert.equal(recovered.remember, saved);
      assert.equal(recovered.binding, target.binding);
      assert.equal(server.count, i);
    }
    server.revoked = true;
    assert.equal((await f.act('check', id)).sites[0].status,'reauth');
  });
}
for (const late of ['list', 'create', 'file', 'accepted']) {
  test('P7-A-10 delayed replies across rotation do not retire the page or resubmit writes: ' + late, async t => {
    const f = scenario(t);
    const id = await f.login(A,false);
    const s = f.server(A);
    const [target] = await f.run({action:'compute-sites'});
    const route = late === 'file' ? '/api/v1/space/open' : '/api/v1/workbench';
    const entered = wait(), unblock = wait();
    let count = 0;
    s.readFault = async path => {
      if (path !== route || ++count > 1) return;
      entered.resolve();
      await unblock.promise;
      if (late !== 'accepted') throw Object.assign(Error('late'), {status:401});
    };
    const read = late === 'file' ? f.run({action:'file',target,op:'open',body:{}}) :
      f.act('workspace',id,{binding:target.binding, command:late === 'create' ? {action:'project', name:'example'} : undefined});
    await entered.promise;
    f.elapse(270);
    await f.act('check',id);
    unblock.resolve();
    if (['list','accepted'].includes(late)) assert.equal((await read).workspace.projects.length,1);
    else await assert.rejects(read,{status:503});
    assert.equal(count, late === 'list' ? 2 : 1);
    assert.equal(s.count,1);
    assert.equal((await f.act('list')).sites[0].binding,target.binding);
  });
}

test('only a temporary network failure on an intact device offers read recovery', async t => {
  const f = scenario(t);
  const key = await f.login(A, false);
  const view = async () => (await f.act('check', key)).sites[0];
  const original = await view();
  const station = f.server(A);
  station.readFault = () => { throw new SiteTimeout('unreachable'); };
  const offline = await view();
  assert.equal(offline.status, 'offline');
  assert.equal(offline.retryable, true);
  assert.equal(offline.binding, original.binding);
  assert.equal(offline.validUntil, original.validUntil);
  delete station.readFault;
  assert.equal((await view()).status, 'online');
  station.revoked = true;
  const denied = await view();
  assert.equal(denied.status, 'reauth');
  assert.equal(denied.retryable, undefined);
  assert.equal(denied.binding, undefined);
});
