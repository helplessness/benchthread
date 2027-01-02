// The typed workspace and backend channels share a verified device binding.
// Neither exposes a generic request, a credential, or the system vault.
const { createHash } = require('node:crypto');
const { SiteError, expect, computeRoute, siteReadTimeout } = require('./site-transport.cjs');

// File, page and model readers must enter the same rotation as the status
// check. Otherwise the latter can invalidate a live request while eligibility is checked.
const REFRESH_WINDOW = 45;
const ROOT = '/api/v1/inference';
const sha = value => createHash('sha256').update(value).digest('hex');
const tag = value => typeof value === 'string' && value.length > 0 && value.length <= 200 &&
  !/[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/u.test(value);

function quota(data) {
  const { percent, low, settling } = data;
  expect(Number.isSafeInteger(percent) && percent >= 0 && percent <= 100 &&
    typeof low === 'boolean' && (!low || percent === 0) && typeof settling === 'boolean');
  return { percent, low, settling };
}

function resourceTerms(value) {
  const result = {};
  if (value.kind === 'compute' && value.shared_credit) {
    expect(value.balance && !value.tokens && value.remaining == null);
    result.balance = quota(value.balance);
  }
  if (value.kind === 'compute' && value.quote) {
    const { basis, ceiling, cost, specification, unit_size, unit_rate } = value.quote;
    const positive = n => Number.isSafeInteger(n) && n > 0 && n <= 1e9;
    expect(positive(ceiling));
    if (basis === 'execution' || basis === 'specification') {
      expect(positive(cost) && cost <= ceiling && (basis !== 'specification' || tag(specification)));
      result.quote = { basis, ceiling, cost, ...(basis === 'specification' && {specification}) };
    } else {
      expect(['quantity', 'cpu_ms', 'gpu_ms'].includes(basis)
        && positive(unit_rate) && unit_rate <= ceiling && positive(unit_size));
      result.quote = { basis, ceiling, unit_size, unit_rate };
    }
  }
  return result;
}

function relay({ rows, summary, check, send, signal, clock, profile, renewing = () => false }) {
  // Short-lived, one-use grants never leave the main process. The backend
  // rechecks the local file versions and user decision after the round trip.
  const grants = new Map();
  const discard = key => {
    const entry = grants.get(key);
    if (entry) { clearTimeout(entry.timer); grants.delete(key); }
  };
  const streams = new Map();

  function detach(id) {
    for (const [key, entry] of grants) if (entry.site === id) discard(key);
    for (const entry of streams.values()) if (entry.site === id) entry.cancel.abort();
  }

  function binding(row) {
    const { origin, id, instance, device, subject } = row;
    return sha(JSON.stringify([profile, origin, id, instance, device, subject?.tenant, subject?.userId]));
  }

  function current(row, guard, accepted = false) {
    guard.throwIfAborted();
    const latest = rows.get(row.id);
    // An unreachable station may still have a valid device binding. Distinguish
    // an offline check from an expired grant without letting a stale request through.
    if (accepted && latest && renewing(latest) && row.live?.expires > clock() &&
        binding(latest) === binding(row)) return row;
    if (latest?.live && binding(latest) === binding(row) && latest.offline)
      throw new SiteError('暂时无法连接站点，请检查网络后重试', 503);
    if (latest?.live && binding(latest) === binding(row)) {
      const state = summary(latest).status;
      if (state === 'authorizing') throw new SiteError('正在核对站点账号，请稍后重试', 503);
      if (state === 'online') return latest;
    }
    throw new SiteError('站点账号已变化，请重新选择模型', 401);
  }

  const eligible = row => row?.subject && !row.review && (row.live || renewing(row));

  async function ready(row, guard, minimum = 5) {
    if (!eligible(row) || !row.device) throw new SiteError('请先登录对应站点', 401);
    const renewAt = Math.max(REFRESH_WINDOW, minimum);
    if (!row.live || row.live.expires <= clock() + renewAt || row.offline) {
      await check(row, renewAt);
      guard.throwIfAborted();
    }
    const latest = current(row, guard);
    if (latest.live.expires <= clock() + minimum) throw new SiteError('授权即将过期，请先续期', 401);
    return latest;
  }

  async function exchange(row, route, guard, options = {}) {
    const read = (!options.body && (!options.method || options.method === 'GET')) ||
      (route === '/api/v1/workbench' && ['jobs', 'review_project', 'storage', 'review_chats'].includes(options.body?.action));
    for (let attempt = 0; ; ++attempt) {
      let value;
      try {
        value = await send(row.origin, route, { ...options, bearer: row.live.access, signal: guard });
      } catch (error) {
        guard.throwIfAborted();
        const next = rows.get(row.id);
        if (attempt || error.status !== 401 || !eligible(next) || binding(next) !== binding(row) ||
            next.live?.access === row.live.access) throw error;
        // Late reply for an older access token. Never replay a mutation.
        row = await ready(next, guard);
        if (!read) throw new SiteError('登录已续期，请核对操作结果', 503);
        continue;
      }
      const next = rows.get(row.id);
      if (next && renewing(next) && binding(next) === binding(row)) await check(next);
      current(row, guard);
      return value;
    }
  }

  function identity(row) {
    const { alias, name, origin, official } = summary(row);
    return { site: row.id, origin, official, label: official ? '官方云端' : alias || name || new URL(origin).hostname,
      account: row.subject.email, tenant: row.subject.tenant, binding: binding(row), instance: row.instance };
  }

  function model(row, item) {
    const { id, name, version, inputs, recipient, tools, streaming, purpose } = item || {};
    expect(tag(id) && tag(name) && tag(recipient) && /^sha256:[a-f0-9]{64}$/.test(version) &&
      typeof tools === 'boolean' && purpose === 'chat' && streaming === true &&
      Array.isArray(inputs) && inputs.includes('text') && inputs.every(v => v === 'text' || v === 'png'));
    const selection = [binding(row), id, version, recipient, name, tools, inputs];
    let catalog;
    if (item.catalog !== undefined) {
      const value = item.catalog;
      expect(value && /^sha256:[a-f0-9]{64}$/.test(value.ref) && tag(value.label) && tag(value.product)
        && tag(value.payer)
        && [value.version, value.revision, value.expires_at].every(
          n => Number.isSafeInteger(n) && n > 0));
      const { ref, product, label, version, revision, payer, expires_at } = value;
      catalog = { ref, product, label, version, revision, payer, expires_at };
      if (value.binding_label !== undefined) {
        expect(tag(value.binding_label));
        catalog.binding_label = value.binding_label;
      }
      if (value.reasoning !== undefined) {
        const { efforts, default: level } = value.reasoning || {};
        const supported = ['none','minimal','low','medium','high','xhigh'];
        expect(Array.isArray(efforts) && efforts.length <= supported.length && efforts.includes(level) &&
          new Set(efforts).size === efforts.length && efforts.every(e => supported.includes(e)));
        catalog.reasoning = { efforts, default: level };
      }
      // A payer, version or entitlement change requires a fresh selection.
      selection.push(ref, product, catalog.binding_label ?? label, version, revision, payer, expires_at);
    }
    const ref = 'site:' + sha(JSON.stringify(selection));
    return { ...identity(row), ref, id, version, name, inputs, recipient, tools, ...(catalog && { catalog }) };
  }

  async function list(row, guard) {
    row = await ready(row, guard);
    const data = await exchange(row, ROOT + '/models', guard);
    expect(data.instance_id === row.instance && Array.isArray(data.models) && data.models.length <= 64);
    const models = data.models.map(item => model(row, item));
    expect(new Set(models.map(m => m.id)).size === models.length);
    return data.balance ? { models, balance: quota(data.balance) } : { models };
  }

  async function run(command, frame, abort) {
    const guard = AbortSignal.any([signal, abort]);
    const { action, target, rid, body } = command;
    // File transfers share the authenticated connection, not the model or
    // browser session. Only this closed set of member actions may cross it.
    if (action === 'compute-sites') {
      return [...rows.values()].filter(eligible)
        .map(row => ({ ...identity(row), user: row.subject.userId }));
    }
    if (action === 'file-sites') {
      return [...rows.values()].filter(eligible).map(identity);
    }
    if (action === 'file' || action === 'compute') {
      const { op, fragment } = command;
      const route = action === 'compute' ? '/api/v1/compute/' + op : '/api/v1/space/' + op;
      if (action === 'compute') expect(typeof op === 'string' && body == null && computeRoute(route, 'GET'));
      else expect(['open', 'stat', 'list', 'reserve', 'part', 'seal', 'abandon', 'delete',
        'receipt', 'read', 'verify'].includes(op));
      const candidate = rows.get(target?.site);
      if (!candidate || binding(candidate) !== target?.binding) throw new SiteError('站点身份已变化', 409);
      const station = await ready(candidate, guard);
      const payload = op === 'part' ? { header: fragment, bytes: Buffer.from(body, 'base64') } : body;
      if (action === 'file') expect(payload && typeof payload === 'object');
      const cancel = new AbortController();
      const key = Symbol();
      streams.set(key, { site: station.id, cancel });
      try {
        return await exchange(station, route, AbortSignal.any([guard, cancel.signal]), { body: payload });
      } finally { streams.delete(key); }
    }
    if (action === 'models') {
      // An explicit catalog preview must not touch accounts in another tab.
      expect(command.official === undefined || typeof command.official === 'boolean');
      const candidates = [...rows.values()].filter(row => eligible(row) &&
        (command.official === undefined || !!summary(row).official === command.official));
      return Promise.all(candidates.map(async row => {
        try {
          return { ...identity(row), ...await list(row, guard) };
        } catch (e) {
          return { site: row.id, origin: row.origin, official: !!summary(row).official, label: summary(row).alias || row.name, models: [],
            error: e.status === 401 ? 'credential_expired' : e.status === 403 ? 'authorization_revoked' : 'unavailable' };
        }
      }));
    }
    const row = rows.get(target?.site);
    if (!row || binding(row) !== target?.binding || model(row, { ...target, streaming: true, purpose: 'chat' }).ref !== target.ref)
      throw new SiteError('原站点身份或模型已变更', 409);
    if (action === 'check') {
      if (!(await list(row, guard)).models.some(item => item.ref === target.ref))
        throw new SiteError('站点授权或模型版本已变化', 403);
      return true;
    }
    expect(typeof rid === 'string' && /^[a-f0-9]{32}$/.test(rid));
    const path = ROOT + '/requests/' + rid;
    if (action === 'status' || action === 'cancel') {
      const live = await ready(row, guard);
      const stop = action === 'cancel';
      const reply = await exchange(live, path + (stop ? '/cancel' : ''), guard, {
        method: stop ? 'POST' : 'GET',
      });
      expect(reply.inference_id === rid && reply.model === target.id && reply.version === target.version);
      return reply;
    }
    const key = row.id + ':' + rid;
    if (streams.has(key)) throw new SiteError('请求已受理', 409);
    if (action === 'authorize') {
      const { signature } = command;
      expect(typeof signature === 'string' && /^sha256:[a-f0-9]{64}$/.test(signature));
      const live = await ready(row, guard, 210);
      const bearer = live.live.access;
      const permit = await send(row.origin, ROOT + '/authorize', {
        body: { inference_id: rid, model: target.id, version: target.version, purpose: 'chat',
          profile: 'jcs-v1', digest: signature, ...(target.catalog && { catalog_ref: target.catalog.ref }) },
        bearer, signal: guard,
      });
      const latest = current(live, guard);
      if (latest.live.access !== bearer) throw new SiteError('授权已更新，请重新确认', 409);
      if (permit.receipt) return { prior: true };
      expect(permit.inference_id === rid && typeof permit.permit === 'string' && /^[A-Za-z0-9_-]{43}$/.test(permit.permit));
      if (grants.has(key) || streams.has(key) || grants.size >= 32) throw new SiteError('请核对原请求', 409);
      const timer = setTimeout(() => discard(key), 40000);
      timer.unref();
      grants.set(key, { site: row.id, ref: target.ref, signature, bearer, permit: permit.permit, timer });
      return { prior: false };
    }
    expect(action === 'send' && typeof body === 'string' && Buffer.byteLength(body) <= 3 * 1024 * 1024);
    const grant = grants.get(key);
    discard(key);
    const live = current(row, guard);
    if (!grant || live.live.access !== grant.bearer || grant.ref !== target.ref || grant.signature !== 'sha256:' + sha(body))
      throw new SiteError('授权或请求已变化，请重新确认', 409);
    const data = JSON.parse(body);
    expect(data.inference_id === rid && data.model === target.id && data.version === target.version &&
      data.purpose === 'chat' && data.profile === 'jcs-v1');
    const cancel = new AbortController();
    streams.set(key, { site: row.id, cancel });
    try {
      const response = await send(row.origin, ROOT + '/requests', {
        body, bearer: grant.bearer, signal: AbortSignal.any([guard, cancel.signal]),
        stream: { permit: grant.permit, frame(value) { current(live, guard, true); frame(value); } },
      });
      current(live, guard, true);
      expect(!response || response.receipt);
      return { prior: !!response };
    } finally {
      streams.delete(key);
    }
  }
  async function workspace({ id, binding: expected, command }) {
    const api = require('./site-workbench.cjs');
    const original = rows.get(id);
    if (!eligible(original) || binding(original) !== expected) throw new SiteError('站点账号已变化，请重新选择', 409);
    const key = Symbol();
    const cancel = new AbortController();
    const body = api.command(command);
    const guards = [signal, cancel.signal];
    if (body?.action === 'jobs') guards.push(AbortSignal.timeout(siteReadTimeout(new URL(original.origin).hostname)));
    const guard = AbortSignal.any(guards);
    try {
      const row = await ready(original, guard, 20);
      streams.set(key, { site: row.id, cancel });
      const data = await exchange(row, api.ROUTE, guard, { body });
      return api.projectReply(data, body, row);
    } catch (error) {
      throw api.friendly(error, body);
    } finally {
      streams.delete(key);
    }
  }
  // Main-process only. Never returned over IPC or through the model channel.
  async function pageAccess(id, expected, guard) {
    const candidate = rows.get(id);
    if (!eligible(candidate) || binding(candidate) !== expected) throw new SiteError('本站登录已变化', 401);
    const row = await ready(candidate, guard);
    if (binding(row) !== expected) throw new SiteError('本站登录已变化', 401);
    return row.live.access;
  }
  return { run, detach, binding, workspace, pageAccess };
}

module.exports = { relay, REFRESH_WINDOW, resourceTerms, quota };
