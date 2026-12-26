import { setSwitchingSession, type StationCommand } from '../components/sessionSources';
import { batch, createEffect, createMemo, createSignal, on, onCleanup } from 'solid-js';
import { installedOwner, resumeInstalledPage, siteUser, pageAvailable, tellShell } from '../siteSession';
import { isStudioPage, studioPages, type StudioPage } from '../utils/studioLayout';
import { sessionStore } from '../stores/session';
import { composerDrafts } from '../stores/composer';
import { getSymphonyLocalIssues, type JobRead } from '../api/symphony';
import type { createSessionNavigator } from '../stores/sessionNavigation';

// Navigation is the only connection to the containing desktop. It conveys
// neither local sessions nor data to be submitted to a model.
export function bindWorkspace(props: {
  ready: () => boolean; navigation: ReturnType<typeof createSessionNavigator>;
  refreshDirectory: () => Promise<unknown>;
  forgetWorkspace: (workspace: string, generation: number) => void;
  navigate: (page: StudioPage) => void; history: () => void; skills: () => void;
  focusJob: (job: { id: string; account: boolean; workspaceId?: string; sessionId?: string }, pending?: JobRead) => void;
}) {
  if (!installedOwner) return;
  const [command, deliver] = createSignal<StationCommand>();
  let revision = 0, opening = false, selected = false, receipt: number | undefined;
  let accountJob: string | undefined;
  // Share only the pending read with the job panel in this Web document.
  // The desktop never receives its contents or supplies a result.
  let preparing: JobRead | undefined;
  const discardRead = () => { preparing?.cancel.abort(); preparing = undefined; };
  let lookup: { request: number; cancel: AbortController } | undefined;
  const current = createMemo(() => {
    const item = sessionStore.currentSession();
    return JSON.stringify([item?.session_id, item?.workspace_id || item?.workdir_name, item?.metadata?.workspace_generation]);
  });
  const notify = () => {
    if (!selected || opening) return;
    const [session_id, workspace_id, generation] = JSON.parse(current());
    if (!session_id || !workspace_id) return;
    // A fallback after archive/delete can be a list row with no generation.
    // Hydrate that row in place before telling the shell it owns the selection.
    if (!Number.isSafeInteger(generation)) {
      void props.navigation.open(session_id, { hydrate: true }).catch(() => {});
      return;
    }
    tellShell({ kind: 'selection', session_id, workspace_id, generation });
  };
  const receive = async (event: MessageEvent) => {
    if (event.origin !== installedOwner || event.source !== window.parent) return;
    const data = event.data;
    if (!data || typeof data !== 'object') return;
    if (data.kind === 'switching' && typeof data.busy === 'boolean') {
      setSwitchingSession(data.busy);
      return;
    }
    if (!props.ready()) return;
    if (data.kind === 'drafts-retired' && typeof data.workspace_id === 'string') {
      const ids = data.session_ids;
      if (ids !== undefined && (!Array.isArray(ids) || !ids.every(id => typeof id === 'string'))) return;
      if (!data.workspace_id || !Number.isSafeInteger(data.generation) || data.generation < 1) return;
      const cleared = ids && new Set<string>(ids);
      // The site can be in the background when the user confirms in the shell.
      // Retire its exact selection without opening a different conversation.
      const removed = sessionStore.sessions().filter(row =>
        (row.workspace_id || row.workdir_name) === data.workspace_id &&
        row.metadata?.workspace_generation === data.generation &&
        (!cleared || cleared.has(row.session_id))).map(row => row.session_id);
      batch(() => {
        if (removed.includes(sessionStore.currentSessionId() || '')) {
          selected = false;
          receipt = undefined;
          deliver();
          sessionStore.clearCurrentSession();
        }
        sessionStore.deleteSessions(removed);
        if (cleared) composerDrafts.retireWorkspace(data.workspace_id, data.generation, cleared);
        else props.forgetWorkspace(data.workspace_id, data.generation);
      });
      return;
    }
    if (data.kind === 'directory-changed') {
      // Use the site's own authenticated directory, never a path or label supplied by the host.
      void props.refreshDirectory().catch(() => undefined);
      return;
    }
    if (data.kind === 'restore-input' && selected && !opening) {
      window.dispatchEvent(new Event('tcode:restore-input'));
      return;
    }
    if (data.kind === 'cancel-open' && lookup && lookup.request === data.request) {
      ++revision;
      lookup.cancel.abort();
      discardRead();
      lookup = undefined;
      opening = false;
      return;
    }
    if (data.kind === 'open-execution' && Number.isSafeInteger(data.request) && Number.isSafeInteger(data.until)
        && typeof data.job === 'string' && /^exec-[a-f0-9]{32}$/.test(data.job)) {
      const ok = data.until > Date.now() && pageAvailable('jobs') && !opening;
      if (ok) { discardRead(); receipt = data.request; accountJob = data.job; }
      tellShell({ kind: 'opened', request: data.request, ok });
      return;
    }
    if (data.kind === 'open' && Number.isSafeInteger(data.request) && Number.isSafeInteger(data.until)) {
      const { session_id, workspace_id, generation } = data;
      if (typeof session_id !== 'string' || typeof workspace_id !== 'string' || !Number.isSafeInteger(generation)) return;
      lookup?.cancel.abort();
      discardRead();
      const cancel = new AbortController();
      lookup = { request: data.request, cancel };
      const seq = ++revision;
      accountJob = undefined;
      receipt = undefined;
      deliver();
      opening = true;
      let ok = false;
      try {
        if (data.until > Date.now() && pageAvailable('jobs') && typeof data.job === 'string'
            && /^exec-[a-f0-9]{32}$/.test(data.job)) {
          // Get the exact row before switching the conversation starts polling
          // skills, events and the entire board. Both reads check the owner.
          preparing = { id: data.job, workspaceId: workspace_id, sessionId: session_id, generation,
            cancel, read: getSymphonyLocalIssues(10, '', {
            workspaceId: workspace_id, sessionIds: [session_id], query: data.job,
            signal: AbortSignal.any([cancel.signal, AbortSignal.timeout(Math.max(0, data.until - Date.now()))]),
          }) };
        }
        if (data.until <= Date.now()) {
          ok = false;
        } else if (current() === JSON.stringify([session_id, workspace_id, generation])) {
          props.navigate('console'); ok = true;
        } else {
          const signal = AbortSignal.any([cancel.signal, AbortSignal.timeout(Math.max(0, data.until - Date.now()))]);
          ok = await props.navigation.open(session_id, { station: { workspace_id, generation, signal, until: data.until } });
        }
      } catch { /* the outer tree retains its prior selection */ }
      if (seq !== revision) return;
      lookup = undefined;
      opening = false;
      selected = selected || ok;
      if (ok) receipt = data.request;
      else discardRead();
      tellShell({ kind: 'opened', request: data.request, ok });
      return;
    }
    if (data.kind === 'theme') {
      window.dispatchEvent(new CustomEvent('tcode:workspace-tone', { detail: data.dark === true }));
      return;
    }
    if (data.kind === 'job' && receipt !== undefined && receipt === data.request && !opening &&
        typeof data.job === 'string' && /^exec-[a-f0-9]{32}$/.test(data.job) && pageAvailable('jobs')) {
      if (data.account === true ? data.job !== accountJob :
        !selected || accountJob || current() !== JSON.stringify([data.session_id, data.workspace_id, data.generation])) return;
      const pending = preparing?.id === data.job && !accountJob ? preparing : undefined;
      if (!pending) discardRead();
      preparing = undefined;
      receipt = undefined;
      accountJob = undefined;
      props.focusJob({ id: data.job, account: data.account === true,
        sessionId: data.session_id, workspaceId: data.workspace_id }, pending);
      return;
    }
    if (!selected || opening) return;
    if (data.kind === 'reconnected') {
      const id = JSON.stringify([data.session_id, data.workspace_id, data.generation]);
      if (current() === id && await resumeInstalledPage() && !opening && current() === id)
        window.dispatchEvent(new CustomEvent('tcode:workspace-reconnected', { detail: data.restore === true }));
      return;
    }
    if (data.kind === 'title' && typeof data.title === 'string' && data.title.length <= 480 &&
        current() === JSON.stringify([data.session_id, data.workspace_id, data.generation])) {
      if (sessionStore.currentSession()?.title !== data.title) {
        sessionStore.setSessions(rows => rows.map(row => row.session_id === data.session_id ? {...row, title: data.title} : row));
      }
      return;
    }
    if (data.kind === 'unavailable' && current() === JSON.stringify([data.session_id, data.workspace_id, data.generation])) {
      receipt = undefined;
      deliver();
      const removed = data.workspaceRemoved === true ? sessionStore.sessions().filter(row =>
        (row.workspace_id || row.workdir_name) === data.workspace_id).map(row => row.session_id) : [];
      sessionStore.deleteSessions([...new Set([data.session_id, ...removed])]);
      return;
    }
    if (data.kind === 'manage' && receipt !== undefined && receipt === data.request &&
        current() === JSON.stringify([data.session_id, data.workspace_id, data.generation]) &&
        ['rename','archive','delete','research'].includes(data.action)) {
      receipt = undefined;
      deliver({ action: data.action, id: data.session_id, consume: () => deliver() });
    }
    if (data.kind === 'history') props.history();
    if (data.kind === 'skills' && selected && !opening && props.ready()) props.skills();
    if (data.kind === 'navigate' && isStudioPage(data.page) && pageAvailable(data.page)) props.navigate(data.page);
  };
  window.addEventListener('message', receive);
  createEffect(on(props.ready, ready => {
    if (!ready) return;
    const user = siteUser();
    tellShell({ kind: 'ready', user: user?.user_id, tenant: user?.tenant_id, instance: user?.instance_id,
      pages: studioPages.map(p => p.id).filter(pageAvailable) });
  }));
  // Only disclose whether closing would discard input, never its contents.
  const unsent = createMemo(() => props.ready() && composerDrafts.volatileInput());
  createEffect(on(unsent, dirty => { if (props.ready()) tellShell({ kind: 'unsent', dirty }); }));
  createEffect(on(current, notify));
  // Publish changes to the list, not tokens, progress frames or message content.
  const activity = createMemo(() => {
    const s = sessionStore.currentSession();
    return JSON.stringify([s?.session_id, s?.title, s?.status, s?.chat_running, s?.is_archived]);
  });
  createEffect(on(activity, () => {
    if (selected && !opening) tellShell({ kind: 'updated' });
  }));
  onCleanup(() => { ++revision; setSwitchingSession(false); lookup?.cancel.abort(); discardRead(); window.removeEventListener('message', receive); });
  return command;
}
