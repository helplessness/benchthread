import { batch, createEffect, createMemo, createSignal, on, onCleanup, onMount } from 'solid-js';
import type { Handoff } from '../api/compute';
import { onResultSaved } from '../api/computeFiles';
import type { SymphonyLocalIssue } from '../api/symphony';
import { desktop } from './bridge';
import { completionBanner, LOCAL_BATCH, notificationRetry, removeReminder } from './notifications';
import { loginAgain } from './SiteConnections';
import { marker, taskHistory, taskStorage, type TaskCursor } from './taskHistory';
import { projectKey } from './stationFolders';
import { host, manage, request, usable, where, type Project, type Selection, type Site, type Workbench } from './workbench';

// A site supplies display facts. Only the shell adds routing and navigation.
export type TaskSummary = {
  execution_id: string; target_label: string; source: 'site' | 'desktop' | 'integration';
  execution_state: 'queued' | 'dispatching' | 'running' | 'succeeded' | 'failed' | 'cancelled';
  check_state: 'unknown' | 'known'; stopping: boolean; revision: number; attempt: number;
  reason_code?: import('../api/compute').PreExecutionReason;
  accepted_ms: number; updated_ms: number; publication_state: 'pending' | 'none' | 'published';
  handoff?: Omit<Handoff, 'execution_state' | 'check_state' | 'stop_origin'> & {request_key: string};
  file_required: boolean; delivery?: { version: string; count: number };
  session: Selection | null; detached: boolean; receipt?: string; allowed_actions: string[];
};
type LocalRef = {
  later?: boolean; reference: string; created_ms: number; workspace_id: string; session_id: string;
  target: { site: string; binding: string } | null; receipt?: string; execution_id?: string | null;
};
type Snapshot = { site: Site; jobs: TaskSummary[]; error?: boolean };
type JobPage = { jobs: TaskSummary[]; next: number | null };
type Source = { value: string; name: string; problem?: '需登录' | '需核对' | '连接中' | '离线' | '暂不可用' };

export function sourceProblem(group: ReturnType<Workbench['groups']>[number], readFailed: boolean): Source['problem'] {
  const { site } = group;
  if (site.status === 'reauth') return '需登录';
  if (site.status === 'review') return '需核对';
  if (site.status === 'checking' || site.status === 'authorizing') return '连接中';
  if (group.recovery || group.locked || site.status === 'offline') return '离线';
  if (!usable(site) || group.error || readFailed) return '暂不可用';
}
export type BoardRow = {
  key: string; issue: SymphonyLocalIssue; source: string; route: string; projectName?: string;
  later?: boolean; unresolved?: boolean; status?: string; delivery: string; open?: () => void; origin?: () => void;
};
export type BoardOverview = {
  rows: () => BoardRow[]; sources: () => Source[]; refresh: () => void;
  busy: () => boolean; error: () => string; close: () => void;
  verifiedAt?: (source: string) => number;
  focusSource?: () => { value: string } | undefined;
  reconnect?: (value: string) => void;
};

const scope = (s: Site) => [s.origin, s.instance, s.subject.tenant, s.subject.userId];
const taskKey = (s: Site, id: string) => JSON.stringify([...scope(s), id]);
const noticeKey = (job: TaskSummary) => JSON.stringify([job.execution_id, job.attempt]);
const location = (s: Site) => 'site:' + s.id;
const active = (j: TaskSummary) => ['queued', 'dispatching', 'running'].includes(j.execution_state);
const needsCheck = (j: TaskSummary) => j.check_state !== 'known';
const ready = (j: TaskSummary) => !active(j) && !needsCheck(j) && j.publication_state !== 'pending';
const savedKey = (s: Site, id: string, version: string) => JSON.stringify([...scope(s), id, version]);
const iso = (ms: number) => new Date(ms).toISOString();
const byReceipt = (s: {binding: string; id: string}, receipt: string) => JSON.stringify([s.id, s.binding, receipt]);
// Compare only the bounded, data-only projections returned by the shell. A
// background poll must not recreate the controls that currently have focus.
const same = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b);

export async function readTaskPages(site: Site, valid: () => boolean, load = request<JobPage>) {
  const records = new Map<string, TaskSummary>();
  let after = 0;
  while (valid()) {
    const page = await load(site, { action: 'jobs', after, limit: 100 });
    if (!valid()) return;
    for (const job of page.jobs) {
      const previous = records.get(job.execution_id);
      if (!previous || previous.revision < job.revision) records.set(job.execution_id, job);
    }
    if (page.next === null) return [...records.values()];
    if (!page.next || (after && page.next >= after)) throw Error('任务列表已变更');
    after = page.next;
  }
}

export function deliveryLabel(job: TaskSummary, members?: Set<number>) {
  if (job.detached) return '原项目或会话已移除';
  if (needsCheck(job) || active(job) || job.execution_state !== 'succeeded') return '';
  if (job.publication_state === 'pending') return '结果保存中';
  // file_required covers inputs too. Only a published bundle needs a delivery record.
  if (!job.delivery) return job.publication_state === 'published' ? '结果待核实' : '结果在本站';
  const { count } = job.delivery;
  const saved = [...members || []].filter(n => n >= 0 && n < count).length;
  return saved === count ? '已保存到本机' : saved ? '已部分保存 ' + saved + '/' + count : '仅云端';
}

export function mergeTasks(snapshots: (Snapshot & {projects?: Project[]})[], links: LocalRef[], copies: Map<string, Set<number>>,
  label: (s: Site) => string, launch: (s: Site, job: TaskSummary) => void, local: (link: LocalRef) => void) {
  const rows = new Map<string, BoardRow>();
  // Display the sidebar alias only for this binding and generation. Never use
  // a human-readable label as the identity when navigating or saving a file.
  const names = new Map(snapshots.map(({site, projects}) => [site,
    new Map(projects?.map(p => [projectKey(p), p.folder?.alias || p.name]))]));
  const matched = new Set<LocalRef>();
  const refs = new Map<string, LocalRef | null>();
  for (const link of links) {
    if (!link.target || !link.receipt) continue;
    const id = byReceipt({id: link.target.site, binding: link.target.binding}, link.receipt);
    refs.set(id, refs.has(id) ? null : link);
  }
  for (const {site, jobs} of snapshots) for (const job of jobs) {
    const id = job.execution_id;
    const key = taskKey(site, id);
    const ref = job.source === 'desktop' && job.receipt ? refs.get(byReceipt(site, job.receipt)) : undefined;
    const origin = ref && (!ref.execution_id || ref.execution_id === id) ? ref : undefined;
    if (origin) matched.add(origin);
    const saving = job.execution_state === 'succeeded' && job.publication_state === 'pending';
    const status = saving ? undefined : job.stopping && active(job) ? '取消待确认' : needsCheck(job) ? '待核实' : undefined;
    const state = saving ? (needsCheck(job) ? 'pending' : 'running') : job.execution_state === 'succeeded' ? 'completed'
      : job.execution_state === 'dispatching' ? 'queued' : job.execution_state;
    const route = (job.source === 'desktop' ? '本机 → ' : job.source === 'integration' ? '外部调用 → ' : '') + label(site);
    const proof = job.handoff;
    const handoff: Handoff | undefined = active(job) && proof && proof.execution_id === id &&
      proof.instance_id === site.instance && proof.revision === job.revision && proof.attempt === job.attempt
      ? { ...proof, execution_state: job.execution_state, check_state: job.check_state,
          stop_origin: job.stopping ? 'pending' : undefined } : undefined;
    const issue: SymphonyLocalIssue = { id, identifier: id, title: job.target_label, state,
      created_at: iso(job.accepted_ms), updated_at: iso(job.updated_ms),
      workspace: { handoff, reason_code: job.reason_code,
        transfer_state: saving ? (needsCheck(job) ? 'publication_held' : 'publishing') : undefined,
        recovery: needsCheck(job) && active(job) && !job.stopping ? { state: 'retry_wait' } : undefined,
        cancellation: active(job) && job.stopping ? { state: 'pending' } : undefined,
        workspace_id: job.session?.workspace_id, job_ref: {broker: 'tcode-site', job_id: id} } };
    const projectName = job.session && !job.detached ? names.get(site)?.get(projectKey(job.session)) || '' : '';
    rows.set(key, { key, issue, source: location(site), route, projectName, status, later: origin?.later,
      unresolved: active(job) && !job.stopping && (!handoff || needsCheck(job) ||
        (job.source === 'desktop' && origin?.later === undefined)),
      delivery: saving ? (job.detached ? "原项目或会话已移除" : "") : deliveryLabel(job, job.delivery && copies.get(savedKey(site, id, job.delivery.version))),
      open: () => launch(site, job), origin: origin ? () => local(origin) : undefined });
  }
  for (const link of links) {
    if (matched.has(link)) continue;
    const key = 'local-ref:' + link.reference;
    const site = snapshots.find(s => s.site.id === link.target?.site && s.site.binding === link.target.binding)?.site;
    rows.set(key, { key, source: site ? location(site) : 'unverified', status: site ? '待核实' : '需原账号访问',
      issue: { id: link.reference, title: '本机任务关联', state: 'pending', updated_at: iso(link.created_ms),
        workspace: { workspace_id: link.workspace_id, job_ref: {broker: 'tcode-site'} } },
      route: site ? '本机 → ' + label(site) : '本机发起', delivery: '', origin: () => local(link) });
  }
  return [...rows.values()];
}

// The authenticated projection already carries the head of each job's event
// stream. Reconcile a complete page set, never a page cursor or a wall clock.
// Details/timelines stay at the source. No task data is copied to local storage.
export async function reconcileTasks(site: Site, jobs: TaskSummary[], previous?: Map<string, TaskCursor>) {
  const keys = await Promise.all(jobs.map(j => marker(taskKey(site, j.execution_id) + ':' + j.attempt)));
  const cursors = new Map<string, TaskCursor>();
  const finished: string[] = [];
  const rows = jobs.map((job, i) => {
    const key = keys[i], prior = previous?.get(key);
    if (prior && prior.revision > job.revision) {
      // A restored or out-of-order feed must not revive actions or old notices.
      cursors.set(key, prior);
      return { ...job, check_state: 'unknown' as const, allowed_actions: [] };
    }
    const settled = ready(job);
    cursors.set(key, {revision: job.revision, settled: settled || !!prior?.settled});
    if (previous && !prior?.settled && settled && !job.detached) finished.push(job.execution_id);
    return job;
  });
  return {rows, cursors, finished};
}

type Index = { site: Site; running: boolean; due: number; failures: number;
  retry: ReturnType<typeof notificationRetry>; scope: Promise<string>; cursors?: Map<string, TaskCursor>; focus?: string };

export function createTaskOverview(hub: Workbench, identity: () => string, openLocal: (id: string) => void) {
  const [visible, show] = createSignal(false);
  // Poll timestamps separately so unchanged cards retain keyboard focus.
  const [verified, setVerified] = createSignal(new Map<string, number>());
  const [pages, setPages] = createSignal<Map<string, Snapshot>>(new Map());
  const [links, setLinks] = createSignal<LocalRef[]>([], { equals: same });
  const [copies, setCopies] = createSignal<Map<string, Set<number>>>(new Map());
  const [listing, setListing] = createSignal(false);
  const [problem, setProblem] = createSignal('');
  const sources = new Map<string, Index>();
  const banners = new Map<string, { index: Index; ids: string[] }>();
  const [focusSource, setFocusSource] = createSignal<{ value: string }>();
  const downloads = new Map<string, { event: NonNullable<ReturnType<Workbench['download']>>; time: number }>();
  // Embedded storage can also be unavailable in a read-only profile. A board
  // must still open, even when it cannot persist receipts between launches.
  const storage = taskStorage();
  const enabled = () => {
    try { return storage.getItem('tcode.settings.notify') !== '0'; } catch { return false; }
  };
  const history = taskHistory(storage);
  let stopped = false, version = 0, opening = 0, loading: AbortController | undefined;
  const valid = (s: Site) => {
    const g = hub.section(s.id);
    return !stopped && g && usable(g.site) && g.site.binding === s.binding && !g.locked && !g.recovery && !g.error;
  };
  const current = (ix: Index) => !!valid(ix.site) && sources.get(ix.site.id) === ix;
  const name = (s: Site) => {
    const site = hub.section(s.id)?.site || s;
    const same = hub.groups().some(g => g.site.id !== s.id && where(g.site) === where(site));
    return same ? where(site) + ' · ' + host(site) : where(site);
  };
  const cleanup = (index: Index, keep = new Set<string>()) => {
    for (const [id, value] of banners) if (value.index === index && value.ids.some(key => !keep.has(key))) {
      banners.delete(id);
      removeReminder(id);
      void desktop?.dismissTaskNotice?.(id).catch(() => {});
    }
  };
  const replace = (id: string, item?: Snapshot) => setPages(previous => {
    const before = previous.get(id);
    if (!item ? !before : before?.site === item.site && before.error === item.error && same(before.jobs, item.jobs)) return previous;
    const next = new Map(previous);
    if (item) next.set(id, item); else next.delete(id);
    return next;
  });
  const authorized = createMemo(() => [...pages().values()].filter(p => valid(p.site)), [], {
    equals: (a, b) => a.length === b.length && a.every((p, i) => p === b[i]),
  });
  const close = () => {
    opening++;
    for (const ix of sources.values()) ix.focus = undefined;
    setFocusSource(); show(false); setLinks([]); loading?.abort(); loading = undefined;
  };
  const launch = async (site: Site, job: TaskSummary) => {
    const ix = sources.get(site.id);
    if (!visible() || !ix || ix.site.binding !== site.binding || !current(ix)) return;
    const live = () => pages().get(site.id)?.jobs.find(entry =>
      entry.execution_id === job.execution_id && entry.attempt === job.attempt);
    const activeJob = live();
    if (!activeJob) return;
    const attempt = ++opening;
    const link = activeJob.session;
    // The Web frame checks the exact session and job again. A standalone job
    // or an exact, current directory hit needs no second round trip here.
    const locate = () => link && hub.section(site.id)?.data?.projects.find(p =>
      p.workspace_id === link.workspace_id && p.generation === link.generation)
      ?.sessions.find(item => item.session_id === link.session_id);
    let target = locate();
    if (link && !target && !activeJob.detached) {
      const data = await hub.refresh(site.id, true);
      if (attempt !== opening || !current(ix) || !live()) return;
      if (!data) { setProblem('站点暂时不可用，请重试'); return; }
      target = locate();
    }
    close();
    await hub.open(site.id, target || undefined, undefined, job.execution_id);
  };
  const activateNotice = (id: string) => {
    const item = banners.get(id);
    if (item && current(item.index)) {
      setFocusSource({value: location(item.index.site)});
      show(true);
      void read(item.index, item.ids.length === 1 ? item.ids[0] : undefined);
    }
  };
  const notify = async (ix: Index, ids: string[]) => {
    if (!ids.length || !desktop?.notify || !enabled()) return true;
    const id = 'site-task:' + await marker(JSON.stringify([scope(ix.site), ids.slice().sort()]));
    if (!current(ix) || !ix.retry.ready(id)) return false;
    banners.set(id, {index: ix, ids});
    try {
      // false means the shell has deliberately suppressed the banner (duplicate,
      // unsupported OS or background window). The Web receipt stays unread.
      if (!await desktop.notify({ id, ...completionBanner(ids.length, true) })) banners.delete(id);
      return true;
    } catch {
      ix.retry.failed(id);
      if (current(ix) && enabled() && banners.has(id) &&
          ix.retry.remind(id, ids.length, true, () => activateNotice(id))) return true;
      banners.delete(id);
      return false;
    }
  };
  const read = async (ix: Index, focus?: string) => {
    if (focus) ix.focus = focus;
    if (!current(ix) || ix.running) return;
    ix.running = true;
    const started = Date.now();
    try {
      const jobs = await readTaskPages(ix.site, () => current(ix));
      if (!current(ix) || !jobs) return;
      const owner = await ix.scope;
      if (!current(ix)) return;
      const {rows, cursors, finished} = await reconcileTasks(ix.site, jobs, ix.cursors ?? history.cursors(owner));
      if (!current(ix)) return;
      const saved = history.saved(owner);
      const restored = new Map<string, Set<number>>();
      if (saved.size) await Promise.all(rows.map(async job => {
        if (!job.delivery) return;
        const key = savedKey(ix.site, job.execution_id, job.delivery.version);
        const found = saved.get(await marker(key));
        if (found) restored.set(key, found);
      }));
      if (!current(ix)) return;
      if (restored.size) setCopies(old => {
        let map = old;
        for (const [key, set] of restored) {
          const live = old.get(key);
          if (live && [...set].every(member => live.has(member))) continue;
          if (map === old) map = new Map(old);
          map.set(key, new Set([...live || [], ...set]));
        }
        return map;
      });
      ix.failures = 0;
      // Visible reads and the handoff expiry share the same start. Counting
      // from completion skips the 5 s tick even on a healthy 1 s+ connection.
      ix.due = visible() ? started + 4000 : Date.now() + (rows.some(j => !ready(j)) ? 15000 : 45000);
      const settled = new Map(rows.filter(j => ready(j) && !j.detached).map(j => [j.execution_id, noticeKey(j)]));
      cleanup(ix, new Set(settled.values()));
      batch(() => {
        replace(ix.site.id, { site: ix.site, jobs: rows });
        setVerified(old => new Map(old).set(location(ix.site), started));
      });
      const delivered = await notify(ix, finished.map(id => settled.get(id)!));
      if (!current(ix)) return;
      if (delivered) {
        ix.retry.clear();
        ix.cursors = cursors;
        history.checkpoint(owner, cursors);
      } else {
        // Keep refreshing the board on its usual schedule. A persistent
        // notification error must not force an idle site to poll every 5s.
        ix.due = Math.min(ix.due, Math.max(Date.now() + 5000, ix.retry.due));
      }
      const job = ix.focus && rows.find(j => noticeKey(j) === ix.focus && !j.detached && ready(j));
      ix.focus = undefined;
      if (job) void launch(ix.site, job);
    } catch (err) {
      if (!current(ix)) return;
      forgetVerification(ix);
      ix.due = Date.now() + Math.min(60000, 3000 * 2 ** Math.min(5, ix.failures++));
      replace(ix.site.id, {site: ix.site, jobs: [], error: true});
      ix.focus = undefined;
      if ([401, 403].includes((err as {status?: number})?.status || 0)) {
        retire(ix, true);
        void hub.sync(ix.site.id, ix.site.binding);
      }
    } finally {
      ix.running = false;
      if (!stopped) setListing([...sources.values()].some(v => v.running));
    }
  };
  const loadLinks = async () => {
    if (!visible() || loading) return;
    const controller = loading = new AbortController();
    const before = version;
    try {
      const reply = await fetch('/api/desktop/compute', {method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({action: 'overview'}), signal: AbortSignal.any([controller.signal, AbortSignal.timeout(10000)]) });
      if (!reply.ok) throw Error();
      const payload = await reply.json();
      if (!stopped && before === version && !controller.signal.aborted) {
        setLinks(payload.links); setProblem('');
      }
    } catch {
      if (!stopped && before === version && !controller.signal.aborted) { setLinks([]); setProblem('本机任务关联暂不可用'); }
    } finally { if (controller === loading) loading = undefined; }
  };
  const tick = (force = false) => {
    if (stopped || (!visible() && !enabled())) return;
    for (const source of sources.values()) {
      if (force || Date.now() >= source.due) void read(source);
    }
    if (force) setListing([...sources.values()].some(v => v.running));
    if (visible()) void loadLinks();
  };
  const forgetVerification = (ix: Index) => {
    setVerified(old => { const next = new Map(old); next.delete(location(ix.site)); return next; });
  };
  const retire = (ix: Index, clear: boolean) => {
    forgetVerification(ix);
    cleanup(ix);
    ix.focus = undefined;
    for (const [url, v] of downloads)
      if (v.event.site.id === ix.site.id && v.event.site.binding === ix.site.binding) downloads.delete(url);
    if (!clear) return;
    ix.cursors = undefined;
    void ix.scope.then(history.clear);
    const prefix = JSON.stringify(scope(ix.site)).slice(0, -1) + ',';
    setCopies(old => new Map([...old].filter(([key]) => !key.startsWith(prefix))));
  };
  const reset = () => {
    version++;
    for (const ix of sources.values()) cleanup(ix);
    sources.clear(); banners.clear(); downloads.clear(); loading?.abort(); loading = undefined;
    setLinks([]); setPages(new Map()); setCopies(new Map()); setVerified(new Map()); setFocusSource(); show(false);
  };
  createEffect(on(identity, reset, { defer: true }));
  createEffect(on(hub.groups, groups => {
    for (const [id, ix] of sources) {
      if (groups.some(g => g.site.id === id && g.site.binding === ix.site.binding && usable(g.site) && !g.locked && !g.error && !g.recovery)) continue;
      sources.delete(id); replace(id);
      const next = groups.find(g => g.site.id === id);
      retire(ix, !next || ['reauth','review'].includes(next.site.status) ||
          (!!next.site.binding && next.site.binding !== ix.site.binding));
    }
    for (const {site, recovery, locked, error} of groups) {
      if (sources.has(site.id) || !usable(site) || recovery || locked || error) continue;
      sources.set(site.id, {site, running: false, due: 0, failures: 0, retry: notificationRetry(), scope: marker(JSON.stringify(scope(site)))});
    }
    tick();
  }));
  createEffect(on(hub.download, event => {
    if (event && valid(event.site)) downloads.set(event.url, {event, time: Date.now()});
  }));
  onMount(() => {
    const unsubscribe = desktop?.onNotification?.(activateNotice);
    const delivered = (site: Site, job: string, version: string, member: number) => {
      const index = sources.get(site.id);
      if (!index || index.site.binding !== site.binding || !current(index)) return;
      const key = savedKey(site, job, version);
      setCopies(old => new Map(old).set(key, new Set(old.get(key)).add(member)));
      void Promise.all([index.scope, marker(key)]).then(([account, delivery]) => {
        if (current(index)) history.record(account, delivery, member);
      });
    };
    const localSave = onResultSaved(event => {
      const site = sources.get(event.site)?.site;
      if (site && site.binding === event.binding && site.origin === event.origin)
        delivered(site, event.job, event.version, event.member);
    });
    const finished = desktop?.onDownloadResult?.(({ url, state }) => {
      const item = downloads.get(url);
      downloads.delete(url);
      if (state !== 'completed' || !item || !valid(item.event.site)) return;
      const {site, job, member, version} = item.event;
      delivered(site, job, version, member);
    });
    const localBatch = () => { setFocusSource({value: 'local'}); show(true); tick(true); };
    window.addEventListener(LOCAL_BATCH, localBatch);
    const resume = () => { if (!document.hidden) tick(true); };
    document.addEventListener('visibilitychange', resume);
    window.addEventListener('online', resume);
    // A sleeping machine may wake with no visibility or online event. On
    // the first delayed tick, reconcile the queues even if they were idle.
    let lastTick = Date.now();
    const timer = window.setInterval(() => {
      const now = Date.now();
      const resumed = now - lastTick > 10000 || now < lastTick;
      lastTick = now;
      for (const [key, d] of downloads) if (now - d.time > 1800000) downloads.delete(key);
      tick(resumed);
    }, 5000);
    onCleanup(() => {
      stopped = true;
      reset(); unsubscribe?.(); finished?.(); localSave(); clearInterval(timer);
      document.removeEventListener('visibilitychange', resume);
      window.removeEventListener('online', resume);
      window.removeEventListener(LOCAL_BATCH, localBatch);
    });
  });
  const reconnect = (value: string) => {
    const site = hub.groups().find(g => location(g.site as Site) === value)?.site;
    if (!visible() || !site || !['reauth', 'review'].includes(site.status)) return;
    close();
    if (site.status === 'review') manage();
    else void loginAgain(site.id, site.origin).then(opened => { if (!opened) manage(); });
  };
  const choices = createMemo(() => hub.groups().map(g => {
    const page = pages().get(g.site.id);
    const problem = sourceProblem(g, !!page?.error);
    const pending = !page || page.site.binding !== g.site.binding;
    return { value: location(g.site as Site), name: name(g.site as Site),
      problem: problem ?? (pending ? '连接中' as const : undefined) };
  }), [], { equals: same });
  const rows = createMemo(() => {
    const names = new Map(choices().map(c => [c.value, c.name]));
    const snapshots = authorized().map(p => ({ ...p, projects: hub.section(p.site.id)?.data?.projects }));
    return mergeTasks(snapshots, links(), copies(), site => names.get(location(site))!, launch, link => {
      if (!visible() || !links().includes(link)) return;
      close(); hub.local(); openLocal(link.session_id);
    });
  });
  return {
    visible, display: () => { show(true); tick(true); },
    board: { rows, sources: choices, reconnect, verifiedAt: (source: string) => verified().get(source) || 0, focusSource, refresh: () => tick(true), busy: listing, error: problem, close } satisfies BoardOverview,
  };
}
