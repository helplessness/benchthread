import { batch, createSignal, onCleanup, onMount } from 'solid-js';
import { desktop } from './bridge';
import type { Connection } from './SiteConnections';
import type { Location } from '../api/compute';

export type ProjectRef = { workspace_id: string; generation: number };
export type Selection = ProjectRef & { session_id: string };
export type Summary = Selection & { title: string; updated: number; running: boolean; state?: 'active' | 'attention' | 'completed' | 'idle' };
export type Project = ProjectRef & { name: string; sessions: Summary[] };
type Index = { projects: Project[]; compute: boolean; files: boolean };
type Site = Connection & { binding: string; instance: string; subject: NonNullable<Connection['subject']> };
type Recovery = { attempt: number; due: number; until: number };
type Group = { site: Connection; recovery?: Recovery; data?: Index; error?: string; loading?: boolean; unavailable?: boolean };
type Draft = { draft_id: string; revision: number; text: string };
type Receipt = { request_id?: string; user_message_id?: string; status: 'accepted' | 'unknown' | 'not_found' };
export type SiteMessage = { id: string; created_at?: number; text: string; truncated: boolean; role: 'user' | 'assistant' };
export type Detail = Summary & {
  controls?: { turn: string; guidance: boolean };
  page?: string; unchanged?: boolean; draft: Draft; job?: string; latest?: Receipt; chat_version: string; messages: SiteMessage[]; before: number | null;
  models: { id: string; name: string }[]; model: string;
};
export type View = { site: Site; project: Project; detail: Detail; station: Location };
export type Guide = { text: string; turn: string; id: string; mode: 'steer' | 'queue'; status: 'staged' | 'sending' | 'unknown' | 'accepted' };
export type Editor = {
  guide?: Guide; stopping?: string;
  text: string; base: Draft; model: string; version: string; dirty: boolean; conflict?: string;
  sending?: string; saving?: string; pending?: string; waiting?: boolean; hint?: string;
};

const usable = (site: Connection): site is Site => !!(site.status === 'online' && site.instance && site.binding && site.subject);
export const where = (site: Connection) => site.official ? '官方云端' : (site.alias || site.name || new URL(site.origin).hostname);
export const host = (site: Connection) => new URL(site.origin).host;
export const target = (s: Selection): Selection => ({ workspace_id: s.workspace_id, generation: s.generation, session_id: s.session_id });
const networkPause = (site: Connection) => !!site.binding && (site.status === 'checking' ||
  (site.status === 'offline' && site.retryable === true));
const keyOf = (site: Site, s: Selection) => JSON.stringify([site.binding, s.workspace_id, s.generation, s.session_id]);
const locate = (data: Index | undefined, s: Selection) => data?.projects.find(p =>
  p.workspace_id === s.workspace_id && p.generation === s.generation && p.sessions.some(item => item.session_id === s.session_id));
export const title = (s: Summary) => !s.title || s.title === 'New Chat' ? '新会话' : s.title;
export const uid = () => crypto.randomUUID().replace(/-/g, '');

class Unavailable extends Error {
  constructor(message: string, readonly status?: number, readonly retryable = false) { super(message); }
}
export function manage() {
  window.dispatchEvent(new Event('tcode:manage-sites'));
}

export async function request<T>(site: Site, command?: Record<string, unknown>): Promise<T> {
  const result = await desktop?.siteAccount?.({ action: 'workspace', id: site.id, binding: site.binding, command });
  if (!result || result.error || !result.sites?.some(s => usable(s) && s.id === site.id && s.binding === site.binding))
    throw new Unavailable(result?.error || '站点身份已变化，请重新连接', result?.status, result?.retryable === true);
  return result.workspace as T;
}

export function reconcile(editor: Editor, next: Detail): Editor {
  const result = { ...editor };
  const saved = next.draft;
  if (result.pending && next.latest?.status === 'accepted' && next.latest.request_id === result.pending) {
    result.text = '';
    result.dirty = false;
    result.pending = undefined;
    result.hint = '消息已送达';
    result.waiting = true;
  }
  if (saved.revision !== result.base.revision && !result.saving) {
    if (!result.dirty && !result.pending) {
      result.base = saved;
      result.text = saved.text;
    } else result.conflict = '本站草稿已更新，已保留当前文字。';
  }
  if (result.version !== next.chat_version && !result.sending) {
    if (result.dirty && !result.pending) result.conflict = '另一端更新了会话，请核对后继续。';
    else result.version = next.chat_version;
  }
  if (result.model && !next.models.some(m => m.id === result.model)) {
    result.model = '';
    result.hint = '本站模型已变化，请重新选择';
  }
  if (result.waiting && !next.running) result.waiting = false;
  if (result.stopping && next.controls?.turn !== result.stopping) result.stopping = undefined;
  return result;
}

export function createWorkbench() {
  const [groups, setGroups] = createSignal<Group[]>([]);
  const [active, setActive] = createSignal('');
  const [view, setView] = createSignal<View>();
  const [note, setNote] = createSignal('');
  const [navigating, setNavigating] = createSignal('');
  const [panel, setPanel] = createSignal<'chat' | 'files' | 'jobs' | 'research' | 'library' | 'evidence-library' | 'wiki' | 'mcp'>('chat');
  const [inspector, setInspector] = createSignal<'info' | 'sides' | 'files'>('info');
  const [reveal, revealInspector] = createSignal(0);
  const inspect = (tab: ReturnType<typeof inspector>) => {
    setInspector(tab); revealInspector(n => n + 1);
  };
  const [collapsed, closeSidebar] = createSignal(0);
  const [edit, redraw] = createSignal(0);
  const editors = new Map<string, Editor>();
  const refreshing = new Map<string, Promise<Index | undefined>>();
  const recovering = new Set<string>();
  const recent = new Map<string, Selection>();
  const loading = new Map<string, number>();
  const editorKeys = new Map<string, Set<string>>();
  let lifecycle = 0, navigation = 0, serial = 0, reading = 0, closed = false;

  const section = (id: string) => groups().find(g => g.site.id === id);
  const selected = () => section(active());
  const bound = (site: Site) => !closed && section(site.id)?.site.binding === site.binding;
  const current = (site: Site) => bound(site) && section(site.id)?.site.status === 'online';
  const reconnecting = () => !!selected()?.recovery;
  const isView = (v: View) => current(v.site) && view()?.site.id === v.site.id && view()?.site.binding === v.site.binding &&
    view()?.detail.workspace_id === v.detail.workspace_id && view()?.detail.generation === v.detail.generation &&
    view()?.detail.session_id === v.detail.session_id;
  const editOf = (v: View) => editors.get(keyOf(v.site, v.detail));
  const editor = () => { edit(); const v = view(); return v && editOf(v); };
  const replace = (v: View, fields: Partial<Editor>) => {
    const old = editOf(v);
    if (old && bound(v.site)) {
      editors.set(keyOf(v.site, v.detail), { ...old, ...fields });
      redraw(n => n + 1);
    }
  };

  function drop(binding?: string) {
    if (!binding) return;
    for (const k of editorKeys.get(binding) || []) editors.delete(k);
    editorKeys.delete(binding);
    recent.delete(binding);
  }

  function local() {
    ++navigation; ++reading;
    batch(() => {
      setActive(''); setView(); setNavigating(''); setNote(''); setPanel('chat'); closeSidebar(n => n + 1);
    });
  }

  function reset() {
    local();
    editors.clear(); recent.clear(); editorKeys.clear(); loading.clear(); refreshing.clear();
    setGroups([]);
    void sync();
  }

  function patch(site: Site, changes: Partial<Group>) {
    if (current(site)) setGroups(rows => rows.map(g => g.site.id === site.id ? { ...g, ...changes } : g));
  }

  // A transient failure never grants access. Freeze this view, retain only its
  // already-visible content for a bounded interval and refresh the exact subject.
  function interrupted(g: Group): Group {
    const attempt = (g.recovery?.attempt || 0) + 1;
    const now = Date.now();
    const until = Math.min(g.recovery?.until ?? now + 60000, g.site.validUntil ?? now);
    const due = now + Math.min(30000, 1500 * 2 ** Math.min(5, attempt - 1));
    return { ...g, loading: false, unavailable: true, error: '', recovery: { attempt, due, until } };
  }

  function fail(site: Site, error: unknown) {
    if (!current(site)) return;
    const message = error instanceof Error ? error.message : '暂时无法连接站点';
    const status = error instanceof Unavailable ? error.status : undefined;
    if (error instanceof Unavailable && error.retryable) {
      patch(site, interrupted(section(site.id)!));
      if (site.id === active() && panel() !== 'chat') setPanel('chat');
      return;
    }
    loading.delete(site.id);
    patch(site, { data: undefined, error: message, recovery: undefined, loading: false, unavailable: true });
    if (status === 401 || status === 403) drop(site.binding);
    if (active() === site.id) {
      ++reading; ++navigation;
      batch(() => { setView(); setPanel('chat'); setNavigating(''); });
    }
    if (status === 401) void sync(site.id, site.id);
  }

  function refresh(id: string, quiet = false) {
    const binding = section(id)?.site.binding;
    if (!binding) return Promise.resolve(undefined);
    const inFlight = refreshing.get(binding);
    if (inFlight) return inFlight;
    const job = loadIndex(id, quiet).finally(() => {
      if (refreshing.get(binding) === job) refreshing.delete(binding);
    });
    refreshing.set(binding, job);
    return job;
  }

  async function loadIndex(id: string, quiet: boolean) {
    const group = section(id);
    if (!group || !usable(group.site)) return;
    const site = group.site;
    const index = ++serial;
    loading.set(id, index);
    if (!quiet) patch(site, { loading: true });
    try {
      const data = await request<Index>(site);
      if (!current(site) || index !== loading.get(id)) return;
      const visible = active() === id && recent.has(site.binding);
      // A catalog alone is not proof that the selected session is readable.
      const pending = visible ? section(id)?.recovery : undefined;
      if (!pending) patch(site, { data, loading: false, error: '', unavailable: false, recovery: undefined });
      else patch(site, { data, loading: false });
      const v = view();
      if (v && isView(v) && v.site.id === id) {
        if (!locate(data, v.detail)) {
          // Losing one session must not discard unrelated edits on this site.
          const lost = keyOf(site, v.detail);
          editors.delete(lost);
          editorKeys.get(site.binding)?.delete(lost);
          recent.delete(site.binding);
          patch(site, { recovery: undefined, unavailable: false });
          setView(); setPanel('chat'); setNote('原会话已关闭或不可访问，请重新选择。');
        }
        if ((panel() === 'files' && !data.files) || ((panel() === 'jobs' || panel() === 'mcp') && !data.compute)) setPanel('chat');
      }
      return data;
    } catch (error) {
      if (index === loading.get(id)) fail(site, error);
    }
  }

  async function sync(check = '', defer = '') {
    const seq = ++lifecycle;
    const result = await desktop?.siteAccount?.({ action: check ? 'check' : 'list', id: check }).catch(() => undefined);
    if (closed || lifecycle !== seq) return;
    const list = result?.sites ?? [];
    const before = groups();
    for (const prior of before) {
      const next = list.find(s => s.id === prior.site.id);
      if (!next || next.binding !== prior.site.binding || next.status === 'review' || next.status === 'reauth') {
        loading.delete(prior.site.id);
        drop(prior.site.binding);
        if (prior.site.id === active()) local();
      } else if (!usable(next) && prior.site.id === active() && !networkPause(next)) setView();
    }
    setGroups(list.map(site => {
      const match = before.find(g => g.site.id === site.id && g.site.binding === site.binding);
      if (match && networkPause(site)) return match.recovery ? { ...match, site } : interrupted({ ...match, site });
      return usable(site) && match ? { ...match, site } : { site };
    }));
    for (const { site, recovery } of groups()) {
      if (!recovery && usable(site) && site.id !== defer && (site.id === check || !section(site.id)?.data)) void refresh(site.id);
    }
  }

  function enter(site: Site, project: Project, detail: Detail) {
    patch(site, { recovery: undefined, loading: false, unavailable: false, error: '' });
    const key = keyOf(site, detail);
    const old = editors.get(key);
    const fresh = { text: detail.draft.text, base: detail.draft, model: detail.model, dirty: false, version: detail.chat_version };
    editors.set(key, old ? reconcile(old, detail) : fresh);
    if (!editorKeys.has(site.binding)) editorKeys.set(site.binding, new Set());
    editorKeys.get(site.binding)!.add(key);
    recent.set(site.binding, target(detail));
    const station = { site: site.id, binding: site.binding, account: site.subject.email, tenant: site.subject.tenant,
      origin: site.origin, instance: site.instance, label: where(site) };
    ++reading;
    batch(() => {
      setInspector('info'); setActive(site.id); setView({ site, project, detail, station }); redraw(n => n + 1);
      setPanel('chat'); setNote(''); closeSidebar(n => n + 1);
    });
  }

  async function open(id: string, item?: Selection) {
    if (!item && navigating() === id) return;
    const seq = ++navigation;
    let entry = section(id);
    if (entry?.site.status === 'offline' || entry?.site.status === 'checking') {
      const old = entry.site.binding;
      setNavigating(id);
      try {
        await sync(id, id);
        if (seq !== navigation) return;
        entry = section(id);
        if (entry?.site.status === 'offline' || entry?.site.status === 'checking') {
          setNote('暂时无法连接' + where(entry.site) + '，请稍后重试。');
          return;
        }
        // A reconnect must not carry a selection into a different account.
        if (!entry || (old && entry.site.binding !== old)) {
          setNote('站点账号已变更，请重新选择。');
          return;
        }
      } finally { if (seq === navigation) setNavigating(''); }
    }
    if (!entry || !usable(entry.site)) { manage(); return; }
    const site = entry.site;
    setNavigating(id);
    setNote('');
    try {
      const data = entry.data || await refresh(id);
      if (!current(site) || navigation !== seq) return;
      if (!data) {
        if (active() !== id) setNote([where(site), host(site), section(id)?.error || '暂时无法打开，请稍后重试'].join(' · '));
        return;
      }
      const last = recent.get(site.binding);
      const selection = item || (last && locate(data, last) ? last : data.projects.flatMap(p => p.sessions)
        .sort((a, b) => b.updated - a.updated)[0]);
      if (!selection) {
        setView(); setActive(id); setPanel('chat'); return;
      }
      const project = locate(data, selection);
      if (!project) throw Error('项目已变化，请重新选择。');
      const detail = await request<Detail>(site, { action: 'read', ...target(selection) });
      if (current(site) && seq === navigation && locate(section(id)?.data, detail)) enter(site, project, detail);
    } catch (error) {
      if (current(site) && navigation === seq) {
        if (error instanceof Unavailable && (error.retryable || error.status === 401 || error.status === 403)) {
          fail(site, error);
          if (!error.retryable) return;
        }
        setNote(where(site) + ' · ' + (error instanceof Error ? error.message : '打开失败'));
        if (!section(id)?.recovery) void refresh(id);
      }
    } finally { if (seq === navigation) setNavigating(''); }
  }

  async function create(id: string, project?: ProjectRef, name?: string) {
    const group = section(id);
    if (!group?.data || group.recovery || !usable(group.site) || navigating()) return;
    const site = group.site;
    const seq = ++navigation;
    setNavigating(id); setNote('');
    let accepted = false;
    try {
      if (!project && name?.trim()) {
        const result = await request<{ workspace_id: string }>(site, { action: 'project', name: name.trim() });
        accepted = true;
        const data = await refresh(id);
        project = data?.projects.find(p => p.workspace_id === result.workspace_id);
        if (!project && current(site) && navigation === seq) setNote(where(site) + ' · 项目已创建，请刷新列表后打开。');
      }
      if (!project || !current(site) || navigation !== seq) return;
      const created = await request<Summary>(site, { action: 'create', workspace_id: project.workspace_id,
        generation: project.generation, operation_id: uid() });
      const data = await refresh(id);
      if (data && current(site) && seq === navigation) await open(id, created);
    } catch (error) {
      if (!current(site) || navigation !== seq) return;
      if (error instanceof Unavailable && !error.status) {
        // A lost create response may already have committed. Reconcile via
        // the ordinary read-only list; never issue another create here.
        setNote(where(site) + (accepted ? ' · 项目已创建，会话状态待核实。' : ' · 未收到创建回执。') +
          '请先核对列表，避免重复新建。');
        await refresh(id);
      } else setNote(where(site) + ' · ' + (error instanceof Error ? error.message : '新建失败'));
    } finally { if (navigation === seq) setNavigating(''); }
  }

  async function read(v: View, older = false) {
    if (!isView(v)) return;
    const seq = ++reading;
    try {
      const detail = await request<Detail>(v.site, { action: 'read', ...target(v.detail),
        ...(older ? { version: v.detail.chat_version, before: v.detail.before } : v.detail.page ? { known: v.detail.page } : {}) });
      if (seq !== reading || !isView(v)) return;
      if (older) {
        detail.messages.push(...v.detail.messages);
        detail.page = v.detail.page;
      } else if (detail.unchanged && detail.page === v.detail.page) {
        detail.before = v.detail.before;
        detail.unchanged = false;
        detail.messages = v.detail.messages;
      }
      const e = editOf(v);
      batch(() => {
        if (e) replace(v, reconcile(e, detail));
        patch(v.site, { recovery: undefined, loading: false, unavailable: false, error: '' });
        setView({ ...v, detail });
      });
    } catch (error) {
      if (isView(v) && seq === reading) {
        if (older) setNote('历史已更新，请刷新会话。');
        else fail(v.site, error);
      }
    }
  }

  // Do not enqueue operations here. Network restoration may only reconcile
  // the index and previously selected session, never a send, create or decision.
  async function reconnect(id: string) {
    const prior = section(id)?.site;
    if (!prior || recovering.has(id) || closed) return;
    recovering.add(id);
    const nav = navigation;
    try {
      if (!usable(prior)) await sync(id, id);
      const site = section(id)?.site;
      if (!site || closed || (prior.binding && site.binding !== prior.binding)) return;
      if (!usable(site)) {
        setGroups(rows => rows.map(g => g.site.id === id && g.recovery ? interrupted(g) : g));
        return;
      }
      const data = await refresh(id);
      if (!data || !current(site) || nav !== navigation || active() !== id || navigating()) return;
      const v = view();
      if (v && isView(v)) {
        await read(v);
        return;
      }
      const last = recent.get(site.binding);
      if (last && locate(data, last)) await open(id, last);
      else patch(site, { recovery: undefined, unavailable: false });
    } finally { recovering.delete(id); }
  }

  onMount(() => {
    const update = () => { void sync(); };
    const poll = () => {
      if (document.hidden) return;
      for (const g of groups()) if (!g.loading && !g.error && !g.recovery && usable(g.site)) void refresh(g.site.id, true);
    };
    function checkRecovery(immediate = false) {
      const now = Date.now();
      for (const g of groups()) {
        if (!g.recovery) continue;
        const { site, recovery } = g;
        if (recovery.until <= now && (g.data || (site.id === active() && view()))) {
          if (active() === site.id) { ++reading; setView(); setPanel('chat'); }
          setGroups(rows => rows.map(row => row === g ? { ...row, data: undefined } : row));
        }
        if (!document.hidden && !navigating() && (immediate || now >= recovery.due)) void reconnect(site.id);
      }
    }
    const online = () => checkRecovery(true);
    const resume = () => { if (!document.hidden) { checkRecovery(); poll(); } };
    update();
    const indexTimer = window.setInterval(poll, 30000);
    let tick = 0, busy = false;
    const viewTimer = window.setInterval(async () => {
      checkRecovery();
      const v = view(), e = editor();
      if (document.hidden || !v || !e || busy || navigating() || reconnecting() || e.sending || e.saving ||
          (!v.detail.running && !e.waiting && ++tick % 5)) return;
      busy = true;
      try { await read(v); } finally { busy = false; }
    }, 1600);
    window.addEventListener('tcode:site-connections', update);
    window.addEventListener('online', online);
    window.addEventListener('focus', resume);
    document.addEventListener('visibilitychange', resume);
    onCleanup(() => {
      closed = true;
      window.clearInterval(indexTimer); window.clearInterval(viewTimer);
      window.removeEventListener('tcode:site-connections', update);
      window.removeEventListener('online', online);
      window.removeEventListener('focus', resume);
      document.removeEventListener('visibilitychange', resume);
      editors.clear(); recent.clear(); editorKeys.clear(); refreshing.clear();
    });
  });
  return { inspector, setInspector, inspect, reveal, active, selected, groups, view, note, editor, panel, setPanel, collapsed, navigating,
    isView, local, reset, fail, reconnecting, reconnect, open, create, refresh, sync, read, replace, editOf, section, setNote };
}

export type Workbench = ReturnType<typeof createWorkbench>;
