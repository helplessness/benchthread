import { batch, createSignal, onCleanup, onMount } from 'solid-js';
import { desktop } from './bridge';
import type { Connection } from './SiteConnections';
import type { Location } from '../api/compute';

export type ProjectRef = { workspace_id: string; generation: number };
export type Selection = ProjectRef & { session_id: string };
export type Summary = Selection & { title: string; updated: number; running: boolean };
type Project = ProjectRef & { name: string; sessions: Summary[] };
type Index = { projects: Project[]; compute: boolean; files: boolean };
type Site = Connection & { binding: string; instance: string; subject: NonNullable<Connection['subject']> };
type Group = { site: Connection; data?: Index; error?: string; loading?: boolean; unavailable?: boolean };
type Draft = { draft_id: string; revision: number; text: string };
type Receipt = { request_id?: string; user_message_id?: string; status: 'accepted' | 'unknown' | 'not_found' };
type Message = { id: string; text: string; truncated: boolean; role: 'user' | 'assistant' };
export type Detail = Summary & {
  draft: Draft; job?: string; latest?: Receipt; chat_version: string; messages: Message[]; before: number | null;
  models: { id: string; name: string }[]; model: string;
};
export type View = { site: Site; project: Project; detail: Detail; station: Location };
export type Editor = {
  text: string; base: Draft; model: string; version: string; dirty: boolean; conflict?: string;
  sending?: string; saving?: string; pending?: string; waiting?: boolean; hint?: string;
};

const usable = (site: Connection): site is Site => !!(site.status === 'online' && site.instance && site.binding && site.subject);
export const where = (site: Connection) => site.official ? '官方云端' : (site.alias || site.name || new URL(site.origin).hostname);
export const host = (site: Connection) => new URL(site.origin).host;
export const target = (s: Selection): Selection => ({ workspace_id: s.workspace_id, generation: s.generation, session_id: s.session_id });
const keyOf = (site: Site, s: Selection) => JSON.stringify([site.binding, s.workspace_id, s.generation, s.session_id]);
const locate = (data: Index | undefined, s: Selection) => data?.projects.find(p =>
  p.workspace_id === s.workspace_id && p.generation === s.generation && p.sessions.some(item => item.session_id === s.session_id));
export const title = (s: Summary) => !s.title || s.title === 'New Chat' ? '新会话' : s.title;
export const uid = () => crypto.randomUUID().replace(/-/g, '');

class Unavailable extends Error {
  constructor(message: string, readonly status?: number) { super(message); }
}
export function manage() {
  window.dispatchEvent(new Event('tcode:manage-sites'));
}

export async function request<T>(site: Site, command?: Record<string, unknown>): Promise<T> {
  const result = await desktop?.siteAccount?.({ action: 'workspace', id: site.id, binding: site.binding, command });
  if (!result || result.error || !result.sites?.some(s => usable(s) && s.id === site.id && s.binding === site.binding))
    throw new Unavailable(result?.error || '站点身份已变化，请重新连接', result?.status);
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
  return result;
}

export function createWorkbench() {
  const [groups, setGroups] = createSignal<Group[]>([]);
  const [active, setActive] = createSignal('');
  const [view, setView] = createSignal<View>();
  const [note, setNote] = createSignal('');
  const [navigating, setNavigating] = createSignal('');
  const [panel, setPanel] = createSignal<'chat' | 'files' | 'jobs' | 'research' | 'library' | 'evidence-library' | 'wiki' | 'mcp'>('chat');
  const [collapsed, closeSidebar] = createSignal(0);
  const [edit, redraw] = createSignal(0);
  const editors = new Map<string, Editor>();
  const recent = new Map<string, Selection>();
  const loading = new Map<string, number>();
  const editorKeys = new Map<string, Set<string>>();
  let lifecycle = 0, navigation = 0, serial = 0, reading = 0, closed = false;

  const section = (id: string) => groups().find(g => g.site.id === id);
  const selected = () => section(active());
  const current = (site: Site) => !closed && section(site.id)?.site.binding === site.binding && section(site.id)?.site.status === 'online';
  const isView = (v: View) => current(v.site) && view()?.site.id === v.site.id && view()?.site.binding === v.site.binding &&
    view()?.detail.workspace_id === v.detail.workspace_id && view()?.detail.generation === v.detail.generation &&
    view()?.detail.session_id === v.detail.session_id;
  const editOf = (v: View) => editors.get(keyOf(v.site, v.detail));
  const editor = () => { edit(); const v = view(); return v && editOf(v); };
  const replace = (v: View, fields: Partial<Editor>) => {
    const old = editOf(v);
    if (old && current(v.site)) {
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
    editors.clear(); recent.clear(); editorKeys.clear(); loading.clear();
    setGroups([]);
    void sync();
  }

  function patch(site: Site, changes: Partial<Group>) {
    if (current(site)) setGroups(rows => rows.map(g => g.site.id === site.id ? { ...g, ...changes } : g));
  }

  function fail(site: Site, error: unknown) {
    if (!current(site)) return;
    const message = error instanceof Error ? error.message : '暂时无法连接站点';
    const status = error instanceof Unavailable ? error.status : undefined;
    patch(site, { data: undefined, error: message, loading: false, unavailable: !status || status >= 500 || status === 429 });
    if (error instanceof Unavailable && [401, 403].includes(error.status || 0)) drop(site.binding);
    if (active() === site.id) {
      ++reading;
      batch(() => { setView(); setPanel('chat'); });
    }
    if (error instanceof Unavailable && error.status === 401) void sync(site.id);
  }

  async function refresh(id: string, quiet = false) {
    const group = section(id);
    if (!group || !usable(group.site)) return;
    const site = group.site;
    const index = ++serial;
    loading.set(id, index);
    if (!quiet) patch(site, { loading: true });
    try {
      const data = await request<Index>(site);
      if (!current(site) || index !== loading.get(id)) return;
      patch(site, { data, loading: false, error: '', unavailable: false });
      const v = view();
      if (v && isView(v) && v.site.id === id) {
        if (!locate(data, v.detail)) {
          // Losing one session must not discard unrelated edits on this site.
          const lost = keyOf(site, v.detail);
          editors.delete(lost);
          editorKeys.get(site.binding)?.delete(lost);
          recent.delete(site.binding);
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
        drop(prior.site.binding);
        if (prior.site.id === active()) local();
      } else if (!usable(next) && prior.site.id === active()) setView();
    }
    setGroups(list.map(site => {
      const match = before.find(g => g.site.id === site.id && g.site.binding === site.binding);
      return usable(site) && match ? { ...match, site } : { site };
    }));
    for (const { site } of groups()) {
      if (usable(site) && site.id !== defer && (site.id === check || !section(site.id)?.data)) void refresh(site.id);
    }
  }

  function enter(site: Site, project: Project, detail: Detail) {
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
      setActive(site.id); setView({ site, project, detail, station }); redraw(n => n + 1);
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
        setNote(where(site) + ' · ' + (error instanceof Error ? error.message : '打开失败'));
        void refresh(id);
      }
    } finally { if (seq === navigation) setNavigating(''); }
  }

  async function create(id: string, project?: ProjectRef, name?: string) {
    const group = section(id);
    if (id !== active() || !group?.data || !usable(group.site) || navigating()) return;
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
        ...(older ? { version: v.detail.chat_version, before: v.detail.before } : {}) });
      if (seq !== reading || !isView(v)) return;
      if (older) detail.messages.push(...v.detail.messages);
      else if (detail.chat_version === v.detail.chat_version && detail.running === v.detail.running) {
        detail.before = v.detail.before;
        detail.messages = v.detail.messages;
      }
      const e = editOf(v);
      batch(() => {
        if (e) replace(v, reconcile(e, detail));
        setView({ ...v, detail });
      });
    } catch (error) {
      if (isView(v) && seq === reading) {
        if (older) setNote('历史已更新，请刷新会话。');
        else fail(v.site, error);
      }
    }
  }

  onMount(() => {
    const update = () => { void sync(); };
    const poll = () => {
      for (const g of groups()) if (!g.loading && !g.error && usable(g.site)) void refresh(g.site.id, true);
    };
    update();
    const indexTimer = window.setInterval(poll, 30000);
    let tick = 0, busy = false;
    const viewTimer = window.setInterval(async () => {
      const v = view(), e = editor();
      if (!v || !e || busy || navigating() || e.sending || e.saving || (!v.detail.running && !e.waiting && ++tick % 5)) return;
      busy = true;
      try { await read(v); } finally { busy = false; }
    }, 1600);
    window.addEventListener('tcode:site-connections', update);
    window.addEventListener('focus', poll);
    onCleanup(() => {
      closed = true;
      window.clearInterval(indexTimer); window.clearInterval(viewTimer);
      window.removeEventListener('tcode:site-connections', update);
      window.removeEventListener('focus', poll);
      editors.clear(); recent.clear(); editorKeys.clear();
    });
  });
  return { active, selected, groups, view, note, editor, panel, setPanel, collapsed, navigating,
    isView, local, reset, open, create, refresh, sync, read, replace, editOf, section, setNote };
}

export type Workbench = ReturnType<typeof createWorkbench>;
