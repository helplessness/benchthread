import { batch, createSignal, onCleanup, onMount } from 'solid-js';
import { setSwitchingSession, type SessionCommand } from '../components/sessionSources';
import { desktop } from './bridge';
import type { FolderView } from '../utils/sessionWorkspaces';
import type { Connection } from './SiteConnections';

export type ProjectRef = { workspace_id: string; generation: number };
export type Selection = ProjectRef & { session_id: string };
export type Summary = Selection & { title: string; updated: number; running: boolean; outcome?: string; state?: 'active' | 'attention' | 'completed' | 'idle' };
export type Project = ProjectRef & { name: string; folder?: FolderView; sessions: Summary[] };
export type DeletedProject = ProjectRef & { name: string; folder?: FolderView; status?: 'purging' | 'purge_failed'; confirmation_token?: string };
type Index = { projects: Project[]; deleted?: DeletedProject[] };

// The installed Web directory is loaded once. A new folder or renamed alias
// needs a refresh, but opening a task or changing session order must not.
function directoryChanged(before: Index, after: Index) {
  if (before.projects.length !== after.projects.length) return true;
  const prior = new Map(before.projects.map(project => [project.workspace_id, project]));
  return after.projects.some(project => {
    const row = prior.get(project.workspace_id);
    return !row || row.generation !== project.generation || row.name !== project.name ||
      row.folder?.alias !== project.folder?.alias;
  });
}
export type Site = Connection & { binding: string; instance: string; subject: NonNullable<Connection['subject']> };
type Group = { site: Connection; data?: Index; error?: string; loading?: boolean; locked?: boolean; recovery?: { due: number; attempt: number; fallbackExpiry: number } };
type View = { site: Site; project: Project; detail: Summary };
type Frame = { site: Site; url: string; window?: Window; restoreEditor?: boolean; pages?: string[]; ready: boolean; unsent?: boolean };
export const usable = (site: Connection): site is Site => !!(site.status === 'online' && site.instance && site.binding && site.subject);
export const where = (site: Connection) => site.official ? '官方云端' : site.alias || site.name || new URL(site.origin).hostname;
export const host = (site: Connection) => new URL(site.origin).host;
export const manage = () => window.dispatchEvent(new Event('tcode:manage-sites'));
const target = (s: Selection) => ({ workspace_id: s.workspace_id, generation: s.generation, session_id: s.session_id });
const locate = (data: Index | undefined, s: Selection) => data?.projects.find(p =>
  p.workspace_id === s.workspace_id && p.generation === s.generation && p.sessions.some(item => item.session_id === s.session_id));

// Same sorted, scalar-only create command as server/workbench.py. A hash is
// only a lookup key: the caller still needs the current owner's verified list.
async function createdSession(site: Site, project: ProjectRef, operation_id: string, data?: Index) {
  const { workspace_id, generation } = project;
  const entries = data?.projects.find(p => p.workspace_id === workspace_id && p.generation === generation);
  if (!entries || !site.subject.userId) return;
  const key = JSON.stringify([site.instance, site.subject.userId, site.subject.tenant,
    { action: 'create', generation, operation_id, workspace_id }]);
  const hash = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(key));
  const id = 'site-' + Array.from(new Uint8Array(hash), b => b.toString(16).padStart(2, '0')).join('');
  return entries.sessions.find(item => item.session_id === id);
}

export async function request<T>(site: Site, command?: Record<string, unknown>): Promise<T> {
  const result = await desktop?.siteAccount?.({ action: 'workspace', id: site.id, binding: site.binding, command });
  if (!result || result.error || !result.sites?.some(s => s.id === site.id && s.binding === site.binding))
    throw Object.assign(Error(result?.error || '站点身份已变化，请重新连接'), { status: result?.status, retryable: result?.retryable });
  return result.workspace as T;
}

// The shell owns navigation and the multi-site index only. Messages, writes,
// drafts, collaboration, files and jobs are managed by the actual Web app.
export function createWorkbench(openTaskBoard?: () => void) {
  const [groups, setGroups] = createSignal<Group[]>([]);
  const [active, setActive] = createSignal('');
  const [view, setView] = createSignal<View>();
  const [note, changeNote] = createSignal('');
  const [noteSite, setNoteSite] = createSignal('');
  const [failedTask, setFailedTask] = createSignal<{ site: Site; item?: Summary; job: string }>();
  const [empty, setEmpty] = createSignal('');
  const [download, setDownload] = createSignal<{ site: Site; job: string; member: number; version: string; url: string }>();
  function setNote(message: string, id = navigating() || active()) {
    batch(() => { setFailedTask(); changeNote(message); setNoteSite(message ? id : ''); });
  }
  const [navigating, changeNavigation] = createSignal('');
  const [mounting, setMounting] = createSignal<string>();
  const [frames, setFrames] = createSignal<Frame[]>([]);
  const [collapsed, closeSidebar] = createSignal(0);
  const [current, changePage] = createSignal<import('../utils/studioLayout').StudioPage>('console');
  const refreshing = new Map<string, Promise<Index | undefined>>();
  const recovering = new Set<string>();
  const updates = new Map<string, number>();
  const checked = new Map<string, number>();
  const [pending, setPending] = createSignal<{
    seq: number; frame: Frame; item?: Summary; action?: SessionCommand; job?: string;
    timer: number; sent: boolean; contextReady?: boolean;
  }>();
  let lifecycle = 0, navigation = 0, closed = false, dark = false;
  const section = (id: string) => groups().find(g => g.site.id === id);
  const selected = () => section(active());
  const frameFor = (site?: Connection) => frames().find(f => f.site.binding === site?.binding && f.site.id === site?.id);
  const bound = (site: Site) => !closed && section(site.id)?.site.binding === site.binding;
  const reconnecting = () => !!selected()?.recovery;
  const post = (f: Frame, data: Record<string, unknown>) => f.window?.postMessage(data, f.url);
  // The shell knows the accepted deletion; the original page alone owns its input.
  function retireDrafts(site: Site, ref: ProjectRef, sessions?: string[]) {
    const frame = frameFor(site);
    if (frame?.ready && bound(site)) post(frame, {
      kind: 'drafts-retired', workspace_id: ref.workspace_id, generation: ref.generation,
      ...(sessions && {session_ids: sessions}),
    });
  }
  function command(kind: 'history' | 'skills' | 'navigate', page?: ReturnType<typeof current>) {
    const frame = frameFor(selected()?.site);
    if (!frame?.ready || !bound(frame.site) || navigating() || reconnecting()) return;
    if (page) changePage(page);
    post(frame, { kind, page });
  }
  function theme(value: boolean) {
    dark = value;
    for (const f of frames()) if (f.ready) post(f, { kind: 'theme', dark });
  }
  let paused: Frame | undefined;
  function setNavigating(id: string) {
    // iframe inert stops pointer events, but cannot reliably suppress
    // a focused editor / keyboard command inside another renderer.
    const frame = id ? frameFor(selected()?.site) : undefined;
    if (paused !== frame) {
      if (paused) post(paused, { kind: 'switching', busy: false });
      paused = frame?.ready ? frame : undefined;
      if (paused) post(paused, { kind: 'switching', busy: true });
    }
    setSwitchingSession(Boolean(id));
    changeNavigation(id);
  }
  function endNavigation(message = '', next = '') {
    ++navigation;
    const op = pending();
    if (op) {
      clearTimeout(op.timer);
      if (op.sent) post(op.frame, { kind: 'cancel-open', request: op.seq });
    }
    batch(() => { setMounting(undefined); setPending(undefined); setNote(message); setNavigating(next); });
  }
  const opening = () => pending()?.frame.site.id ?? mounting();
  function cancelOpen(id: string) {
    const op = pending();
    if (opening() !== id) return;
    if (op && !op.frame.ready) release(op.frame);
    endNavigation();
  }
  function local() {
    endNavigation();
    batch(() => { setActive(''); setView(); setEmpty(''); closeSidebar(n => n + 1); });
  }
  function release(frame: Frame) {
    setFrames(items => items.filter(f => f !== frame));
    void desktop?.siteAccount?.({ action: 'release', id: frame.site.id, binding: frame.site.binding, page: frame.url }).catch(() => {});
  }
  function reset() {
    local();
    for (const f of frames()) release(f);
    setGroups([]); checked.clear();
    void sync();
  }
  function patch(site: Connection, changes: Partial<Group>) {
    if (!closed) setGroups(rows => rows.map(g => g.site.id === site.id && g.site.binding === site.binding ? { ...g, ...changes } : g));
  }
  function retire(id: string, reason: string) {
    const site = section(id)?.site;
    if (!site) return;
    if (failedTask()?.site.id === id) setFailedTask();
    const f = frameFor(site);
    if (f) release(f);
    if (navigating() === id) endNavigation(reason);
    if (active() === id) { setEmpty(''); setView(); setNote(reason); }
    patch(site, { data: undefined, loading: false, error: reason, recovery: undefined });
  }
  function interrupt(site: Connection) {
    const prior = section(site.id)?.recovery;
    const attempt = (prior?.attempt || 0) + 1;
    // A background page may have advanced the session since the tree was
    // last touched. Read the current deadline locally, without a network probe.
    if (!prior && site.binding) void sync();
    patch(site, { loading: false, error: '', recovery: {
      attempt, due: Date.now() + Math.min(8000, 1500 * 2 ** Math.min(3, attempt - 1)),
      fallbackExpiry: prior?.fallbackExpiry ?? Date.now() + 90000,
    } });
  }

  async function loadIndex(site: Site, quiet: boolean) {
    if (!quiet) patch(site, { loading: true });
    try {
      const data = await request<Index>(site);
      if (!bound(site)) return;
      const previous = section(site.id)!;
      checked.set(site.binding, Date.now());
      const changed = JSON.stringify(previous.data) !== JSON.stringify(data);
      if (previous.loading || previous.recovery || previous.error || changed)
        patch(site, { data, loading: false, error: '', locked: false, recovery: undefined });
      const installed = frameFor(site);
      if (changed && installed?.ready && previous.data && directoryChanged(previous.data, data))
        post(installed, { kind: 'directory-changed' });
      const v = view();
      const project = v?.site.binding === site.binding ? locate(data, v.detail) : undefined;
      if (v && project) {
        if (previous.recovery) {
          const frame = frameFor(site);
          if (frame?.ready) {
            const restore = !!(previous.locked && frame.restoreEditor && document.activeElement === document.body);
            frame.restoreEditor = false;
            post(frame, { kind: 'reconnected', restore, ...target(v.detail) });
          }
        }
        const item = project.sessions.find(session => session.session_id === v.detail.session_id)!;
        if (item.title !== v.detail.title || project.name !== v.project.name || project.folder?.alias !== v.project.folder?.alias)
          setView({ site, project, detail: item });
        if (item.title !== v.detail.title) {
          const frame = frameFor(site);
          if (frame) post(frame, { kind: 'title', ...target(item), title: item.title });
        }
      }
      if (v?.site.binding === site.binding && !project) {
        const frame = frameFor(site);
        const sameProject = data.projects.some(p => p.workspace_id === v.detail.workspace_id && p.generation === v.detail.generation);
        // A verified trash entry is still owned by this account. Retire
        // only that project, preserving drafts elsewhere on this page.
        const trashed = data.deleted?.some(p => p.workspace_id === v.detail.workspace_id &&
          p.generation === v.detail.generation);
        const keep = frame && (sameProject || trashed);
        if (frame && keep) post(frame, { kind: 'unavailable', ...target(v.detail),
          ...(trashed ? { workspaceRemoved: true } : {}) });
        else if (frame) release(frame);
        batch(() => {
          setView();
          setEmpty(keep ? site.binding : '');
          if (!sameProject && !trashed) setNote('原项目已不可用，请重新选择。');
        });
      }
      return data;
    } catch (error) {
      if (!bound(site)) return;
      if ((error as {retryable?:boolean}).retryable) interrupt(site);
      else {
        retire(site.id, error instanceof Error ? error.message : '请重新核对站点');
        if ((error as {status?:number}).status === 401) void sync(site.id, site.binding);
      }
    }
  }
  // Coalesce background reads. A mutation needs a newer snapshot than any
  // read that began before its receipt, never another write.
  async function refresh(id: string, quiet = false, afterMutation = false): Promise<Index | undefined> {
    const site = section(id)?.site;
    if (!site || !usable(site)) return;
    const key = site.binding;
    const inFlight = refreshing.get(key);
    if (inFlight) {
      if (!afterMutation) return inFlight;
      await inFlight;
      if (!bound(site)) return;
      return refresh(id, quiet);
    }
    const job = loadIndex(site, quiet).finally(() => refreshing.delete(key));
    refreshing.set(key, job);
    return job;
  }
  async function sync(check?: string, rejectedBinding?: string) {
    const seq = ++lifecycle;
    const result = await desktop?.siteAccount?.({ action: check ? 'check' : 'list', id: check, background: true, binding: rejectedBinding }).catch(() => undefined);
    if (closed || lifecycle !== seq || !result?.sites) return;
    const list = result.sites;
    for (const prior of groups()) {
      const next = list.find(s => s.id === prior.site.id);
      if (prior.site.binding && (!next || next.binding !== prior.site.binding || next.status === 'review' || next.status === 'reauth' ||
          (next.status === 'offline' && !next.retryable))) {
        retire(prior.site.id, '连接身份已变化，请重新登录或选择会话。');
        if (!next && prior.site.id === active()) local();
      }
    }
    const before = groups();
    // A successful sign-in supersedes the previous binding's error. An
    // ordinary refresh must not discard notices about unconfirmed operations.
    const previous = before.find(g => g.site.id === noteSite())?.site;
    if (previous && list.some(s => s.id === previous.id && usable(s) && s.binding !== previous.binding)) setNote('');
    const next = list.map(site => {
      const match = before.find(g => g.site.id === site.id && g.site.binding === site.binding);
      if (!site.binding && !site.retryable && match?.recovery) return { site };
      return match && JSON.stringify(match.site) === JSON.stringify(site) ? match : { ...match, site };
    });
    if (next.length !== before.length || next.some((g, i) => g !== before[i])) setGroups(next);
    for (const { site, recovery, data } of groups()) {
      if (site.status === 'offline' && site.retryable && !recovery) interrupt(site);
      if (usable(site) && !recovery && !data && site.id !== check) void refresh(site.id);
    }
  }
  async function reconnect(id: string) {
    if (recovering.has(id) || closed) return;
    recovering.add(id);
    try {
      const before = section(id)?.site;
      if (!before || !usable(before)) await sync(id);
      const site = section(id)?.site;
      // Cold discovery can acquire its first verified binding. Never carry
      // an existing page across a change of account.
      if (!site || !before || (before.binding && before.binding !== site.binding)) return;
      if (usable(site)) await refresh(id, true);
      else if (site.retryable) interrupt(site);
    } finally { recovering.delete(id); }
  }

  // Bootstrapping a cold Web page and reading the selected session are
  // separate requests. A slow login must not consume the detail deadline.
  // Keep only a read-only destination. Never retry a queued management
  // command, a dispatch, or a selection from an earlier login.
  function failedOpen(reason: string, site: Site, item?: Summary, job?: string) {
    endNavigation(job ? '' : reason);
    if (job && bound(site)) setFailedTask({ site, item, job });
  }
  function retryOpen() {
    const failed = failedTask();
    if (!failed || navigating() || !bound(failed.site)) return;
    const {site, item, job} = failed;
    const entry = section(site.id);
    if (!entry || !usable(entry.site) || entry.locked || entry.recovery) return;
    const row = item && locate(entry.data, item)?.sessions.find(row => row.session_id === item.session_id);
    if (item && !row) { setNote('原会话已变化，请从全部任务重新打开。', site.id); return; }
    return open(site.id, row, undefined, job);
  }
  const openTimeout = (seq: number, sent: boolean) => window.setTimeout(() => {
    const op = pending();
    if (!op || op.seq !== seq || op.sent !== sent) return;
    if (!op.frame.ready) release(op.frame);
    failedOpen('打开较慢，请检查连接后重新选择会话。', op.frame.site, op.item, op.job);
  }, 45000);

  const sendOpen = () => {
    const op = pending();
    if (!op?.frame.ready || op.sent) return;
    const { item, job, seq, frame } = op;
    clearTimeout(op.timer);
    op.sent = true;
    op.timer = openTimeout(seq, true);
    const until = Date.now() + 44000;
    post(frame, item ? { kind: 'open', request: seq, until, ...target(item), ...(job ? { job } : {}) }
      : { kind: 'open-execution', request: seq, until, job });
  };
  async function open(id: string, item?: Summary, action?: SessionCommand, job?: string) {
    const entry = section(id);
    if (!entry || !usable(entry.site) || entry.locked || entry.recovery ||
      (item ? !locate(entry.data, item) : !job) || (job && !/^exec-[a-f0-9]{32}$/.test(job))) return;
    endNavigation('', id);
    const site = entry.site, seq = navigation;
    try {
      let frame = frameFor(site);
      if (!frame) {
        // Mount may wait for the site's pending renewal. The user can stay
        // on their original page without cancelling that shared renewal.
        setMounting(id);
        const result = await desktop?.siteAccount?.({ action: 'mount', id, binding: site.binding });
        if (!bound(site) || seq !== navigation) {
          if (result?.page && mounting() !== id && !frameFor(site)) release({ site, url: result.page, ready: false });
          return;
        }
        setMounting(undefined);
        if (!result?.page || !/^http:\/\/127\.0\.0\.1:\d+$/.test(result.page)) throw Error(result?.error || '无法打开本站工作区');
        frame = { site, url: result.page, ready: false };
        setFrames(prev => [...prev, frame!]);
      }
      setPending({ seq, frame, item, action, job, sent: false, timer: openTimeout(seq, false) });
      sendOpen();
    } catch (e) {
      if (seq === navigation) failedOpen(e instanceof Error ? e.message : '无法打开本站工作区', site, item, job);
    }
  }

  async function create(id: string, project?: ProjectRef, name?: string) {
    const group = section(id);
    if (!group?.data || group.recovery || !usable(group.site) || navigating()) return;
    const site = group.site;
    const seq = ++navigation;
    let operation = '';
    setNavigating(id); setNote('');
    try {
      if (!project && name?.trim()) {
        const result = await request<{ workspace_id: string }>(site, { action: 'project', name: name.trim() });
        const data = await refresh(id, true, true);
        project = data?.projects.find(p => p.workspace_id === result.workspace_id);
        if (!project && bound(site) && navigation === seq) setNote('项目已创建，请刷新列表。');
      }
      if (!project || !bound(site) || navigation !== seq) return;
      operation = crypto.randomUUID().replace(/-/g, '');
      const created = await request<Summary>(site, { action: 'create', workspace_id: project.workspace_id,
        generation: project.generation, operation_id: operation });
      const data = await refresh(id, true, true);
      if (!bound(site) || seq !== navigation) return;
      if (locate(data, created)) await open(id, created);
      else setNote('会话已创建，请刷新列表。');
    } catch (e) {
      if (!bound(site) || seq !== navigation) return;
      const error = e as { status?: number; message?: string; retryable?: boolean };
      if (error.status && error.status < 500 && !error.retryable) {
        setNote(error.message || '新建失败');
        await refresh(id, true, true);
        return;
      }
      // The server may already have accepted the write. Look it up without
      // issuing another create or guessing from the latest project/title.
      const data = await refresh(id, true, true);
      const found = project && operation && await createdSession(site, project, operation, data);
      if (!bound(site) || seq !== navigation) return;
      if (found) await open(id, found);
      else setNote('未确认创建结果，请先查看会话列表。');
    } finally { if (navigation === seq) setNavigating(''); }
  }

  function select(site: Site, item: Summary) {
    const project = locate(section(site.id)?.data, item);
    if (!project) return false;
    batch(() => {
      setEmpty(''); setView({ site, project, detail: item }); setActive(site.id);
      changePage('console'); closeSidebar(n => n + 1);
    });
    return true;
  }
  async function receive(event: MessageEvent) {
    const f = frames().find(f => f.url === event.origin && f.window && event.source === f.window);
    const data = event.data;
    if (!f || !bound(f.site) || !data || typeof data !== 'object') return;
    const s = f.site;
    const op = pending();
    if (data.kind === 'unsent' && f.ready && typeof data.dirty === 'boolean') {
      f.unsent = data.dirty;
      return;
    }
    // The installed Web header may ask the host to display its own board.
    // No selectors, task identifiers or cross-account data cross this boundary.
    if (data.kind === 'all-tasks') {
      if (f.ready && active() === s.id && !navigating() && !section(s.id)?.locked) openTaskBoard?.();
      return;
    }
    if (data.kind === 'job-download' && f.ready && active() === s.id && !section(s.id)?.locked &&
        typeof data.url === 'string' && data.url.startsWith('blob:' + f.url + '/') &&
        /^[a-f0-9-]{36}$/.test(data.url.slice(f.url.length + 6)) &&
        typeof data.job === 'string' && /^exec-[a-f0-9]{32}$/.test(data.job) &&
        typeof data.version === 'string' && data.version.length > 0 && data.version.length <= 160 &&
        Number.isSafeInteger(data.member) && data.member >= 0 && data.member < 100000) {
      setDownload({ site: s, job: data.job, member: data.member, version: data.version, url: data.url });
      return;
    }
    if (data.kind === 'context-ready' && !f.ready && op?.frame === f && !op.sent && !op.contextReady) {
      // One progress marker from the exact pending frame. A slow context
      // check must not consume the separate 35s session-list read window.
      op.contextReady = true;
      clearTimeout(op.timer);
      op.timer = openTimeout(op.seq, false);
    } else if (data.kind === 'ready') {
      if (s.subject.userId !== data.user || s.subject.tenant !== data.tenant || s.instance !== data.instance || !Array.isArray(data.pages)) {
        retire(s.id, '站点身份已变化，请重新连接。'); return;
      }
      f.ready = true; f.pages = data.pages;
      post(f, { kind: 'theme', dark });
      if (op?.frame === f) sendOpen();
    } else if (data.kind === 'startup-failed' && !f.ready) {
      release(f);
      if (op?.frame === f) failedOpen('站点暂时无法连接，请稍后重试。', s, op.item, op.job);
    } else if (data.kind === 'unreachable') {
      const group = section(s.id);
      if (group && !group.recovery) interrupt(group.site);
    } else if (data.kind === 'retired') {
      retire(s.id, '当前登录已失效，请重新连接。'); void sync(s.id, s.binding);
    } else if (data.kind === 'opened' && op?.sent && op.frame === f && op.seq === data.request) {
      clearTimeout(op.timer);
      setPending(undefined);
      if (data.ok === true && !op.item && op.job) {
        batch(() => {
          setActive(s.id);
          if (view()?.site.binding !== s.binding) { setView(); setEmpty(s.binding); }
          changePage('jobs'); closeSidebar(n => n + 1); endNavigation();
        });
        post(f, {kind: 'job', request: op.seq, job: op.job, account: true});
      } else if (data.ok === true && op.item && select(s, op.item)) {
        endNavigation();
        if (op.action) post(f, { kind: 'manage', request: op.seq, ...target(op.item), action: op.action });
        if (op.job) post(f, { kind: 'job', request: op.seq, ...target(op.item), job: op.job });
      }
      else { failedOpen('本站会话暂时无法打开，请重试。', s, op.item, op.job); void refresh(s.id, true); }
    } else if (data.kind === 'removed') {
      const prior = view();
      if (prior?.site.binding === s.binding && prior.detail.session_id === data.session_id) {
        batch(() => { setView(); setEmpty(s.binding); setNote(''); });
      }
      void refresh(s.id, true, true);
    } else if (data.kind === 'selection' && active() === s.id && !navigating() && Number.isSafeInteger(data.generation)) {
      const seq = navigation;
      const next = await refresh(s.id, true, true);
      const project = locate(next, data);
      const item = project?.sessions.find(i => i.session_id === data.session_id);
      if (item && active() === s.id && seq === navigation && bound(s)) select(s, item);
    } else if (data.kind === 'updated' && !updates.has(s.binding)) {
      updates.set(s.binding, window.setTimeout(() => {
        updates.delete(s.binding); if (bound(s)) void refresh(s.id, true, true);
      }, 700));
    }
  }
  onMount(() => {
    const update = () => { void sync(); };
    function resume() {
      if (document.hidden) return;
      for (const { site, recovery, error } of groups()) {
        if (recovery) void reconnect(site.id);
        else if (!error && usable(site) && Date.now() - (checked.get(site.binding) || 0) > 15000) void refresh(site.id, true);
      }
    }
    const timer = window.setInterval(() => {
      for (const { site, recovery } of groups()) {
        if (!recovery) continue;
        if ((site.validUntil ?? recovery.fallbackExpiry) <= Date.now() && !section(site.id)?.locked) {
          // Only conceal a page when its last verified session expires.
          // A long network outage alone must not remove the focused editor.
          const frame = frameFor(site);
          if (frame) frame.restoreEditor = document.activeElement instanceof HTMLIFrameElement
            && document.activeElement.contentWindow === frame.window;
          patch(site, { locked: true, data: undefined });
        }
        if (!document.hidden && recovery.due <= Date.now()) void reconnect(site.id);
      }
    }, 1000);
    update();
    const periodic = window.setInterval(resume, 60000);
    const activeList = window.setInterval(() => {
      const group = selected();
      if (document.hidden || !group || group.error || group.recovery || !usable(group.site) || navigating()) return;
      if (Date.now() - (checked.get(group.site.binding) || 0) >= 10000) void refresh(group.site.id, true);
    }, 15000);
    window.addEventListener('message', receive);
    const purged = (event: Event) => {
      const { site, project, sessions } = (event as CustomEvent<{site: Site; project?: ProjectRef; sessions?: string[]}>).detail;
      if (!bound(site)) return;
      if (project) retireDrafts(site, project, sessions);
      void refresh(site.id, true, true);
    };
    window.addEventListener('tcode:site-purge', purged);
    window.addEventListener('tcode:site-connections', update);
    window.addEventListener('online', resume);
    window.addEventListener('focus', resume);
    document.addEventListener('visibilitychange', resume);
    onCleanup(() => {
      closed = true;
      endNavigation();
      for (const f of frames()) release(f);
      updates.forEach(timer => clearTimeout(timer));
      clearInterval(periodic); clearInterval(activeList); clearInterval(timer);
      window.removeEventListener('message', receive);
      window.removeEventListener('tcode:site-purge', purged);
      window.removeEventListener('tcode:site-connections', update);
      window.removeEventListener('online', resume);
      window.removeEventListener('focus', resume);
      document.removeEventListener('visibilitychange', resume);
    });
  });
  return { active, selected, groups, view, empty, note, noteSite, collapsed, navigating, opening, cancelOpen, local, reset, frames, frameFor, theme, command, retireDrafts, current,
    reconnecting, reconnect, open, create, refresh, sync, section, setNote, receive, download, failedTask, retryOpen };
}

export type Workbench = ReturnType<typeof createWorkbench>;
