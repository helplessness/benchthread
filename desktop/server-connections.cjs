// Native account and typed workspace connections. No renderer HTTP proxy or remote page.
const { randomBytes } = require('node:crypto');
const { setTimeout: delay } = require('node:timers/promises');
const { relay, REFRESH_WINDOW } = require('./site-inference.cjs');
const { CertificateFailure, CertificateReview, forgetTrust, transport, canonical, SiteError, SiteTimeout, transient, expect } = require('./site-transport.cjs');
const { id, isId, label, principal, same, store, digest, token } = require('./site-store.cjs');

const DISCOVERY = '/.well-known/tcode-configuration';
const WORKSPACE_SESSION = 'web';
const MAX_WORKSPACE_SECONDS = 7 * 86400;
// Set only in the distribution. A site cannot declare itself official.
const OFFICIAL = null;
const now = () => Math.floor(Date.now() / 1000);
const identity = row => ({ instance_id: row.instance, issuer: row.origin, audience: row.origin });
const keyOf = row => new URL(row.origin).hostname;
const invalid = '此操作已失效，请重新核对站点';

function describe(origin, data) {
  expect(data?.origin === origin && data.issuer === origin && isId(data.instance_id) &&
    data.desktop_login === 1 && ['invite', 'admin'].includes(data.registration),
  '站点来源或身份无法核实');
  expect(Number.isInteger(data.protocol_min) && data.protocol_min === 1 &&
    Number.isInteger(data.protocol_max) && data.protocol_max >= 1, '不支持此站点版本，请联系管理员升级');
  return { origin, instance: data.instance_id, name: label(data.display_name, 60) || new URL(origin).hostname,
    registration: data.registration, refreshReceipt: data.refresh_receipt === 1 };
}

function connections({ root, profile, secure, open, confirm, confirmTrust, studio, official = OFFICIAL, cloudWorkspace,
  pools = new Map(), send = transport(root, { pools }), storage = store(root, profile, secure), clock = now }) {
  const rows = new Map(storage.load().map(row => [row.id, row]));
  const drafts = new Map();
  const pages = new Map(), openingPages = new Map();
  function discardPage(id) {
    for (const [url, page] of pages) if (page.id === id) {
      pages.delete(url);
      page.close();
    }
  }
  function closePages() {
    for (const page of pages.values()) page.close();
    pages.clear();
  }
  const opening = new Set();
  const pending = new Map();
  const checking = new Map();
  // Only a previously live binding can wait for its own in-flight renewal.
  // Never persist this hint or keep a copy of the consumed credential.
  const renewing = new WeakMap();
  const officialUrl = official && canonical(official.origin);
  const controller = new AbortController();
  const signal = controller.signal;
  const installation = row => digest([profile, row.id, row.origin, row.instance].join('\n'));
  let closed = false;

  function unique(row) {
    expect(!closed, invalid);
    if (officialUrl) {
      expect(keyOf(row) !== keyOf({ origin: officialUrl }) || row.origin === officialUrl, '官方地址需要独立主机名');
      if (row.instance) expect((row.origin === officialUrl) === (row.instance === official.instance),
        '官方站点身份不匹配');
    }
    for (const other of [...rows.values(), ...drafts.values()]) {
      if (row.id === other.id && row.origin === other.origin) continue;
      expect(keyOf(other) !== keyOf(row), '该主机名已绑定其他端口，请为第二个站点配置独立域名');
      expect(!row.instance || row.instance !== other.instance, '已有站点的服务器地址发生变化，请先核对并移除原连接');
    }
  }
  function write(row, replacement) {
    expect(!closed && (rows.get(row.id) || drafts.get(row.id)) === row, invalid);
    const next = new Map(rows);
    if (replacement) next.set(row.id, replacement);
    else next.delete(row.id);
    expect(next.size <= 64, '本机已保存的站点过多');
    storage.save([...next.values()]);
    drafts.delete(row.id);
    if (replacement) rows.set(row.id, replacement);
    else rows.delete(row.id);
  }
  function invalidate(row, patch = {}, rotating = false) {
    if (!rotating) { discardPage(row.id); inference.detach(row.id); }
    const cleared = { ...row, sealed: undefined, live: undefined, pendingSave: undefined, offline: false, ...patch };
    try { write(row, cleared); }
    catch (err) {
      if (rows.get(row.id) === row) rows.set(row.id, cleared);
      throw err;
    }
    return cleared;
  }
  function summary(row) {
    const { id, name, origin, registration, alias, subject } = row;
    const waiting = renewing.has(row);
    const status = row.review ? 'review' : pending.has(id) ? 'authorizing' : waiting ? 'checking' : row.offline ? 'offline' :
      row.live && row.live.expires > clock() ? 'online' : row.live || row.sealed ? 'checking' : 'reauth';
    return { id, name, origin, registration, alias, status, subject,
      ...(row.live ? { validUntil: row.live.expires * 1000 } : {}),
      ...(row.offline && (row.live || row.sealed) && row.retryable ? { retryable: true } : {}),
      instance: row.instance, binding: (row.live || waiting) ? inference.binding(row) : undefined,
      remember: renewing.get(row) ?? !!(row.sealed || row.pendingSave), warning: !waiting && !!row.warning, official: origin === officialUrl && row.instance === official?.instance };
  }
  // Reading status (including startup, focus and timer checks) must not
  // open a keychain dialog. Probe when offering persistence or using it.
  let vaultReady;
  // Only a successful, identity-checked workspace read can defer the next
  // background probe. An explicit check or imminent renewal always runs.
  const workspaceSeen = new WeakMap();
  function probeVault() {
    vaultReady = storage.available();
    return vaultReady;
  }
  const cloud = () => {
    const current = !closed && cloudWorkspace?.();
    return current && !rows.has(current.row.id) ? current : undefined;
  };
  const snapshot = () => {
    const extra = cloud();
    const sites = [...rows.values()].map(summary);
    if (extra) sites.unshift(extra.summary);
    return { sites, secure: vaultReady === true, official: officialUrl || '' };
  };

  async function verify(row, guard = signal, interactive = false) {
    unique(row);
    const original = rows.get(row.id) || drafts.get(row.id);
    let data;
    try {
      data = await send(row.origin, DISCOVERY, { signal: guard });
    } catch (error) {
      if (!(error instanceof CertificateReview) || row.origin === officialUrl) throw error;
      if (!interactive || !confirmTrust) throw error;
      const { origin, fingerprint, previous } = error;
      expect(origin === row.origin && await confirmTrust({ origin, fingerprint, previous }), '已取消连接');
      guard.throwIfAborted();
      // The dialog can outlive a removal or account change. Recheck the
      // exact owner (including an unsaved address) before storing any pin.
      expect((rows.get(row.id) || drafts.get(row.id)) === original && (!original || original === row), invalid);
      // Never carry a credential across a change of server key.
      if (rows.has(row.id)) {
        const cleared = invalidate(row, { review: true, warning: !!row.device });
        Object.assign(row, cleared);
        rows.set(row.id, row);
      }
      error.remember(root);
      data = await send(row.origin, DISCOVERY, { signal: guard });
    }
    try {
      const details = describe(row.origin, data);
      expect(!row.instance || details.instance === row.instance, '服务器实例已变更，请核对后移除并重新添加');
      unique({ ...row, ...details });
      return details;
    } catch (error) {
      if (rows.get(row.id) === row) invalidate(row, { review: true, warning: !!row.device });
      throw error;
    }
  }

  async function discover(value, alias = '') {
    const origin = canonical(value.trim());
    const hostname = new URL(origin).hostname;
    const known = [...rows.values(), ...drafts.values()].find(row => row.origin === origin);
    const row = known || { origin, id: id(), alias: label(alias, 50) };
    expect(!opening.has(hostname) && !pending.has(row.id), '正在核对该站点，请稍候');
    expect(known || drafts.size < 8, '请先完成其他站点的登录');
    opening.add(hostname);
    try {
      const details = await verify(row, signal, true);
      if (known) {
        expect((rows.get(row.id) || drafts.get(row.id)) === known, invalid);
        // Only explicit discovery can lift review, after revalidating the
        // original instance. A separate login must still obtain a new grant.
        if (known.review) {
          const checked = { ...known, ...details, review: false };
          write(known, checked);
          return summary(checked);
        }
        return summary({ ...row, ...details });
      }
      Object.assign(row, details);
      drafts.set(row.id, row);
      return summary(row);
    } finally { opening.delete(hostname); }
  }

  async function inspect(row, bearer, device, user, guard = signal, afterGrant = false) {
    const options = { bearer, signal: guard };
    // A confirmed login or rotation may retry one timed-out read across both
    // checks. Credentials and refresh tokens are never submitted a second time.
    let canRetry = afterGrant;
    async function read(route) {
      try { return await send(row.origin, route, options); }
      catch (error) {
        if (!canRetry || !(error instanceof SiteTimeout)) throw error;
        guard.throwIfAborted();
        canRetry = false;
        return send(row.origin, route, options);
      }
    }
    const me = (await read('/api/auth/me')).user;
    expect(me?.instance_id === row.instance && me.device_id === device && same(principal(me), user), '账号或设备已变化');
    guard.throwIfAborted();
    const membership = await read('/api/tenants');
    expect(membership.current_tenant_id === user.tenant && membership.tenants.some(t =>
      t.tenant_id === user.tenant && t.membership_status === 'active' && t.status === 'active'), '原空间不再可用');
    return principal(me);
  }

  async function pair(row, reply, user, remember, gen, guard, canResume = false) {
    const workspace = reply?.workspace_session === WORKSPACE_SESSION;
    const maxSeconds = workspace ? MAX_WORKSPACE_SECONDS : 300;
    expect(reply?.issuer === row.origin && reply.audience === row.origin && reply.instance_id === row.instance &&
      reply.scope === 'account' && reply.generation === gen && isId(reply.device_id) &&
      (gen === 1 || reply.device_id === row.device) &&
      token(reply.access_token) && token(reply.refresh_token) && reply.access_token !== reply.refresh_token &&
      Number.isFinite(reply.expires_at) && reply.expires_at > clock() && reply.expires_at <= clock() + maxSeconds + 60 &&
      Number.isFinite(reply.refresh_until) && reply.refresh_until >= reply.expires_at &&
      reply.refresh_until <= clock() + 31 * 86400 && same(principal(reply.user), user));
    const next = { ...row, device: reply.device_id, sealed: undefined, pendingSave: undefined, offline: false, retryable: false,
      live: { access: reply.access_token, expires: reply.expires_at, refresh: reply.refresh_token, generation: gen } };
    try {
      next.subject = await inspect(row, reply.access_token, reply.device_id, user, guard, true);
    } catch (err) {
      // Device rotation was acknowledged, but the following account reads
      // failed. A previously live binding, or the exact saved device that
      // just completed a recoverable rotation, may wait offline in memory.
      // No page request or vault save is allowed until both reads pass.
      guard.throwIfAborted();
      if (gen < 2 || !(row.live || (canResume && row.sealed)) || !transient(err)) throw err;
      return { ...next, pendingSave: remember ? reply : undefined, offline: true, retryable: true };
    }
    expect(reply.expires_at > clock(), '授权已过期，请重新登录');
    guard.throwIfAborted();
    if (remember) next.sealed = storage.seal(next, reply);
    return next;
  }

  async function revoke(row) {
    if (!row.live || row.review) return false;
    try {
      await verify(row);
      return (await send(row.origin, '/api/devices/' + row.device,
        { method: 'DELETE', bearer: row.live.access, signal })).revoked === true;
    } catch { return false; }
  }

  async function login(row, payload) {
    const email = label(payload.email, 254).toLowerCase();
    const invite = !!payload.invite;
    expect(email && typeof payload.password === 'string' && payload.password.length > 0 && payload.password.length <= 1024,
      '请输入邮箱和密码');
    expect(!row.review, '请先重新核对站点身份');
    expect(!pending.has(row.id) && !checking.has(row.id), '正在核对站点，请稍后重试');
    const cancel = new AbortController();
    const guard = AbortSignal.any([signal, cancel.signal]);
    pending.set(row.id, cancel);
    function active() {
      expect(!guard.aborted && (rows.get(row.id) || drafts.get(row.id)) === row && pending.get(row.id) === cancel, invalid);
    }
    let replacement, saved = false;
    try {
      const target = await verify(row, guard);
      active();
      expect(!invite || target.registration === 'invite', '此站点需要联系管理员开户');
      const body = { ...identity(row), email, password: payload.password, installation: installation(row),
        workspace_session: WORKSPACE_SESSION };
      if (invite) {
        body.invitation = label(payload.invitation, 256);
        expect(body.invitation && body.password.length >= 12, '填写邀请码，密码至少需要 12 个字符');
        body.request_id = id();
        body.name = email.split('@')[0];
      } else if (payload.tenant) body.tenant_id = label(payload.tenant, 128);
      const reply = await send(row.origin, '/api/devices/' + (invite ? 'register' : 'login'), { body, signal: guard });
      active();
      if (reply?.spaces) {
        expect(!invite && !body.tenant_id && Array.isArray(reply.spaces) && reply.spaces.length > 1 && reply.spaces.length <= 256);
        return reply.spaces.map(space => ({ id: label(space.id, 128), name: label(space.name, 160) }));
      }
      const user = principal(reply?.user);
      expect(user.email.toLowerCase() === email && (!body.tenant_id || user.tenant === body.tenant_id) &&
        reply?.workspace_session === WORKSPACE_SESSION, '请核对站点账号和空间');
      replacement = await pair({ ...row, ...target }, reply, user,
        payload.remember === true && probeVault(), 1, guard);
      active();
      if (row.subject && !same(row.subject, user)) {
        expect(await confirm({ origin: row.origin, previous: row.subject, user }), '已取消账号或空间变更');
        active();
      }
      discardPage(row.id);
      inference.detach(row.id);
      const other = row.device && !same(row.subject, user);
      replacement.warning = !!other;
      write(row, replacement);
      saved = true;
      if (other && await revoke(row) && rows.get(row.id) === replacement) write(replacement, { ...replacement, warning: false });
    } finally {
      if (pending.get(row.id) === cancel) pending.delete(row.id);
      if (replacement && !saved && !closed) await revoke(replacement);
    }
  }

  async function rotate(row, value, guard, recoverable) {
    const base = { ...identity(row), device_id: row.device, user_id: row.subject.userId, tenant_id: row.subject.tenant,
      installation: installation(row) };
    // Never send the old refresh token twice. A receipt is a separate,
    // short-lived read capability, kept only in the initiating process.
    if (recoverable) base.receipt_key = randomBytes(32).toString('base64url');
    try {
      return await send(row.origin, '/api/devices/refresh', { signal: guard, body: {
        ...base, generation: value.generation, refresh_token: value.refresh, workspace_session: WORKSPACE_SESSION,
      } });
    } catch (error) {
      guard.throwIfAborted();
      if (!recoverable || !transient(error) || error.beforeDelivery) throw error;
    }
    for (const ms of [0, 1200, 4000, 9000, 16000]) {
      if (ms) await delay(ms, undefined, { signal: guard });
      guard.throwIfAborted();
      try {
        return await send(row.origin, '/api/devices/refresh-receipt', {
          signal: guard, body: { ...base, generation: value.generation + 1 },
        });
      } catch (error) {
        if (!transient(error)) throw error;
      }
    }
    throw new SiteError('无法核实登录状态，请重新登录本站');
  }

  async function verifyCurrent(row, guard, minimum) {
    let current = row;
    let rotating = false;
    try {
      const details = await verify(row, guard);
      guard.throwIfAborted();
      expect(!pending.has(row.id) && rows.get(row.id) === row, invalid);
      if (row.live && row.live.expires > clock()+minimum) {
        const subject = await inspect(row, row.live.access, row.device, row.subject, guard);
        expect(rows.get(row.id) === row && !closed, invalid);
        guard.throwIfAborted();
        if (row.pendingSave) {
          const sealed = storage.seal(row, row.pendingSave);
          write(row, { ...row, subject, sealed, pendingSave: undefined, offline: false, retryable: false });
        } else {
          row.subject = subject;
          row.offline = false;
          row.retryable = false;
        }
        return;
      }
      let value = row.live;
      if (!value) {
        // Locked storage may become available again. Broken or mismatched
        // bindings, however, must never be sent over the network.
        if (vaultReady === false || !probeVault()) { row.offline = true; row.retryable = false; return; }
        try { value = storage.open(row); }
        catch { invalidate(row, { warning: true }); return; }
        if (value.access && value.expires > clock() + minimum) {
          const subject = await inspect(row, value.access, row.device, row.subject, guard);
          guard.throwIfAborted();
          expect(rows.get(row.id) === row && !closed, invalid);
          row.live = value;
          row.subject = subject;
          row.offline = row.retryable = false;
          return;
        }
      }
      // Durable fail-closed fence. A crash after this point can never replay
      // the consumed generation, even when the HTTPS reply was lost.
      rotating = true;
      current = invalidate(row, { warning: true }, true);
      if (row.live) renewing.set(current, !!(row.sealed || row.pendingSave));
      let result;
      try {
        result = await rotate(row, value, guard, details.refreshReceipt);
      } catch (error) {
        guard.throwIfAborted();
        if (!error.beforeDelivery || !transient(error)) throw error;
        // The pinned connection failed before this request even acquired
        // a socket. No grant was submitted, so a later normal check is safe.
        write(current, { ...row, offline: true, retryable: true });
        return;
      }
      expect(rows.get(row.id) === current && !closed, invalid);
      const updated = await pair(row, result, row.subject, !!(row.sealed || row.pendingSave), value.generation + 1, guard, details.refreshReceipt);
      write(current, updated);
    } catch (error) {
      if (rows.get(row.id) !== current || closed) return;
      if (error instanceof CertificateFailure) {
        invalidate(current, { review: true, warning: !!current.device });
      } else if (rotating || error?.status === 401 || error?.status === 403) {
        if (!rotating) invalidate(current, { warning: false });
        else { discardPage(row.id); inference.detach(row.id); }
      } else {
        current.offline = true;
        current.retryable = transient(error);
      }
    } finally {
      renewing.delete(current);
    }
  }
  function check(row, minimum = REFRESH_WINDOW) {
    const active = checking.get(row.id);
    if (active) {
      if (minimum <= active.minimum) return active.promise;
      // A model can require more lifetime than a concurrent status check.
      return active.promise.then(() => {
        const next = rows.get(row.id);
        if (!closed && next?.live && !next.offline && next.live === row.live &&
            next.live.expires <= clock() + minimum) return check(next, minimum);
      });
    }
    if (pending.has(row.id) || row.review || (!row.sealed && !row.live)) return Promise.resolve();
    const cancel = new AbortController();
    const promise = verifyCurrent(row, AbortSignal.any([signal, cancel.signal]), minimum)
      .finally(() => checking.delete(row.id));
    checking.set(row.id, { promise, cancel, minimum });
    return promise;
  }
  async function signOut(row, remove) {
    expect(!remove || row.origin !== officialUrl, '官方站点仅支持退出');
    pending.get(row.id)?.abort();
    checking.get(row.id)?.cancel.abort();
    // A memory-only login can leave a remote grant after a restart. With no
    // current token we cannot confirm revocation or replay a stored credential.
    const warning = !!(row.device || row.live || row.sealed || row.warning);
    const cleared = invalidate(row, { warning, subject: undefined, device: warning ? row.device : undefined });
    if (remove) write(cleared);
    const unconfirmed = warning && !(await revoke(row));
    if (remove && !rows.has(row.id)) forgetTrust(root, row.origin);
    if (!remove && warning && !unconfirmed && rows.get(row.id) === cleared) {
      write(cleared, { ...cleared, warning: false, device: undefined });
    }
    return { ...snapshot(), unconfirmed };
  }

  async function mount(row, expected, managed) {
    const channel = managed?.channel || inference;
    const id = row.id;
    const valid = () => {
      const next = managed ? cloud()?.row : rows.get(id);
      // A login attempt is not a change of identity. Keep the verified
      // frame mounted until replacement commits. pageAccess pauses traffic.
      return !closed && next && (next.live || renewing.has(next)) &&
        channel.binding(next) === expected && (!managed || next.live.expires > clock());
    };
    expect(studio && valid(), invalid);
    if (pending.has(id)) throw new SiteError('正在核对站点账号，请稍后重试', 503);
    const previous = [...pages.values()].find(p => p.id === id && p.binding === expected);
    if (previous) return previous.origin;
    if (openingPages.has(expected)) return openingPages.get(expected);
    const open = (async () => {
      const authorize = guard => channel.pageAccess(id, expected, guard);
      await authorize(signal);
      const page = await require('./studio-page.cjs').createPage({
        root: managed?.root || root, ...studio(), station: row.origin, binding: expected,
        authorize, valid, sharedPools: pools, localFixture: !!managed?.localFixture,
      });
      if (!valid()) { page.close(); throw new SiteError(invalid); }
      discardPage(id);
      pages.set(page.origin, { ...page, id });
      return page.origin;
    })();
    openingPages.set(expected, open);
    try { return await open; } finally { openingPages.delete(expected); }
  }

  async function act(payload) {
    const { action, id } = payload || {};
    expect(!closed && typeof action === 'string', invalid);
    if (action === 'list') return snapshot();
    if (action === 'discover') {
      expect(typeof payload.origin === 'string', '请选择站点');
      const candidate = await discover(payload.origin, payload.alias);
      probeVault();
      return { ...snapshot(), candidate };
    }
    const managed = id && cloud()?.row.id === id ? cloud() : undefined;
    if (action === 'check') {
      if (managed) {
        if (!payload.binding || payload.binding === managed.summary.binding) await managed.check();
        return snapshot();
      }
      const selected = id ? [rows.get(id)].filter(Boolean) : [...rows.values()];
      // A denied/locked vault stays quiet until the user selects a site
      // and explicitly retries. Do not erase the saved binding on denial.
      if (id && !payload.background && selected[0]?.sealed && !selected[0].live && vaultReady === false) vaultReady = undefined;
      await Promise.all(selected.map(item => {
        // A denial from the bound page takes precedence over a recent successful read.
        // It must never probe a replacement login or unlock a sealed credential.
        if (payload.binding && (!id || !item.live || payload.binding !== inference.binding(item))) return;
        const age = clock() - workspaceSeen.get(item);
        if (payload.background && !payload.binding && !item.offline && !item.pendingSave && item.live?.expires > clock() + REFRESH_WINDOW &&
            age >= 0 && age < 30) return;
        return check(item);
      }));
      return snapshot();
    }
    const row = managed?.row || rows.get(id) || drafts.get(id);
    expect(row, invalid);
    if (managed) expect(['mount', 'release', 'workspace'].includes(action), invalid);
    if (action === 'mount') {
      const page = await mount(row, payload.binding, managed);
      return { ...snapshot(), page };
    }
    if (action === 'release') {
      const page = pages.get(payload.page);
      if (page?.id === id && page.binding === payload.binding) {
        pages.delete(page.origin);
        page.close();
      }
      return snapshot();
    }
    if (action === 'workspace') {
      // workspace() validates the binding and uses the same authorization gate
      // as page reads. A pending account choice is a pause, not a revocation.
      expect(managed || rows.get(id) === row, invalid);
      const workspace = await (managed?.channel || inference).workspace(payload);
      if (rows.get(id) === row && !row.offline) workspaceSeen.set(row, clock());
      return { ...snapshot(), workspace };
    }
    if (action === 'alias') {
      expect(rows.get(id) === row && !pending.has(id) && !checking.has(id) && row.origin !== officialUrl, invalid);
      write(row, { ...row, alias: label(payload.alias, 50) });
      return snapshot();
    }
    if (action === 'browser') {
      expect(rows.get(id) === row && !row.review, invalid);
      await verify(row);
      expect(rows.get(id) === row, invalid);
      await open(row.origin + '/');
      return snapshot();
    }
    if (action === 'cancel') {
      pending.get(id)?.abort();
      drafts.delete(id);
      return snapshot();
    }
    if (action === 'save' && drafts.has(id) && !pending.has(id)) write(row, row);
    else if (action === 'login') {
      const spaces = await login(row, payload);
      if (spaces) return { ...snapshot(), spaces };
    } else if (rows.has(id) && (action === 'remove' || action === 'logout')) {
      return signOut(row, action === 'remove');
    } else throw new SiteError('不支持的站点操作');
    return snapshot();
  }
  function close() {
    closed = true;
    controller.abort();
    closePages();
    for (const agent of pools.values()) agent.destroy();
    pools.clear();
    drafts.clear();
    rows.clear();
  }
  const inference = relay({
    rows, signal, summary, send, check, clock, profile, renewing: row => renewing.has(row),
  });
  return { act, close, inference, pages, closePages, discardPage };
}

module.exports = { connections, describe };
