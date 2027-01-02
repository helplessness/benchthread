// One optional, distribution-owned identity provider and station. Only this
// process sees the device proofs. The workspace and site managers stay separate.
const fs = require('node:fs');
const path = require('node:path');
const { randomBytes, createHash } = require('node:crypto');
const { canonical, expect, privateFile, SiteError, transport } = require('./site-transport.cjs');
const { atomic, digest, isId, token, label, sessionKey } = require('./site-store.cjs');
const { describe } = require('./server-connections.cjs');
const { relay, resourceTerms, quota } = require('./site-inference.cjs');

const random = () => randomBytes(32).toString('base64url');
const seconds = () => Math.floor(Date.now() / 1000);
const stamp = n => Number.isSafeInteger(n) && n > 0 && n <= 253402300799;
const uuid = s => typeof s === 'string' && /^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/.test(s);
const expired = '设备授权已失效，请重新登录 BenchThread';
const unavailable = '暂时无法核对官方权益，请稍后重试。我的模型仍可使用。';

function preset({ trialFile, bundled = require('./benchthread.json') } = {}) {
  if (trialFile) {
    expect(path.isAbsolute(trialFile));
    const config = JSON.parse(privateFile(trialFile, 65536));
    expect(config && [config.issuer, config.origin].every(url => new URL(url).hostname.endsWith('.test')) &&
      typeof config.ca === 'string' && config.ca.includes('BEGIN CERTIFICATE'));
    return { ...config, trial: true };
  }
  if (bundled == null) return null;
  expect(!bundled.trial && !bundled.ca);
  return bundled;
}

function location(root, trial) {
  const dir = path.join(root, trial ? 'benchthread-test' : 'benchthread');
  fs.mkdirSync(dir, { mode: 0o700, recursive: true });
  const st = fs.lstatSync(dir);
  expect(st.isDirectory() && (!process.getuid || (st.uid === process.getuid() && !(st.mode & 0o077))));
  return dir;
}

function connection(root, { issuer, origin, ca, trial }) {
  if (!trial) return transport(root, { desktopIssuer: issuer });
  expect([issuer, origin].every(url => new URL(url).hostname.endsWith('.test')) && ca);
  const sites = [issuer, origin].map(origin => ({ origin, ca, purpose: 'account', networks: [] }));
  atomic(path.join(root, 'site-trust.json'), JSON.stringify({ version: 1, sites }));
  return transport(root, { desktopIssuer: issuer, localFixture: true, resolve: async () => [{ address: '127.0.0.1' }] });
}

// The renderer receives the names, balances and explanations. It cannot set
// a payer by arbitrary identifier, obtain a bearer or choose another host.
function project(account, view, choices, clock) {
  const { payer, organizations, plans, email, expires_at } = account;
  expect(view.payer?.kind === payer.kind && view.payer.name === payer.name &&
    Array.isArray(view.resources) && Array.isArray(plans) && Array.isArray(organizations) &&
    ['account', 'organization'].includes(payer.kind) && uuid(payer.id));
  const groups = organizations.map(org => {
    expect(uuid(org.id));
    const key = random();
    choices.set(key, org.id);
    return { key, name: label(org.name), selected: payer.kind === 'organization' && org.id === payer.id };
  });
  expect(payer.kind === 'account' || groups.some(org => org.selected));
  return {
    signedIn: true, email: label(email, 254), expiresAt: expires_at, renew: expires_at <= clock() + 210,
    payer: { kind: payer.kind, name: label(payer.name) }, groups,
    balances: Object.fromEntries(['model', 'compute'].filter(pool => view.balances?.[pool])
      .map(pool => [pool, quota(view.balances[pool])])),
    plans: plans.map(row => {
      expect(stamp(row.starts_at) && stamp(row.expires_at) &&
        ['active', 'pending', 'expired', 'revoked'].includes(row.state));
      return { name: label(row.label), status: row.state, start: row.starts_at, end: row.expires_at };
    }),
    resources: view.resources.map(row => {
      expect(['compute', 'model'].includes(row.kind) && typeof row.available === 'boolean' &&
        (row.kind === 'model' || row.shared_credit || row.remaining === null || (Number.isSafeInteger(row.remaining) && row.remaining >= 0)) &&
        (row.expires_at === null || stamp(row.expires_at)) &&
        (row.reason === null || /^[a-z_]{1,64}$/.test(row.reason)));
      return { kind: row.kind, name: label(row.label, 200), available: row.available,
        reason: row.reason, remaining: row.kind === 'compute' ? row.remaining ?? null : null, end: row.expires_at, ...resourceTerms(row) };
    }),
  };
}

function benchthread({ root, profile, config, send, secure, clock = seconds, disconnect }) {
  if (!config) return null;
  const { issuer, origin, instance, trial } = config;
  expect(isId(profile) && isId(instance) && config.version === 1 && origin === canonical(origin) &&
    issuer === canonical(issuer) && issuer !== origin);
  const dir = location(root, trial);
  const file = path.join(dir, profile + '.device');
  const scope = JSON.stringify([1, profile, issuer, origin, instance]);
  const installation = digest(scope);
  const site = createHash('sha256').update(scope).digest('hex').slice(0, 32);
  const channel = send || connection(dir, config);
  const storage = secure || sessionKey(dir, profile);
  const lifetime = new AbortController();
  const rows = new Map();
  const packages = require('./resource-packages.cjs').resources();
  const base = { configured: true, trial: !!trial, signedIn: false };
  let state = base, grant, pending, restored = false, busy, choices = new Map();
  const device = { site_instance_id: instance, installation };
  const call = async (host, route, options) => {
    try { return await channel(host, route, { ...options, signal: lifetime.signal }); }
    catch (error) {
      // Keep HTTP status for the flow. No transport or server diagnostics in IPC.
      throw new SiteError(unavailable, error?.status);
    }
  };
  const identity = (action, bearer, body = device) => call(issuer, '/v1/desktop/' + action, { bearer, body });

  const models = relay({ rows, clock, profile, signal: lifetime.signal, send: channel,
    check: async row => { if (row.live.expires <= clock()) throw new SiteError(expired, 401); },
    summary: row => ({ official: true, origin, name: 'BenchThread',
      status: row.live.expires > clock() ? 'online' : 'reauth' }) });

  function detach() {
    packages.clear();
    disconnect?.(site);
    models.detach(site);
    rows.clear();
    choices.clear();
  }
  function forget(next = base) {
    detach();
    grant = pending = undefined;
    state = next;
    fs.rmSync(file, { force: true });
    return state;
  }
  function verify(reply) {
    expect(reply && ['resources', 'cloud'].includes(reply.scope) && reply.instance_id === instance &&
      reply.issuer === origin && reply.audience === origin && isId(reply.device_id) &&
      uuid(reply.link) && label(reply.user_id, 128) && label(reply.tenant_id, 128) &&
      token(reply.access_token) && stamp(reply.expires_at));
  }
  function restore() {
    if (restored) return;
    restored = true;
    try {
      const bytes = privateFile(file, 32768);
      if (!bytes) return;
      expect(storage.isEncryptionAvailable());
      const data = JSON.parse(storage.decryptString(bytes));
      expect(data.scope === scope && token(data.bearer));
      verify(data.reply);
      grant = data;
    } catch { forget({ ...base, notice: expired }); }
  }
  function persist(value) {
    if (!storage.isEncryptionAvailable()) return false;
    try {
      atomic(file, storage.encryptString(JSON.stringify(value)));
      return true;
    } catch { return false; }
  }
  async function revoke(old) {
    if (!old) return true;
    const reply = old.reply;
    // The station also checks issuer revocation on every subsequent request.
    if (reply) await call(origin, '/api/devices/' + reply.device_id,
      { method: 'DELETE', bearer: reply.access_token }).catch(() => {});
    try { await identity('logout', old.bearer); return true; }
    catch (error) { return error.status === 401; }
  }
  async function inspect(bearer) {
    const account = await identity('state', bearer);
    expect(account.issuer === issuer && stamp(account.expires_at) && account.expires_at <= clock() + 86400 &&
      label(account.email, 254) && (account.link === null || uuid(account.link)));
    expect(account.expires_at > clock(), expired);
    return account;
  }
  async function exchange(bearer, intent, credentials = {}) {
    const state = random(), nonce = random(), code_verifier = random();
    const redirect_uri = origin + '/api/auth/external/callback';
    const requested = credentials.workspace === true ? { workspace: true } : {};
    const proof = await identity('authorize', bearer, { client_id: instance, installation, ...requested,
      intent, state, nonce, redirect_uri, code_challenge: digest(code_verifier), code_challenge_method: 'S256' });
    expect(token(proof.code) && proof.state === state && proof.issuer === issuer && proof.redirect_uri === redirect_uri &&
      Number.isSafeInteger(proof.expires_in) && proof.expires_in > 0 && proof.expires_in <= 90);
    return call(origin, '/api/devices/external', { body: { instance_id: instance, issuer: origin, audience: origin,
      identity_issuer: issuer, installation, intent, state, nonce, code_verifier, code: proof.code, ...credentials } });
  }
  async function activate(account, initial = false) {
    const { reply } = grant;
    expect(account.link && account.link === reply.link && account.expires_at === reply.expires_at, expired);
    const view = await call(origin, '/api/devices/resources', { bearer: reply.access_token });
    lifetime.signal.throwIfAborted();
    expect(view.device === reply.device_id && view.link === reply.link && view.session_expires_at === reply.expires_at);
    const cloud = reply.scope === 'cloud';
    expect(cloud === (view.cloud_workspace === true) && (!cloud || account.cloud_workspace === true), expired);
    const next = new Map();
    const result = project(account, view, next, clock);
    const remembered = initial ? persist(grant) : !state.temporary;
    choices = next;
    rows.set(site, { id: site, device: reply.device_id, instance, origin, name: 'BenchThread',
      subject: { email: result.email, tenant: reply.tenant_id, userId: reply.user_id },
      live: { access: reply.access_token, expires: reply.expires_at } });
    // Reuse this one device. Discovery never enrolls another device or runs a model.
    if (result.resources.some(item => item.kind === 'model' && item.available)) {
      const [group] = await models.run({ action: 'models' }, undefined, lifetime.signal);
      lifetime.signal.throwIfAborted();
      if (group?.error === 'credential_expired') return forget({ ...base, notice: expired });
      for (const [index, item] of result.resources.entries()) {
        if (item.kind !== 'model' || !item.available) continue;
        const bound = view.resources[index];
        if (!group?.models.some(m => m.id === bound.resource && m.catalog?.product === bound.product
                && m.catalog.version === bound.version && m.catalog.payer === result.payer.name)) {
          item.available = false;
          item.reason = group?.error === 'authorization_revoked' ? 'revoked' : 'model_disconnected';
        }
      }
    }
    state = { ...base, ...result, temporary: !remembered, connected: true, ...(cloud ? { cloud: true } : {}),
      ...(account.resource_catalog === true ? {resourceCatalog:true} : {}) };
    return state;
  }
  async function refresh() {
    if (!grant) return state;
    if (clock() >= grant.reply.expires_at) return forget({ ...base, notice: expired });
    try {
      const account = await inspect(grant.bearer);
      if (account.link !== grant.reply.link || account.expires_at !== grant.reply.expires_at)
        return forget({ ...base, notice: expired });
      return await activate(account);
    } catch (error) {
      if ([401, 403, 404].includes(error.status)) return forget({ ...base, notice: expired });
      if (grant.reply.scope === 'cloud' && rows.has(site)) {
        rows.get(site).offline = true;
      } else detach();
      state = { ...base, offline: true, temporary: !!state.temporary, notice: unavailable };
      return state;
    }
  }
  async function finish(account) {
    const bearer = pending.bearer;
    const workspace = pending.workspace && account.cloud_workspace === true;
    const reply = await exchange(bearer, 'login', workspace ? { workspace: true } : {});
    verify(reply);
    expect((reply.scope === 'cloud') === workspace);
    grant = { scope, bearer, reply };
    pending = undefined;
    try { return await activate(account, true); }
    catch (error) {
      const old = grant;
      forget();
      await revoke(old);
      throw error;
    }
  }

  async function login(input) {
    expect(!grant && !pending && input.approved === true, '请先同意授权这台电脑');
    const email = label(input.email, 254), password = input.password;
    expect(email && typeof password === 'string' && password.length <= 256 && password.length >= 12,
      '请核对账号邮箱和密码，密码至少 12 位');
    const discovery = await call(origin, '/.well-known/tcode-configuration');
    const station = describe(origin, discovery);
    expect(station.instance === instance, '官方站点已变化，请联系管理员');
    let issued;
    try {
      issued = await identity('sessions', undefined, { ...device, approved: true, email, password, device_name: 'BenchThread 桌面端' });
    } catch (error) {
      if ([400,401,403,422].includes(error.status)) throw new SiteError('请核对 BenchThread 邮箱和密码');
      throw error;
    }
    expect(issued.issuer === issuer && token(issued.access_token) && stamp(issued.expires_in) && issued.expires_in <= 86400);
    pending = { bearer: issued.access_token, workspace: discovery.cloud_workspace === 1 };
    try {
      const account = await inspect(pending.bearer);
      if (!account.link) {
        pending.until = Math.min(clock() + 300, account.expires_at);
        state = { ...base, needsLink: true, email: label(account.email, 254), station: station.name };
        return state;
      }
      return await finish(account);
    } catch (error) {
      if (pending) { const old = pending; forget(); await revoke(old); }
      throw error;
    }
  }
  async function link(input) {
    expect(pending && state.needsLink && input.approved === true, '请确认关联已有站点账号');
    const email = label(input.email, 254), password = input.password;
    expect(email && typeof password === 'string' && password && password.length <= 1024, '请填写站点邮箱和密码');
    const tenant = pending.spaces?.get(input.space);
    if (pending.spaces) expect(tenant, '请选择已有的站点空间');
    let result;
    try {
      result = await exchange(pending.bearer, 'link', { email, password, ...(tenant && { tenant_id: tenant }) });
    } catch (error) {
      if ([400,401,403,409].includes(error.status)) throw new SiteError('无法关联，请核对站点账号、密码及成员资格');
      throw error;
    }
    if (Array.isArray(result.spaces)) {
      pending.spaces = new Map();
      state = { ...state, spaces: result.spaces.map(row => {
        const key = random();
        pending.spaces.set(key, label(row.id, 128));
        return { key, name: label(row.name, 128) };
      }) };
      return state;
    }
    expect(result.linked === true);
    try { return await finish(await inspect(pending.bearer)); }
    catch (error) {
      if (pending) { const old = pending; forget(); await revoke(old); }
      throw error;
    }
  }

  async function execute(input, projectRequests) {
    const action = input?.action;
    restore();
    if (action === 'logout' || action === 'cancel') {
      if (action === 'cancel' && !pending) return state;
      const old = grant || pending;
      forget();
      if (!await revoke(old)) state = { ...base, notice: '已在本机退出。远端撤销未确认，请在账号设备管理中核实。' };
      return state;
    }
    if (pending && clock() >= pending.until) {
      const old = pending;
      forget({ ...base, notice: '关联超时，请重新登录' });
      await revoke(old);
      return state;
    }
    if (action === 'status' || action === 'refresh') return refresh();
    if (action === 'login') return login(input);
    if (action === 'link') return link(input);
    if (action === 'resources' || action === 'install-resource') {
      expect(grant && state.signedIn && state.resourceCatalog && state.connected && !state.offline &&
        clock()<grant.reply.expires_at && projectRequests, '请先连接官方账号。');
      const current = grant;
      return packages.run(input, async (endpoint, fields) => {
        expect(current===grant && clock()<current.reply.expires_at, expired);
        return identity(endpoint, current.bearer, {...device,...fields});
      }, projectRequests, lifetime.signal);
    }
    if (action === 'select') {
      expect(grant && state.signedIn && (input.key === null || choices.has(input.key)), '请重新选择权益归属');
      const organization_id = input.key === null ? null : choices.get(input.key);
      detach();
      try { await identity('select', grant.bearer, { ...device, organization_id }); }
      catch { return { ...await refresh(), error: '暂时无法切换，请核对组织成员资格' }; }
      return refresh();
    }
    throw new SiteError('此操作不可用');
  }
  async function act(input, projectRequests) {
    if (busy && ['status', 'refresh'].includes(input?.action)) {
      await busy.catch(() => {});
      return state;
    }
    expect(!busy && !lifetime.signal.aborted, '操作正在进行，请稍后再试');
    busy = execute(input, projectRequests);
    try { return await busy; }
    catch (error) {
      if (['resources','install-resource'].includes(input?.action)) return {error:
        error instanceof SiteError && !error.status ? error.message : '资源暂不可用或授权已变更，请刷新后再试。'};
      return { ...state, error: error.status === 429 ? '尝试次数过多，请稍后再试' :
        error instanceof SiteError && !error.status ? error.message : unavailable };
    } finally { busy = undefined; }
  }
  function combine(existing) {
    return { async run(input, frame, signal) {
      if (input.action === 'models') {
        const [ordinary, extra] = await Promise.all([existing.run(input, frame, signal), models.run(input, frame, signal)]);
        return [...extra, ...ordinary];
      }
      if (input.target?.site === site) {
        expect(['check', 'authorize', 'send', 'status', 'cancel'].includes(input.action));
        return models.run(input, frame, signal);
      }
      return existing.run(input, frame, signal);
    } };
  }
  // Main-process capability only. Never enter the self-hosted connection store.
  function workspace() {
    const row = rows.get(site);
    if (!row || grant?.reply.scope !== 'cloud' || (!state.cloud && !state.offline)) return;
    const live = row.live.expires > clock();
    return { row, channel: models, root: dir, localFixture: !!trial,
      check: () => act({ action: 'refresh' }),
      summary: { id: site, origin, instance, name: '官方云端', alias: '', official: true, cloud: true,
        subject: row.subject, status: !live ? 'reauth' : row.offline ? 'offline' : 'online',
        retryable: !!row.offline, remember: !state.temporary, warning: false,
        binding: live ? models.binding(row) : undefined, validUntil: row.live.expires * 1000 } };
  }
  return { act, combine, workspace, close() { lifetime.abort(); detach(); } };
}

module.exports = { benchthread, preset };
