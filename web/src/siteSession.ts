import type { AuthUser } from './api/auth';

// Marked by the named HTTPS service before any application store is imported.
// The loopback Web developer build and the desktop Gate do not set this marker.
export const namedSite = typeof document !== 'undefined' &&
  document.querySelector?.('meta[name="tcode-site"]')?.getAttribute('content') === '1';
// Only the desktop's packaged index supplies a host. A normal named site
// neither embeds itself nor sends messages to another window.
const owner = namedSite && typeof window !== 'undefined' && window.parent && window.parent !== window
  ? document.querySelector('meta[name="tcode-studio"]')?.getAttribute('content') || '' : '';
export const installedOwner = /^http:\/\/127\.0\.0\.1:\d{1,5}$/.test(owner) ? owner : '';
// Installed pages cross the desktop's verified transport. Give read-only
// probes one full transport window, still shorter than the 25 s heartbeat.
export const siteReadDeadline = (webMs: number) => AbortSignal.timeout(installedOwner ? 24000 : webMs);
export const tellShell = (event: Record<string, unknown>) => {
  if (installedOwner) window.parent.postMessage(event, installedOwner);
};
type Site = {
  external_identity?: { issuer: string; linked: boolean; external_session: boolean; resources?: boolean; cloud_workspace?: boolean };
  site: true; display_name: string; registration: 'admin' | 'invite'; instance_id: string;
  user?: AuthUser; csrf_token: string; capabilities?: { execution: boolean; chat_guidance?: boolean; schedules: boolean; wiki: boolean; files?: boolean; compute?: boolean; site_mcp?: boolean; site_direct?: boolean };
};
let current: Site | undefined;
// Display only. Fetch and socket destinations always use this page's own origin.
export const siteOrigin = () => installedOwner
  ? document.querySelector('meta[name="tcode-endpoint"]')?.getAttribute('content') || '' : location.origin;
export const siteUser = () => current?.user;
export const siteName = () => cloudWorkspace() ? '官方云端' : current?.display_name;
export const siteRegistration = () => current?.registration;
export const cloudWorkspace = () => current?.external_identity?.cloud_workspace === true;
export const externalIdentity = () => installedOwner && !cloudWorkspace() ? undefined : current?.external_identity;
export const capabilities = () => current?.capabilities;
// The server makes the final decision. Keep hidden services out of dashboard polling too.
export function pageAvailable(page: string) {
  if (!namedSite) return true;
  switch (page) {
    case 'wiki': return !!capabilities()?.wiki;
    case 'scheduled': return !!capabilities()?.schedules;
    case 'mcp': return !!(capabilities()?.compute || capabilities()?.site_direct) || (!!siteUser()?.site_admin && !!capabilities()?.execution);
    default: return ['console', 'jobs', 'structure', 'assets', 'changes', 'research',
      'evidence-library', 'ontology', 'workflow', 'runtime-workflow', 'settings'].includes(page);
  }
}
export const siteScope = () => {
  const user = current?.user;
  return user?.context_version ? JSON.stringify([user.instance_id, user.user_id, user.tenant_id, user.context_version]) : '';
};

// Never hydrate a named site's project, task, prompt or UI state from a shared
// browser profile. The page epoch is immutable and ends on every identity change.
const memory = new Map<string,string>();
const volatile = {
  getItem: (key: string) => memory.get(key) ?? null,
  setItem: (key: string, value: string) => { memory.set(key, value); },
  removeItem: (key: string) => { memory.delete(key); },
};
export const workspaceStorage = () => namedSite ? volatile : localStorage;
export const pageStorage = () => namedSite ? volatile : sessionStorage;

let channel: BroadcastChannel | undefined;
let ended = false;
const ending = new AbortController();
export const leavingSite = () => namedSite && ended;
const CHANGED = 'tcode:contextChanged';
export function contextChanged() {
  try {
    const changed = sessionStorage.getItem(CHANGED) === '1';
    sessionStorage.removeItem(CHANGED);
    return changed;
  } catch { return false; }
}
function shield(message = '') {
  if (message) document.documentElement.dataset.checkingSite = message;
  else delete document.documentElement.dataset.checkingSite;
  document.body.inert = !!message;
}

// The server retires the previous cookie before the browser receives the new
// one. A background 401 in that gap must hide the old view, but reloading it
// immediately would abort the one response carrying the replacement cookie.
let changing: { sent: boolean; stale: boolean } | undefined;
export async function changeSiteSession(update: () => Promise<unknown>): Promise<void> {
  if (!namedSite) { await update(); return; }
  if (changing || ended) throw Error('正在核对账号和空间，请稍候');
  const pending = { sent: false, stale: false };
  changing = pending;
  const timer = window.setTimeout(() => {
    changing = undefined;
    leavePage(false);
  }, 30000);
  try {
    if (current && !current.user) {
      // The anonymous form may outlive its short pre-login cookie or a
      // service restart. Renew only that cookie before sending credentials.
      const before = current;
      const response = await window.fetch('/api/auth/context', { cache: 'no-store' });
      if (!response.ok) throw Error('暂时无法连接站点，请稍后重试。');
      const fresh: Site = await response.json();
      if (ended || pending.stale || before !== current || !fresh.site || fresh.user ||
          fresh.instance_id !== before.instance_id || !fresh.csrf_token) {
        pending.stale = true;
        throw Error('登录状态已变化，请核对当前站点和账号。');
      }
      before.csrf_token = fresh.csrf_token;
    }
    await update();
    leavePage();
  } finally {
    window.clearTimeout(timer);
    changing = undefined;
    if (pending.stale) leavePage(false);
  }
}

export function leavePage(notify = true) {
  if (ended) return;
  if (!notify && changing) {
    changing.stale = true;
    shield('正在核对账号和空间…');
    return;
  }
  ended = true;
  ending.abort();
  memory.clear();
  current = undefined;
  document.documentElement.style.visibility = 'hidden';
  if (notify) channel?.postMessage('changed');
  else {
    try { sessionStorage.setItem(CHANGED, '1'); } catch { /* optional feedback only */ }
  }
  channel?.close();
  if (installedOwner) tellShell({ kind: 'retired' });
  else location.reload();
}

// A restored desktop connection can wake the page before its next scheduled probe.
export let resumeInstalledPage = async () => false;

// Chromium has six HTTP/1 connections to the installed page. A change of
// session can start many sidebar, model and status reads at once. Keep
// slots free for navigation, interactions and the exact task the user chose.
// No response is cached and queued reads remain bound to this document.
function backgroundReads() {
  let active = 0;
  const waiting = new Set<() => void>();
  return async (signal: AbortSignal, send: () => Promise<Response>) => {
    signal.throwIfAborted();
    if (active >= 3) await new Promise<void>((resolve, reject) => {
      const next = () => {
        signal.removeEventListener('abort', abort);
        waiting.delete(next);
        resolve();
      };
      const abort = () => { waiting.delete(next); reject(signal.reason); };
      signal.addEventListener('abort', abort, { once: true });
      waiting.add(next);
    });
    else active++;
    try {
      signal.throwIfAborted();
      return await send();
    } finally {
      const next = waiting.values().next().value;
      if (next) next();
      else active--;
    }
  };
}

export async function startSite() {
  if (!namedSite) return;
  const send = window.fetch.bind(window);
  const initial = await send('/api/auth/context', { redirect: 'error', cache: 'no-store' });
  if (!initial.ok) throw Error();
  const site: Site = await initial.json();
  if (!site.site || !site.csrf_token || !site.instance_id || (installedOwner && !site.user) ||
      (site.user && (!site.user.context_version || site.user.instance_id !== site.instance_id))) throw Error();
  current = site;
  const version = site.user?.context_version;
  const headers = (original?: HeadersInit, write = false) => {
    const values = new Headers(original);
    if (version) values.set('X-TCode-Context-Version', version);
    if (write) values.set('X-TCode-CSRF', site.csrf_token);
    return values;
  };

  const schedule = backgroundReads();
  let outage = 0;
  // One API boundary for all feature modules including uploads, delayed
  // form submits and the single-use socket ticket. Never retry a mutation.
  window.fetch = async (input, init) => {
    const request = input instanceof Request ? input : undefined;
    const url = new URL(request?.url ?? String(input), location.href);
    if (url.origin !== location.origin || !url.pathname.startsWith('/api/')) return send(input, init);
    if (ended || changing?.stale) throw Error('此页面已过期');
    const method = (init?.method || request?.method || 'GET').toUpperCase();
    const write = !['GET', 'HEAD'].includes(method);
    // The capability probe is a background read transported as POST. Do
    // not occupy the last interactive slot or replay any POST on recovery.
    const probe = installedOwner && method === 'POST' && init?.priority === 'low' &&
      url.pathname === '/api/mcp-apps/v1/job-result';
    if (probe && changing) throw Error('此页面已过期');
    if (write && installedOwner && outage) throw new DOMException('连接正在恢复，草稿仍在本页', 'NetworkError');
    if (write && changing) {
      if (changing.sent) throw Error('正在核对账号和空间，请稍候');
      changing.sent = true;
    }
    const signal = init?.signal || request?.signal;
    const bound = signal ? AbortSignal.any([signal, ending.signal]) : ending.signal;
    const dispatch = () => {
      if (ended || changing?.stale || (probe && changing)) throw Error('此页面已过期');
      if (probe && outage) throw new DOMException('连接正在恢复', 'NetworkError');
      return send(input, { ...init, headers: headers(init?.headers || request?.headers, write),
        cache: 'no-store', credentials: 'same-origin', redirect: 'error', signal: bound });
    };
    const background = installedOwner && !write && init?.priority !== 'high' &&
      /^(?:\/api\/(?:agents|skills|models|sessions|workflow|async-completions|symphony|chat|v1\/workbench))(?:\/|$)/.test(url.pathname);
    const result = await (background || probe ? schedule(bound, dispatch) : dispatch());
    if (ended) throw Error('此页面已过期');
    if (result.status === 401 && version) leavePage(false);
    if (result.status === 409 && (await result.clone().json().catch(() => ({}))).code === 'context_changed') {
      leavePage(false);
    }
    return result;
  };
  if (!installedOwner && typeof BroadcastChannel !== 'undefined') {
    channel = new BroadcastChannel('tcode-site-identity');
    channel.onmessage = () => leavePage(false);
  }
  let checking: Promise<void> | undefined;
  let verified = Date.now(), retry = 0;
  function connection(online: boolean) {
    if (ended || ending.signal.aborted || changing?.stale) return;
    if (online) {
      verified = Date.now();
      outage = 0;
      window.clearTimeout(retry); retry = 0;
      shield();
    } else {
      // A Web tab stays shielded until the same identity is verified. On
      // desktop the shell tracks the outage without taking the editor's focus.
      if (!installedOwner) shield('无法确认当前账号。请检查网络，恢复后会自动重试。');
      if (!outage) {
        outage = Date.now();
        if (installedOwner) tellShell({kind: 'unreachable'});
      }
      const stale = Date.now() - outage >= 90000;
      // Retry the identity read only. Never replay a request from the editor.
      if (!retry) retry = window.setTimeout(() => { retry = 0; void verify(); }, stale ? 10000 : 2500);
    }
  }
  async function verify(resuming = false) {
    if (ended || ending.signal.aborted || !version || changing?.stale) return;
    if (resuming && !installedOwner) shield('正在核对当前账号和空间…');
    if (resuming && installedOwner && !outage && Date.now() - verified < 10000) return;
    if (document.hidden || checking) return checking;
    checking = (async () => {
      try {
        const response = await send('/api/auth/me', {
          headers: headers(), cache: 'no-store', redirect: 'error', signal: siteReadDeadline(5000),
        });
        if ([401, 403, 409].includes(response.status)) return leavePage(false);
        if (!response.ok) throw Error();
        if ((await response.json()).user?.context_version !== version) return leavePage(false);
        if (!document.hidden) connection(true);
      } catch {
        connection(false);
      } finally { checking = undefined; }
    })();
    return checking;
  }
  if (installedOwner) resumeInstalledPage = async () => {
    if (outage) await (checking || verify());
    return !outage && !ended && !changing && !document.hidden;
  };
  window.addEventListener('focus', () => void verify(true));
  window.addEventListener('online', () => void verify(true));
  document.addEventListener('visibilitychange', () => void verify(true));
  window.addEventListener('pagehide', () => {
    document.documentElement.style.visibility = 'hidden';
    ending.abort();
  });
  window.addEventListener('pageshow', event => { if (event.persisted) leavePage(false); });
  if (version) {
    const heartbeat = window.setInterval(() => { if (!retry) void verify(); }, installedOwner ? 25000 : 12000);
    ending.signal.addEventListener('abort', () => {
      window.clearTimeout(retry);
      clearInterval(heartbeat);
    }, { once: true });
  }
}

export async function siteRequest<T>(path: string, data?: unknown, method = data ? 'POST' : 'GET'): Promise<T> {
  const response = await fetch('/api/' + path, {
    method, ...(data ? { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) } : {}),
  });
  const result = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : '操作失败，请核对身份和权限');
  return result as T;
}

export async function siteSocket() {
  const { ticket, context_version } = await siteRequest<{ticket: string; context_version: string}>('auth/socket', {});
  if (!ticket || ended || context_version !== siteUser()?.context_version) throw Error('页面身份已变化，请重新连接');
  return ['tcode-v1', ticket];
}
