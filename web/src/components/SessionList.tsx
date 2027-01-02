import { workspaceStorage, namedSite, siteScope, installedOwner, siteName, tellShell } from '../siteSession';
import { rowReader } from '../api/rowSync';
import { createSnooze } from './sessionSnooze';
import { toolDisplayLabel } from '../utils/userFacingLabels';
import FeedbackDialog, { confirmAction, showFeedback } from './FeedbackDialog';
import { siteWorkspacePurge } from '../api/workdirs';
import { confirmClear, confirmPurge, confirmTrash, WorkspaceHeading, WorkspaceTrash } from './WorkspaceMenu';
import WorkspaceBatchDialog from './WorkspaceBatchDialog';
import FolderIcon from './FolderIcon';
import { useClientPlatform } from '../clientPlatform';
import { SessionSources, type StationRow, type SessionCommand, type StationCommand } from './sessionSources';
import { For, Show, useContext, createSignal, createEffect, createMemo, on, onMount, onCleanup } from 'solid-js';
import { Portal } from 'solid-js/web';
import { isPhoneWeb, mobileBack } from '../mobile/browserLayout';
import { sessionStore, type Session } from '../stores/session';
import { composerDrafts, composerIdentity } from '../stores/composer';
import { sessionFromSummary, sessionTimestamp as normalizeTimestampMs, type SessionNavigator } from '../stores/sessionNavigation';
import { researchLink } from '../utils/sessionPlaces';
import {
  getMCPServers,
  getSessionList,
  getSessionUsageSummary,
  deleteSession as deleteSessionApi,
  clearWorkspaceSessions,
  previewWorkspaceSessionDeletion,
  archiveSession as archiveSessionApi,
  renameSession as renameSessionApi,
  bindSessionToResearch,
  unbindSessionFromResearch,
  bootstrapSession,
  getChatRuntimeStatus,
  hasActiveChatSocket,
  createWorkdir,
  deleteWorkdir,
  getDeletedWorkdirs,
  getWorkdirPurgeStatus,
  purgeWorkdir,
  restoreWorkdir,
  type DeletedWorkdirItem,
  type MCPServerStatus,
  type WorkdirItem,
} from '../api/client';
import { listResearchProjects } from '../api/research';
import { reviewDecisions } from '../api/humanReview';
import {
  taskRuntimeSessionOutcomeBadge,
  pendingQuestionSessions, sessionAttention, sessionWorkspaceId, type RuntimeNotice,
} from '../utils/sessionRuntimeNotices';
import { preferenceKeys, readPreference } from '../utils/userPreferences';
import UsageDetailModal, { formatUsageTokens } from './UsageDetailModal';
import { reorderSessions, sessionDragSort, stationSort } from '../utils/sessionReorder';
import {
  activityLabels, folderCommand, siteFolderPreferences, type FolderOperation, parseWorkspaceList, sessionActivity, sessionIsRunning, sessionWorkspaceKey, sidebarRuntime,
  resolveTaskWorkspace, workspaceAccentHue, workspaceActivity, type SessionActivity, type WorkspaceListPreferences,
} from '../utils/sessionWorkspaces';
import { watchWorkspaceMenus, watchSessionMenu } from '../utils/workspaceMenu';

function ActivityMenuIcon(props: { state?: SessionActivity }) {
  return <>
    <Show when={props.state}>{state =>
      <span class="session-workspace-activity" aria-hidden="true" data-activity={state()}>
        <Show when={state() === 'question'}>
          <svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor">
            <circle cx="8" cy="8" r="7"/>
            <path d="M5.9 6a2.1 2.1 0 0 1 4.2 0c0 1.8-2.1 1.8-2.1 3.2" fill="none" stroke="white" stroke-width="1.6" stroke-linecap="round"/>
            <circle cx="8" cy="11.7" r=".95" fill="white"/>
          </svg>
        </Show>
        <Show when={state() === 'review' || state() === 'permission'}>
          <svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor">
            <path d="M8 .6 14.5 3v4.2c0 4.2-3.7 7-6.5 8.2-2.8-1.2-6.5-4-6.5-8.2V3Z"/>
            <path d="M8 4.5v4" stroke="white" stroke-width="1.7" stroke-linecap="round"/>
            <circle cx="8" cy="11" r=".95" fill="white"/>
          </svg>
        </Show>
      </span>
    }</Show>
    <span class="session-workspace-more">⋯</span>
  </>;
}

interface SessionListProps {
  navigation: SessionNavigator;
  forgetWorkspace: (workspace: string, generation: number) => void;
  stationCommand?: StationCommand;
  workspaceLabel?: (id: string) => string;
  workdirs: () => WorkdirItem[];
  refreshDirectory: () => Promise<WorkdirItem[]>;
  reviewNotices: RuntimeNotice[];
  onFindings?: (snapshot?: import('../api/sessions').FindingSummary) => void;
  onOpenReview: (notice: RuntimeNotice) => void;
  onOpenInteraction: (sessionId: string, kind: 'permission' | 'question') => void;
  embedded?: boolean;
  onSelect?: () => void;
  width: number;
  onWidthChange?: (width: number) => void;
  onHide?: () => void;
  openCreateRequest?: number;
  onOpenHome?: () => void;
  onOpenHistory?: () => void;
}

export default function SessionList(props: SessionListProps) {
  let disposed = false;
  const inFlight = new Set<string>();
  const [mcpServers, setMcpServers] = createSignal<MCPServerStatus[]>([]);
  const [showWorkdirModal, setShowWorkdirModal] = createSignal(false);
  const [batchOpen, setBatchOpen] = createSignal(false);
  const [manageWorkdirs, setManageWorkdirs] = createSignal(false);
  const workdirs = () => props.workdirs();
  const [deletedWorkdirs, setDeletedWorkdirs] = createSignal<DeletedWorkdirItem[]>([]);
  const [selectedWorkdirName, setSelectedWorkdirName] = createSignal('');
  const [creatingSession, setCreatingSession] = createSignal(false);
  const [newWorkdirName, setNewWorkdirName] = createSignal('');
  const [workdirError, setWorkdirError] = createSignal('');
  const [deletingWorkdirName, setDeletingWorkdirName] = createSignal('');
  const [purgingWorkdirName, setPurgingWorkdirName] = createSignal('');
  const [restoringWorkdirName, setRestoringWorkdirName] = createSignal('');
  const [showUsageDetail, setShowUsageDetail] = createSignal(false);
  const [deletingSessionIds, setDeletingSessionIds] = createSignal<Record<string, boolean>>({});
  const [clearingWorkspace, setClearingWorkspace] = createSignal('');
  const [archiveCounts, setArchiveCounts] = createSignal(new Map<string, number>());
  const [contextMenu, setContextMenu] = createSignal<{sessionId:string;title:string;x:number;y:number;researchId:string;researchTitle:string;researchUnavailableReason:string;isResearch:boolean;station?:StationRow} | null>(null);
  const [renamingSession, setRenamingSession] = createSignal<{sessionId:string;title:string} | null>(null);
  const [deleteConfirmation, setDeleteConfirmation] = createSignal<{sessionId:string;title:string} | null>(null);
  const [sessionSearch, setSessionSearch] = createSignal('');
  const [searchOpen, setSearchOpen] = createSignal(false);
  let sessionMenuTrigger: HTMLElement | undefined;
  let menuFocusIndex = 0;
  let searchInput!: HTMLInputElement;
  let searchButton!: HTMLButtonElement;
  const closeSessionSearch = () => { setSessionSearch(''); setSearchOpen(false); searchButton.focus(); };
  const [sessionFilter, setSessionFilter] = createSignal<'all' | 'active' | 'attention' | 'completed' | 'later'>('all');
  const filtering = () => Boolean(sessionSearch().trim()) || sessionFilter() !== 'all';
  const [pinnedSessions, setPinnedSessions] = createSignal<string[]>(
    (() => { try { const value = JSON.parse(workspaceStorage().getItem('tcode.pinned-sessions') || '[]'); return Array.isArray(value) ? value.map(String) : []; } catch { return []; } })(),
  );
  let sessionScroll!: HTMLDivElement;
  const orderKey = `tcode.session-order:${readPreference('tcode_agent_identity_scope', 'local')}`;
  const [manualOrder, setManualOrder] = createSignal<string[]>((() => {
    try { const value: unknown = JSON.parse(workspaceStorage().getItem(orderKey) || '[]'); return Array.isArray(value) ? value.filter((id): id is string => typeof id === 'string') : []; } catch { return []; }
  })());
  const [dragSnapshot, setDragSnapshot] = createSignal<ReturnType<typeof sessionStore.sessions>>();
  const [sortAnnouncement, setSortAnnouncement] = createSignal('');
  const platform = useClientPlatform();
  const { ProjectFolders, CreateProject } = platform;
  const desktop = () => platform.surface === 'desktop';
  const workspacePreferenceKey=`${orderKey}:workspaces`;
  const savedView = (() => {
    try { return workspaceStorage().getItem(workspacePreferenceKey); } catch { return null; }
  })();
  const [view, setWorkspacePreferences] = createSignal(parseWorkspaceList(savedView));
  const [savingFolder, setSavingFolder] = createSignal(false);
  const workspacePreferences = createMemo(() => namedSite
    ? siteFolderPreferences(workdirs(), item => 'id:' + item.name, view()) : view());
  const [configuredView, setConfiguredView] = createSignal(!!savedView);
  const sources = useContext(SessionSources);
  const combined = () => !!sources?.combined();
  const localActive = () => !sources || sources.currentLocal();
  const grouped = () => configuredView() ? workspacePreferences().grouped : combined();
  createEffect(on(() => sources?.searchRequest(), request => {
    if (!request) return;
    setSearchOpen(true);
    queueMicrotask(() => searchInput?.focus());
  }));
  createEffect(on(localActive, () => setContextMenu(null), { defer: true }));
  const [editingProject, setEditingProject] = createSignal('');
  const [creatingProject, setCreatingProject] = createSignal(false);
  const editProjectFolders = async (id: string) => {
    try {
      const items = await props.refreshDirectory();
      if (items.some(item => item.name === id && item.project_name)) setEditingProject(id);
      else await showFeedback('这个工作区没有关联本机项目。可以在「新建任务 → 从本地文件夹创建工作区」选择目录。', {title:'编辑工作区'});
    } catch { await showFeedback('未能读取工作区，请重试。', {title:'编辑工作区'}); }
  };
  function saveWorkspaces(change:Partial<WorkspaceListPreferences>){
    const next={...view(), grouped: grouped(), ...change};
    setWorkspacePreferences(next);
    setConfiguredView(true);
    try{workspaceStorage().setItem(workspacePreferenceKey,JSON.stringify(next));}
    catch{setSortAnnouncement('工作区显示已更新，但本地存储不可用，重启后不会保留');}
  }
  onMount(() => {
    onCleanup(watchWorkspaceMenus(sessionScroll));
    const dispose = sessionDragSort(sessionScroll, {
      start: () => {setDragSnapshot(visibleSessions());setContextMenu(null);sessionScroll.querySelectorAll<HTMLDetailsElement>('.session-workspace-menu[open]').forEach(menu=>menu.open=false);},
      drop: (id, target, kind) => kind==='workspace'?moveWorkspace(id,target):persistSessionOrder(id, target),
      end: () => setDragSnapshot(undefined),
    });
    onCleanup(dispose);
    const dismiss=(event:PointerEvent)=>sessionScroll.querySelectorAll<HTMLDetailsElement>('.session-workspace-menu[open]').forEach(menu=>{if(!menu.contains(event.target as Node))menu.open=false;});
    document.addEventListener('pointerdown',dismiss);
    onCleanup(()=>document.removeEventListener('pointerdown',dismiss));
  });

  const getSessionDisplayTimestamp = (session: { updated_at?: number; created_at?: number }) => {
    const updatedAt = normalizeTimestampMs(session.updated_at, 0);
    if (updatedAt > 0) return updatedAt;
    return normalizeTimestampMs(session.created_at, Date.now());
  };


  const loadMCPStatus = async () => {
    const servers = await getMCPServers({ refreshFailed: true });
    if (disposed) return;
    setMcpServers(servers);
  };

  const loadUsageSummary = async () => {
    const summary = await getSessionUsageSummary({ includeArchived: true });
    if (disposed) return;
    if (summary?.total_usage) {
      sessionStore.replaceUsageStats(summary.total_usage);
    }
  };

  const sidebarReader = namedSite ? undefined : rowReader('sessions');
  let sidebarListRequest = 0;
  let archiveCountsRevision = 0;
  const getSidebarSessions = async () => {
    const revision = ++sidebarListRequest;
    const owner = composerIdentity();
    const result = await getSessionList({ includeArchiveCounts: true, reader:sidebarReader }).catch(error => {
      if (!disposed && owner === composerIdentity() && revision === sidebarListRequest) props.onFindings?.();
      throw error;
    });
    if (disposed || owner !== composerIdentity() || revision <= archiveCountsRevision) return;
    archiveCountsRevision = revision;
    props.onFindings?.(result.findings);
    setArchiveCounts(new Map(Object.entries(result.archiveCounts)));
    return result.sessions;
  };

  const loadSessions = async () => {
    try {
      const sessions = await getSidebarSessions();
      if (!sessions) return;
      const known = new Map(sessionStore.sessions().map(item => [item.session_id, item]));
      const frontendSessions = sessions.map(item => sessionFromSummary(item, known.get(item.session_id)));
      sessionStore.mergeSessions(frontendSessions, 'active');

      if (sessions.length > 0) {
        const backendIds = new Set(frontendSessions.map(s => s.session_id));
        // Always hydrate the active session from backend after refresh.
        const currentId = sessionStore.currentSessionId();
        const targetSessionId =
          currentId && backendIds.has(currentId) ? currentId : sessions[0].session_id;

        if (targetSessionId) await props.navigation.open(targetSessionId, {hydrate: true});
      }
    } catch (e) {
      console.error('Failed to load sessions:', e);
    }
  };

  const refreshTaskRuntimeSummaries = async () => {
    try {
      // The server returns all visible top-level active sessions. Reconcile
      // removals as well as links, including changes made in another window.
      // Do not undo a create, archive or rebind while the request was in flight.
      const before = new Map(sessionStore.sessions().map(item => [item.session_id, item]));
      const summaries = await getSidebarSessions();
      if (!summaries) return;
      const current = new Map(sessionStore.sessions().map(item => [item.session_id, item]));
      const incoming = summaries.flatMap(item => {
        const known = current.get(item.session_id);
        const prior = before.get(item.session_id);
        if (prior && !known || known?.is_archived && !prior?.is_archived) return [];
        if (known && (!prior || known.title !== prior.title || researchLink(known) !== researchLink(prior)
          || known.completed_reply_id !== prior.completed_reply_id)) return [known];
        const summary = sessionFromSummary(item, known);
        if (known) {
          summary.updated_at = Math.max(known.updated_at, summary.updated_at);
          summary.agent_name = known.agent_name || summary.agent_name;
        }
        return [summary];
      });
      for (const [id, item] of current) {
        if (!item.is_archived && (!before.has(id) || before.get(id)?.is_archived)) incoming.push(item);
      }
      const active = sessionStore.currentSessionId();
      sessionStore.mergeSessions(incoming, 'active');
      const next = sessionStore.currentSessionId();
      if (next && active !== next) await props.navigation.open(next, {hydrate: true});
    } catch (e) {
      console.error('Failed to refresh session runtime summaries:', e);
    }
  };

  // A review can close without a new chat turn. Reconcile its active count
  // with the queue and coalesce decisions and replies arriving together.
  // Row timestamps often stay unchanged across polls. Keep relative labels
  // current without reloading sessions or adding a timer per row.
  const [displayNow, setDisplayNow] = createSignal(Date.now());
  let refreshTimer: ReturnType<typeof setTimeout> | undefined;
  const scheduleSummaryRefresh = () => {
    clearTimeout(refreshTimer);
    refreshTimer = setTimeout(() => void refreshTaskRuntimeSummaries(), 150);
  };
  createEffect(on(sessionStore.finishedTurnVersion, scheduleSummaryRefresh, { defer: true }));

  onMount(() => {
    const poll = async (key: string, action: () => Promise<void>) => {
      if (disposed || document.hidden || inFlight.has(key)) return;
      inFlight.add(key);
      try { await action(); }
      catch (error) { console.error('Sidebar refresh failed:', error); }
      finally { inFlight.delete(key); }
    };
    // The installed page already has an outer multi-site list and a verified
    // selection. A second hidden list must never pick a different session.
    window.addEventListener('tcode-finding-review-changed', scheduleSummaryRefresh);
    onCleanup(() => window.removeEventListener('tcode-finding-review-changed', scheduleSummaryRefresh));
    if (installedOwner) {
      // Backfill once for secondary actions (history, search and deletion).
      // The navigation target already has a verified detail. Refresh only
      // after selection, and reconcile local changes while the list travels.
      let started = false;
      createEffect(() => {
        if (sessionStore.currentSessionId() && !started) {
          started = true;
          queueMicrotask(() => { if (!disposed) void poll('runtime', refreshTaskRuntimeSummaries); });
        }
      });
      onCleanup(() => { disposed = true; });
      return;
    }
    reviewDecisions.addEventListener('resolved', scheduleSummaryRefresh);
    if (!namedSite) void poll('mcp', loadMCPStatus);
    const mcpInterval = namedSite ? undefined : setInterval(() => void poll('mcp', loadMCPStatus), 30000);
    const updateClock = () => {
      if (!document.hidden) setDisplayNow(Date.now());
    };
    document.addEventListener('visibilitychange', updateClock);
    const runtimeInterval = setInterval(() => {
      updateClock();
      void poll('runtime', refreshTaskRuntimeSummaries);
      // Workspace labels can change without a session event (even on empty
      // projects). Update only the index. A draft must never be rehydrated.
      if (namedSite && !clearingWorkspace() && !workspaceMutationActive()) void poll('folders', async () => {
        const before = workdirs();
        const after = await props.refreshDirectory();
        if (!disposed && (deletedWorkdirs().length || before.length !== after.length ||
            before.some((row, i) => row.name !== after[i].name || row.generation !== after[i].generation))) {
          await refreshDeleted();
        }
      });
    }, 10000);
    const usageInterval = setInterval(() => void poll('usage', loadUsageSummary), 10000);
    const closeContextMenu = (event?: Event) => {
      if (event?.target instanceof Element && event.target.closest('.session-context-menu')) return;
      setContextMenu(null);
    };
    const closeContextMenuOnKey = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || !contextMenu()) return;
      event.preventDefault();
      event.stopPropagation();
      closeContextMenu();
      sessionMenuTrigger?.focus({preventScroll:true});
    };
    document.addEventListener('pointerdown', closeContextMenu);
    document.addEventListener('keydown', closeContextMenuOnKey);
    const menuHost = sessionScroll.closest('.studio-explorer') ?? sessionScroll;
    menuHost.addEventListener('scroll', closeContextMenu, true);
    window.addEventListener('blur', closeContextMenu);
    void loadSessions();
    void poll('deleted', refreshDeleted);
    void poll('usage', loadUsageSummary);
    onCleanup(() => {
      disposed = true;
      reviewDecisions.removeEventListener('resolved', scheduleSummaryRefresh);
      clearTimeout(refreshTimer);
      clearInterval(mcpInterval);
      clearInterval(runtimeInterval);
      document.removeEventListener('visibilitychange', updateClock);
      clearInterval(usageInterval);
      document.removeEventListener('pointerdown', closeContextMenu);
      document.removeEventListener('keydown', closeContextMenuOnKey);
      menuHost.removeEventListener('scroll', closeContextMenu, true);
      window.removeEventListener('blur', closeContextMenu);
    });
  });

  // Opening reads the busy flag. Finishing a create must not replay the last request.
  createEffect(on(() => props.openCreateRequest, request => {
    if (request) void openWorkdirModal();
  }));

  const formatTime = (timestamp: number) => {
    const date = new Date(timestamp);
    const diffMs = displayNow() - date.getTime();
    const diffMins = Math.floor(diffMs / 60000);
    const diffHours = Math.floor(diffMs / 3600000);
    const diffDays = Math.floor(diffMs / 86400000);

    if (diffMins < 1) return '刚刚';
    if (diffMins < 60) return `${diffMins} 分钟前`;
    if (diffHours < 24) return `${diffHours} 小时前`;
    if (diffDays < 7) return `${diffDays} 天前`;
    return date.toLocaleDateString();
  };

  const workspaceMutationActive = () => Boolean(
    creatingSession() || savingFolder() || deletingWorkdirName() || purgingWorkdirName() || restoringWorkdirName(),
  );
  mobileBack(showWorkdirModal, () => {
    if (!workspaceMutationActive()) setShowWorkdirModal(false);
  });
  const pendingWorkdir = () => newWorkdirName().trim();
  const selectedRow = () => pendingWorkdir() ? '' : selectedWorkdirName();
  const chooseWorkdir = (name: string) => {
    setNewWorkdirName('');
    setSelectedWorkdirName(name);
    setWorkdirError('');
  };

  let trashRequest = 0;
  const trashItems = createMemo(() => deletedWorkdirs().filter(item =>
    ['deleted', 'purging', 'purge_failed'].includes(item.status)
      && !workdirs().some(active => active.name === item.workspace_id)));
  const refreshDeleted = async () => {
    const owner = siteScope();
    const current = ++trashRequest;
    const deleted = await getDeletedWorkdirs();
    if (!disposed && trashRequest === current && owner === siteScope()) setDeletedWorkdirs(deleted);
  };
  onMount(() => {
    const reconcile = (event: Event) => {
      const item = (event as CustomEvent<DeletedWorkdirItem>).detail;
      if (item?.generation && item.status === 'deleted') props.forgetWorkspace(item.workspace_id, item.generation);
      void refreshDeleted().catch(() => undefined);
    };
    window.addEventListener('tcode:storage-purge', reconcile);
    onCleanup(() => window.removeEventListener('tcode:storage-purge', reconcile));
  });
  const refreshWorkdirs = async () => {
    const [items] = await Promise.all([props.refreshDirectory(), refreshDeleted()]);
    return items;
  };

  const openWorkdirModal = async (preferred?: string) => {
    const owner = siteScope();
    if (creatingSession()) return;
    const current = await refreshWorkdirs();
    if (disposed || owner !== siteScope() || showWorkdirModal()) return;
    const active = preferred || sessionWorkspaceId(sessionStore.currentSession());
    chooseWorkdir(current.find(row => row.name === active)?.name || (preferred ? '' : current[0]?.name || ''));
    setManageWorkdirs(false);
    setShowWorkdirModal(true);
  };

  const handleNewSession = () => {
    void openWorkdirModal();
  };

  const handleCreateWorkdir = async (name: string) => {
    const owner = siteScope();
    const active = () => !disposed && owner === siteScope() && showWorkdirModal();
    const deletedMatch = deletedWorkdirs().find((item) => item.workspace_id === name || item.display_name === name);
    if (deletedMatch) {
      if (deletedMatch.status === 'purged') {
        const confirmed = await confirmAction(
          `工作区“${name}”已永久删除，但仍有残留目录。清理残留并创建新工作区吗？旧文件和会话不会恢复。`,
        );
        if (!confirmed || !active()) return;
      } else {
        if (deletedMatch.status !== 'deleted') {
          setWorkdirError(
            deletedMatch.status === 'deleting'
              ? `工作区“${name}”上次删除未完成，请先在回收站中恢复或重试删除。`
              : deletedMatch.status === 'purge_failed'
              ? `工作区“${name}”永久删除失败，请先在回收站中重试清理。`
              : `工作区“${name}”正在清理，请稍后再创建。`,
          );
          return;
        }
        if (!deletedMatch.files_present) {
          setWorkdirError(`回收站中“${name}”的文件已不存在，请先永久删除该记录。`);
          return;
        }
        const confirmed = await confirmAction(
          `工作区“${name}”在回收站。要先恢复它和原有文件、会话吗？`,
        );
        if (confirmed && active()) await handleRestoreWorkdir(deletedMatch.workspace_id);
        // Restoring a deleted project never implicitly starts a new session.
        return;
      }
    }
    const created = await createWorkdir(name);
    if (!active()) return;
    if (!created?.name) throw new Error('无法确认新工作区，请刷新工作区列表。');
    const current = await refreshWorkdirs();
    if (!active()) return;
    if (!current.some(row => row.name === created.name)) throw new Error('工作区列表已变化，请重新打开并确认。');
    chooseWorkdir(created.name);
    if (created.warning) { setWorkdirError(created.warning); return; }
    return created.name;
  };

  const removalLabel = (title: string, id: string) => {
    const original = workdirs().find(d => d.name === id)?.display_name || id;
    const suffix = original === title ? '' : '（' + original + '）';
    return (namedSite ? (siteName() || '本站') : '本机') + ' · ' + title + suffix;
  };

  const handleDeleteWorkdir = async (name: string, title?: string) => {
    if (clearingWorkspace() || workspaceMutationActive()) return;
    const label = title || workdirs().find(d => d.name === name)?.display_name || name;
    const owner = siteScope();
    setDeletingWorkdirName(name);
    setWorkdirError('');
    try {
      const preview = namedSite ? await previewWorkspaceSessionDeletion(name) : undefined;
      if (disposed || owner !== siteScope()) return;
      if (!await confirmTrash(removalLabel(label, name), !namedSite) || disposed || owner !== siteScope()) return;
      await deleteWorkdir(name, preview?.confirmation_token);
      const remaining = await refreshWorkdirs();
      await (namedSite ? refreshTaskRuntimeSummaries() : loadSessions());
      if (selectedWorkdirName() === name) {
        setSelectedWorkdirName(remaining[0]?.name || '');
      }
    } catch (e) {
      const changed = (e as {status?: number})?.status === 409;
      const refreshed = namedSite && await refreshWorkdirs().then(() => true, () => false);
      if (disposed || owner !== siteScope()) return;
      const reason = changed && refreshed ? '工作区内容已变化，请核对最新列表后再确认。'
        : e instanceof Error ? e.message : '删除工作区失败';
      if (showWorkdirModal()) setWorkdirError(reason);
      else await showFeedback(reason, changed ? { title: '请重新核对', tone: 'info' } : undefined);
    } finally {
      setDeletingWorkdirName('');
    }
  };

  const handleRestoreWorkdir = async (name: string) => {
    const owner = siteScope();
    setRestoringWorkdirName(name);
    setWorkdirError('');
    try {
      await restoreWorkdir(name);
      if (disposed || owner !== siteScope()) return;
      const current = await refreshWorkdirs();
      if (disposed || owner !== siteScope()) return;
      await (namedSite ? refreshTaskRuntimeSummaries() : loadSessions());
      if (!disposed && owner === siteScope()) chooseWorkdir(current.some(row => row.name === name) ? name : '');
    } catch (e) {
      const reason = e instanceof Error ? e.message : '恢复工作区失败';
      if (showWorkdirModal()) setWorkdirError(reason);
      else await showFeedback(reason);
      await refreshDeleted().catch(() => undefined);
    } finally {
      setRestoringWorkdirName('');
    }
  };

  const handlePurgeWorkdir = async (name: string) => {
    const item = deletedWorkdirs().find(d => d.workspace_id === name);
    if (!item || workspaceMutationActive() || clearingWorkspace()) return;
    const owner = siteScope();
    const account = composerIdentity();
    const current = () => !disposed && siteScope() === owner && account === composerIdentity();
    const label = item.display_name || name;
    setPurgingWorkdirName(name);
    setWorkdirError('');
    try {
      const token = namedSite ? await siteWorkspacePurge(item) : undefined;
      if (!current() || !await confirmPurge(namedSite ? siteName() || '本站' : '本机',
          label, item.list_alias, item.status === 'purged') || !current()) return;
      if (namedSite) {
        await siteWorkspacePurge(item, token);
        if (current() && item.status === 'deleted' && item.generation) props.forgetWorkspace(name, item.generation);
        if (current()) await refreshDeleted();
        if (current() && deletedWorkdirs().some(d => d.workspace_id === name && d.status === 'purging')) {
          await new Promise(resolve => setTimeout(resolve, 650));
          if (current()) await refreshDeleted();
        }
        return;
      }
      const accepted = await purgeWorkdir(name, item.updated_at);
      if (current() && item.status === 'deleted' && accepted.status === 'purging' && item.generation)
        props.forgetWorkspace(name, item.generation);
      for (let attempt = 0; attempt < 600 && current(); attempt++) {
        await new Promise(resolve => setTimeout(resolve, attempt === 0 ? 350 : 1000));
        if (!current()) return;
        const status = await getWorkdirPurgeStatus(name);
        await refreshDeleted();
        if (status.status === 'purged') return;
        if (status.status === 'purge_failed') throw Error(status.error || '永久删除失败，可以重试清理。');
        if (status.status !== 'purging' || !status.running) throw Error('请刷新后核对清理状态。');
      }
      if (current()) throw Error('仍在后台清理，请稍后再查看。');
    } catch (e) {
      if (!current()) return;
      const reason = e instanceof Error ? e.message : '未能确认工作区状态，请刷新后核对。';
      if (showWorkdirModal()) setWorkdirError(reason);
      else await showFeedback(reason);
      if (current()) await refreshDeleted().catch(() => undefined);
    } finally {
      setPurgingWorkdirName('');
    }
  };

  const handleConfirmCreateSession = async (start: boolean) => {
    if (workspaceMutationActive() || !showWorkdirModal()) return;
    const owner = siteScope();
    const active = () => !disposed && owner === siteScope() && showWorkdirModal();
    setCreatingSession(true);
    setWorkdirError('');
    try {
      const selected = await resolveTaskWorkspace(workdirs(), selectedRow(), pendingWorkdir(), handleCreateWorkdir);
      if (!start || !selected || !active()) return;
      const agentName = readPreference(preferenceKeys.agent, 'build');
      const resp = await bootstrapSession(agentName, undefined, selected);
      if (!active()) return;
      if (!resp?.session_id) throw new Error('未确认新会话，请先检查会话列表。');
      await loadSessions();
      if (!active()) return;
      await handleSelectSession(resp.session_id);
      setShowWorkdirModal(false);
    } catch (e) {
      if (active()) setWorkdirError(e instanceof Error ? e.message : '创建失败，请检查工作区。');
    } finally {
      setCreatingSession(false);
    }
  };

  const handleSelectSession = async (sessionId: string) => {
    sources?.onLocal();
    const opened = await props.navigation.open(sessionId);
    if (!disposed && opened && (window.innerWidth < 1024 || isPhoneWeb())) props.onSelect?.();
    return opened;
  };

  const handleDeleteSession = async (sessionId: string) => {
    if (deletingSessionIds()[sessionId]) return;
    setDeletingSessionIds(prev => ({ ...prev, [sessionId]: true }));
    sessionStore.setStatus('正在删除会话...');
    const account = composerIdentity();
    if (!namedSite) sessionStore.deleteSession(sessionId);
    try {
      await deleteSessionApi(sessionId);
      if (account !== composerIdentity()) return;
      composerDrafts.forgetSessions([sessionId]);
      if (namedSite) {
        tellShell({kind: 'removed', session_id: sessionId});
        sessionStore.deleteSession(sessionId);
      }
      sessionStore.setStatus('');
    } catch (err) {
      console.error('Failed to delete session on backend:', err);
      sessionStore.setStatus(err instanceof Error ? err.message : '删除会话失败');
      if (namedSite) await showFeedback(err instanceof Error ? err.message : '删除未完成，请核对会话');
      else await loadSessions();
    } finally {
      setDeletingSessionIds(prev => {
        const next = { ...prev };
        delete next[sessionId];
        return next;
      });
    }
  };

  const handleClearWorkspaceSessions = async (workspaceId: string, title: string) => {
    if (clearingWorkspace() || workspaceMutationActive()) return;
    const account = composerIdentity();
    setClearingWorkspace(workspaceId);
    try {
      const preview = await previewWorkspaceSessionDeletion(workspaceId);
      if (disposed) return;
      if (!await confirmClear(removalLabel(title, workspaceId), preview, !namedSite) || disposed) return;

      sessionStore.setStatus('正在清空工作区会话…');
      if (account !== composerIdentity()) return;
      const result = await clearWorkspaceSessions(workspaceId, preview.confirmation_token);
      if (disposed || account !== composerIdentity()) return;
      if (!result.failed_count) {
        archiveCountsRevision = sidebarListRequest;
        const remaining = new Map(archiveCounts());
        remaining.delete(workspaceId);
        setArchiveCounts(remaining);
      }
      const previous = sessionStore.currentSessionId();
      composerDrafts.forgetSessions(result.deleted_ids);
      sessionStore.deleteSessions(result.deleted_ids);
      if (namedSite && previous === sessionStore.currentSessionId()) await refreshTaskRuntimeSummaries();
      else await loadSessions();
      if (disposed) return;
      sessionStore.setStatus('');
      if (result.failed_count) {
        await showFeedback(`有 ${result.failed_count} 条会话记录删除未完成。可以重新打开菜单，查看剩余会话后重试。`, { title: '会话清空未完成' });
      }
    } catch (error) {
      if (disposed) return;
      if (namedSite) await Promise.all([refreshWorkdirs().catch(() => undefined), refreshTaskRuntimeSummaries()]);
      else await loadSessions();
      if (disposed) return;
      sessionStore.setStatus('');
      await showFeedback(error instanceof Error ? error.message : '清空工作区会话失败');
    } finally {
      setClearingWorkspace('');
    }
  };

  const handleArchiveSession = async (sessionId: string) => {
    try {
      const archived = await archiveSessionApi(sessionId);
      tellShell({kind: 'removed', session_id: sessionId});
      sessionStore.markSessionArchived(
        sessionId,
        archived.archived_at ? archived.archived_at * 1000 : Date.now(),
      );
      if (desktop()) void refreshTaskRuntimeSummaries();
    } catch (err) {
      console.error('Failed to archive session on backend:', err);
      await showFeedback(err instanceof Error ? err.message : '归档会话失败');
    }
  };

  const handleRenameSession = async (sessionId: string, nextTitle: string) => {
    if (renamingSession()?.sessionId !== sessionId) return;
    const trimmed = nextTitle.trim();
    setRenamingSession(null);
    if (!trimmed) return;

    try {
      const renamed = await renameSessionApi(sessionId, trimmed);
      tellShell({kind: 'updated'});
      sessionStore.setSessions((prev) =>
        prev.map((session) =>
          session.session_id === sessionId
            ? {
                ...session,
                title: renamed.title,
                updated_at: normalizeTimestampMs(renamed.updated_at),
              }
            : session,
        ),
      );
      if (sessionStore.currentSessionId() === sessionId) {
        sessionStore.setMessages((prev) => [...prev]);
      }
    } catch (err) {
      console.error('Failed to rename session:', err);
      await showFeedback(err instanceof Error ? err.message : '重命名会话失败');
    }
  };

  function sessionAction(action: SessionCommand, sessionId: string, title: string) {
    if (action === 'rename') setRenamingSession({ sessionId, title });
    if (action === 'delete') setDeleteConfirmation({ sessionId, title });
    if (action === 'archive') void handleArchiveSession(sessionId);
    if (action === 'research') window.dispatchEvent(new CustomEvent('tcode-open-research-center'));
  }

  if (installedOwner) {
    createEffect(on(() => props.stationCommand, request => {
      if (!request) return;
      request.consume();
      const target = sessionStore.currentSession();
      if (target?.session_id !== request.id || target.is_archived) return;
      sessionAction(request.action, request.id, target.title || '新会话');
    }));
    createEffect(on(sessionStore.currentSessionId, () => {
      setRenamingSession(null); setDeleteConfirmation(null);
    }, {defer: true}));
  }

  const directServerCount = () => mcpServers().filter((server) => server.user_callable).length;
  const directConnectedCount = () => mcpServers().filter((server) => server.user_callable && server.connected).length;
  const routedServerCount = () => mcpServers().filter((server) => !server.user_callable).length;
  const togglePinnedSession = (event: Event, sessionId: string) => {
    event.stopPropagation();
    setPinnedSessions(previous => {
      const next = previous.includes(sessionId) ? previous.filter(id => id !== sessionId) : [...previous, sessionId];
      workspaceStorage().setItem('tcode.pinned-sessions', JSON.stringify(next));
      return next;
    });
  };
  const openSessionMenu = async (event: MouseEvent, sessionId: string, title: string, station?: StationRow) => {
    event.preventDefault();
    event.stopPropagation();
    sessionMenuTrigger = event.currentTarget as HTMLElement;
    const rect = sessionMenuTrigger.getBoundingClientRect();
    const keyboard = event.clientX === 0 && event.clientY === 0;
    menuFocusIndex = 0;
    if (station && !station.enabled) return;
    const session = station ? undefined : sessionStore.sessions().find(item => item.session_id === sessionId);
    const pendingMenu = {
      sessionId, title, station, researchId: '', researchTitle: '',
      researchUnavailableReason: '正在读取研究课题…',
      isResearch: Boolean(researchLink(session)),
      x: keyboard ? rect.left : event.clientX,
      y: keyboard ? rect.bottom : event.clientY,
    };
    setContextMenu(pendingMenu);
    // Neither a menu nor its async research lookup may borrow a local session
    // with the same ID. The site authorizes each action in its own Web view.
    if (station || namedSite) return;
    let researchId = '';
    let researchTitle = '';
    let researchUnavailableReason = '';
    if (!researchLink(session)) {
      const workspaceId = String(
        session?.workspace_id
        || session?.metadata?.workspace_id
        || session?.workdir_name
        || '',
      ).trim();
      if (!workspaceId) {
        researchUnavailableReason = '该会话缺少 Workspace 信息';
      } else {
        try {
          const result = await listResearchProjects(workspaceId, false);
          const project = (result.projects || []).find(item => item.status !== 'archived');
          researchId = project?.research_id || '';
          researchTitle = project?.title || '';
          if (!project) researchUnavailableReason = '请先在研究中心确认当前课题';
        } catch (error) {
          researchUnavailableReason = '研究课题读取失败，请重试';
          console.error('Failed to load current Research Project:', error);
        }
      }
    }
    // Do not reopen a dismissed menu or overwrite a newer right-click request.
    if (contextMenu() === pendingMenu) setContextMenu({ ...pendingMenu, researchId, researchTitle, researchUnavailableReason });
  };
  const handleBindSessionToResearch = async (event: Event, menu: NonNullable<ReturnType<typeof contextMenu>>) => {
    event.stopPropagation();
    if (!await confirmAction(`将“${menu.title || '当前会话'}”关联到课题“${menu.researchTitle}”？\n会话将出现在该课题中，并受课题归档规则影响；关联不代表全部消息都纳入研究档案。`)) return;
    try {
      const updated = await bindSessionToResearch(menu.sessionId, menu.researchId);
      sessionStore.setSessions(previous => previous.map(item => item.session_id === menu.sessionId ? {
        ...item,
        mode: 'research',
        research_id: menu.researchId,
        mode_source: updated.mode_source || 'user_confirmed',
        metadata: {...(item.metadata || {}), mode: 'research', research_id: menu.researchId, mode_source: updated.mode_source || 'user_confirmed'},
      } : item));
      if (sessionStore.currentSessionId() === menu.sessionId) sessionStore.setMessages(previous => [...previous]);
    } catch (error) {
      await showFeedback(error instanceof Error ? error.message : '未能关联到课题');
    }
  };
  const handleUnbindSessionFromResearch = async (event: Event, menu: NonNullable<ReturnType<typeof contextMenu>>) => {
    event.stopPropagation();
    if (!await confirmAction(`解除“${menu.title || '当前会话'}”与课题的关联？聊天记录和已经产生的研究数据仍会保留。`)) return;
    try {
      const updated = await unbindSessionFromResearch(menu.sessionId);
      sessionStore.setSessions(previous => previous.map(item => {
        if (item.session_id !== menu.sessionId) return item;
        const metadata = {...(item.metadata || {})};
        delete metadata.research_id;
        metadata.mode = 'general';
        metadata.mode_source = updated.mode_source || 'user_unbound';
        return {...item, mode: 'general', research_id: undefined, mode_source: updated.mode_source || 'user_unbound', metadata};
      }));
      if (sessionStore.currentSessionId() === menu.sessionId) sessionStore.setMessages(previous => [...previous]);
    } catch (error) {
      await showFeedback(error instanceof Error ? error.message : '未能解除课题关联');
    }
  };
  const orderedSessions = createMemo(() => {
    const pinned = new Set(desktop()?[]:pinnedSessions());
    const rank = new Map(manualOrder().map((id,index) => [id,index]));
    return sessionStore.sessions().filter(session => !session.is_archived).sort((a,b) =>
      Number(pinned.has(b.session_id))-Number(pinned.has(a.session_id)) ||
      (rank.get(a.session_id) ?? -1)-(rank.get(b.session_id) ?? -1) ||
      normalizeTimestampMs(b.created_at,0)-normalizeTimestampMs(a.created_at,0) || a.session_id.localeCompare(b.session_id));
  });
  const isLive = (id: string) => sessionStore.currentSessionId() === id || hasActiveChatSocket(id);
  const rowRuntime = (session: Session) => sidebarRuntime(session, sessionStore.getSessionRuntimeState(session.session_id),
    isLive(session.session_id));
  const pendingQuestions = createMemo(() => pendingQuestionSessions(sessionStore.sessions(), sessionStore.questionHistory(), isLive));
  const reviewsBySession = createMemo(() => new Map(props.reviewNotices.map(n => [n.sessionId, n])));
  const attention = (session: Session) => sessionAttention(session.session_id, rowRuntime(session),
    pendingQuestions().has(session.session_id), reviewsBySession().get(session.session_id), Boolean(session.pending_permission_id));
  const pendingAction = (session: Session) => attention(session)?.kind;
  const openSessionRow = (session: Session) => {
    const id = session.session_id;
    const action = sessionFilter() === 'attention' ? attention(session) : null;
    if (action?.kind === 'review') { sources?.onLocal(); return props.onOpenReview(action.notice); }
    void handleSelectSession(id).then(async opened => {
      if (!opened || !action || sessionStore.currentSessionId() !== id) return;
      await getChatRuntimeStatus(id);
      if (sessionStore.currentSessionId() === id) props.onOpenInteraction(id, action.kind);
    });
  };

  const running = (session: Session) => sessionIsRunning(session, rowRuntime(session));
  const snooze = createSnooze(orderKey + ':later', sessionStore.sessions, running, attention,
    () => setSortAnnouncement('暂缓状态仅在本次打开时有效'));
  const laterCount = createMemo(() => sessionStore.sessions().filter(s=>!s.is_archived && snooze.get(s.session_id)).length);
  const deferSession = (id:string, hours:number|'attention'|'tomorrow', finish=false) => {
    setContextMenu(null);
    if (!snooze.change(id,typeof hours==='number'?hours*3600000:hours,finish)) {
      setSortAnnouncement('这项任务需要处理，已保留显示');
      return;
    }
    setSortAnnouncement(hours ? '已移至稍后查看，任务继续运行' : '已恢复显示');
    if (!hours && !laterCount()) setSessionFilter('all');
  };
  // The status filter can hide a running sibling. A folded folder still represents the whole workspace.
  const activityByWorkspace = createMemo(() => grouped() && workspacePreferences().collapsed.length && !sessionSearch().trim()
    ? workspaceActivity(orderedSessions(), running, pendingAction) : undefined);
  const visibleSessions = createMemo(() => {
    if (dragSnapshot()) return dragSnapshot()!;
    const query = sessionSearch().trim().toLocaleLowerCase();
    const filter = sessionFilter();
    return orderedSessions().filter(session => {
      if (session.is_archived) return false;
      if (query && ![session.title, props.workspaceLabel?.(session.workspace_id || session.workdir_name || ''), session.workdir_name, session.workdir, workspacePreferences().names[sessionWorkspaceKey(session)]].some(value => String(value || '').toLocaleLowerCase().includes(query))) return false;
      if (filter === 'later') return !!snooze.get(session.session_id);
      if (filter === 'all') return !!query || !snooze.get(session.session_id);
      if (filter === 'active') return running(session);
      const outcome = taskRuntimeSessionOutcomeBadge(session.task_runtime, session.goal_terminal_status, session.goal_status);
      const completed = outcome?.status === 'completed' || (!outcome && !session.goal_terminal_status && !session.goal_status
        && ['completed', 'complete', 'succeeded', 'success'].includes(String(session.status || '').toLowerCase()));
      const pending = ['waiting_data', 'waiting_answer', 'waiting_review', 'needs_input', 'budget_exhausted'].includes(session.goal_status || '');
      return (filter === 'attention' && (pending || attention(session))) || (filter === 'completed' && completed);
    });
  });
  const sortGroup = (id:string) => {
    const moving=visibleSessions().find(session=>session.session_id===id);
    if (!moving) return [];
    return visibleSessions().filter(session => sessionSortGroup(session) === sessionSortGroup(moving)).map(session=>session.session_id);
  };
  const sessionSortGroup = (session: ReturnType<typeof sessionStore.sessions>[number]) => {
    const workspace = desktop() || grouped() ? sessionWorkspaceKey(session) : '';
    return desktop() ? workspace : `${workspace}:${pinnedSessions().includes(session.session_id)}`;
  };
  function persistSessionOrder(id:string,target:string) {
    const order = reorderSessions(orderedSessions().map(session=>session.session_id),sortGroup(id),id,target);
    setManualOrder(order);
    try {workspaceStorage().setItem(orderKey,JSON.stringify(order));setSortAnnouncement('会话顺序已保存');}
    catch {setSortAnnouncement('会话顺序已调整，但本地存储不可用，重启后不会保留');}
  }
  const moveSession = (id:string,delta:number) => {const group=sortGroup(id),target=group[group.indexOf(id)+delta];if(target)persistSessionOrder(id,target);};
  const workspaceGroups=createMemo(()=>{
    const groups=new Map<string,{id:string;title:string;sessions:ReturnType<typeof sessionStore.sessions>}>();
    for(const session of visibleSessions()){
      const id=sessionWorkspaceKey(session);
      if(!groups.has(id))groups.set(id,{id,title:workspacePreferences().names[id]||props.workspaceLabel?.(session.workspace_id || session.workdir_name || '')||session.workdir_name||session.workspace_id||session.workdir?.split('/').filter(Boolean).slice(-1)[0]||'未分配工作区',sessions:[]});
      groups.get(id)!.sessions.push(session);
    }
    if (!sessionSearch().trim() && sessionFilter() === 'all') {
      for (const workspace of workdirs()) {
        const id = `id:${workspace.name}`;
        if (groups.has(id)) continue;
        const title = workspacePreferences().names[id] || props.workspaceLabel?.(workspace.name)
          || workspace.project_name || workspace.display_name || workspace.name;
        groups.set(id, { id, title, sessions: [] });
      }
    }
    const preferences=workspacePreferences(),rank=new Map(preferences.order.map((id,i)=>[id,i]));
    return [...groups.values()].sort((a,b)=>Number(preferences.pinned.includes(b.id))-Number(preferences.pinned.includes(a.id))||(rank.get(a.id)??-1)-(rank.get(b.id)??-1));
  });
  const workspaceMoveGroup=(id:string)=>workspaceGroups().filter(group=>workspacePreferences().pinned.includes(group.id)===workspacePreferences().pinned.includes(id)).map(group=>group.id);
  async function organize(operation: FolderOperation, ids: string[], label?: string) {
    const source = siteScope();
    if (!source || !namedSite || disposed || clearingWorkspace() || workspaceMutationActive()) return;
    const rows = new Map(workdirs().map(item => ['id:' + item.name, item]));
    const current = () => !disposed && siteScope() === source;
    setSavingFolder(true);
    try {
      const entries = ids.map(id => {
        const row = rows.get(id);
        if (!row?.generation) throw Error('工作区已变化，请刷新后重试。');
        return { workspace_id: row.name, generation: row.generation };
      });
      const response = await fetch('/api/v1/workbench', {
        method: 'POST', cache: 'no-store', redirect: 'error', signal: AbortSignal.timeout(15000),
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(folderCommand(operation, entries, label)),
      });
      if (!response.ok || (await response.json()).result?.status !== 'saved') throw Error();
      if (current()) await props.refreshDirectory();
    } catch {
      if (current()) {
        await props.refreshDirectory().catch(() => undefined);
        await showFeedback('未能确认工作区列表的更改，请刷新后核对。');
      }
    } finally {
      if (current()) setSavingFolder(false);
    }
  }
  function renameWorkspace(id: string, name: string) {
    if (namedSite) return void organize('rename', [id], name);
    saveWorkspaces({ names: { ...workspacePreferences().names, [id]: name } });
  }
  function moveWorkspace(id:string,target:string){
    const all=[...new Set([...workspacePreferences().order,...orderedSessions().map(sessionWorkspaceKey),...workspaceGroups().map(group=>group.id)])];
    const order = reorderSessions(all, workspaceMoveGroup(id), id, target);
    if (namedSite) return void organize('order', order);
    saveWorkspaces({ order });
  }
  const stepWorkspace=(id:string,delta:number)=>{const group=workspaceMoveGroup(id),target=group[group.indexOf(id)+delta];if(target)moveWorkspace(id,target);};
  const toggleWorkspace = (key: 'pinned'|'collapsed', id: string) => {
    const ids = workspacePreferences()[key];
    if (namedSite && key === 'pinned') return void organize(ids.includes(id) ? 'unpin' : 'pin', [id]);
    saveWorkspaces({ [key]: ids.includes(id) ? ids.filter(value => value !== id) : [...ids, id] });
  };
  type Menu = NonNullable<ReturnType<typeof contextMenu>>;
  const menuAction = (menu: Menu, action: SessionCommand) => {
    setContextMenu(null);
    if (menu.station) menu.station.select(action);
    else sessionAction(action, menu.sessionId, menu.title);
  };
  const moveFromMenu = (menu: Menu, step: number) => {
    setContextMenu(null);
    if (menu.station) menu.station.move(step);
    else moveSession(menu.sessionId, step);
  };
  function SessionRow(row: {
    id: string; title: string; description: string; station?: StationRow;
    current: boolean; sort?: string; pin: boolean; research?: boolean;
    activity?: SessionActivity; activityLabel?: string; label?: string; running?: boolean;
    time: number; status: string; showStatus?: boolean; badge?: string;
    select: () => void; move: (step: number) => void;
  }) {
    const focused = () => contextMenu()?.sessionId === row.id && contextMenu()?.station === row.station;
    const menu = (event: MouseEvent) => void openSessionMenu(event, row.id, row.title, row.station);
    return <div role="button" tabindex="0"
      title={row.description + ' · 长按拖动排序，Alt + ↑/↓ 调整位置'}
      ref={element => { if (row.station) stationSort(element, row.station.drop); }}
      data-session-id={row.id} data-sort-group={row.station?.sortGroup ?? row.sort} data-session-pinned={row.pin}
      aria-disabled={row.station && !row.station.enabled || undefined}
      aria-label={row.description} aria-current={row.current ? 'true' : undefined}
      data-research-session={row.research ? 'true' : undefined} data-context-focused={focused()}
      onClick={() => row.select()} onContextMenu={menu}
      onKeyDown={event => {
        if (event.target !== event.currentTarget) return;
        if (event.altKey && ['ArrowUp','ArrowDown'].includes(event.key)) {
          event.preventDefault();row.move(event.key === 'ArrowUp' ? -1 : 1);
        } else if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();row.select();
        }
      }}
      class={`session-row group w-full rounded-md border p-2 text-left transition-colors ${row.current ? 'border-[#38bdf8]/38 bg-[#132028]' : 'border-transparent hover:border-[#3e484f] hover:bg-[#171f24]'}`}>
      <div class="flex items-start justify-between gap-3">
        <div class="min-w-0 flex-1">
          <div class="session-row-title truncate text-xs font-semibold text-[#f5f7fa]">
            <Show when={row.pin}><span class="session-pin-mark" title="已置顶">◆</span></Show>
            <Show when={row.research}><span class="session-research-mark" title="研究会话，已关联课题">研究</span></Show>
            {row.title}
          </div>
          <div class="session-row-meta mt-1 flex items-center gap-1 text-[10px] text-[#7f8b93]"
            data-idle={!row.showStatus} data-running={row.running} title={row.activity ? undefined : row.status}>
            <Show when={row.label}><span class="session-row-workspace truncate">{row.label}</span></Show>
            <span class="session-row-time">{formatTime(row.time)}</span>
            <span class={`session-row-status truncate rounded-full border px-1 ${row.badge || ''}`}>{row.status}</span>
          </div>
        </div>
        <button class="session-row-actions" aria-label={`会话操作：${row.title}`} aria-haspopup="menu"
          aria-expanded={focused()} disabled={row.station && !row.station.enabled}
          data-hint={row.activityLabel ? `${row.activityLabel} · 会话操作` : '会话操作'} title="" onClick={menu}>
          <ActivityMenuIcon state={row.activity}/>
        </button>
      </div>
    </div>;
  }
  const stationRow = (row: StationRow) => {
    const state = () => row.attention ? 'review' : row.running ? 'running' : undefined;
    const badge = () => taskRuntimeSessionOutcomeBadge({ session_outcome_status: row.outcome });
    const status = () => row.attention ? '等待审核' : row.running ? '运行中' : badge()?.label || '空闲';
    return <SessionRow id={row.id} title={row.title} label={row.workspace} station={row} current={row.current} pin={row.pinned}
      description={[row.title, row.workspace, formatTime(normalizeTimestampMs(row.updated)), status()].filter(Boolean).join(' · ')}
      activity={state()} activityLabel={state() ? status() : ''} running={row.running}
      showStatus={!state() && !!badge() && status() !== '已完成'} badge={badge()?.class}
      time={normalizeTimestampMs(row.updated)} status={status()} select={() => row.select()} move={row.move}/>;
  };

  const renderedGroups=createMemo(()=>grouped()?workspaceGroups().map(group=>group.id):['flat']);

  return (
    <div data-embedded={props.embedded} class="relative flex h-full min-h-0 flex-col overflow-hidden border-r border-[#2a3136] bg-[#0c1115] text-[#dee3e8]" style={{ width: props.embedded ? '100%' : `${props.width}px` }}>
      <div class="session-shortcuts border-b border-[#2a3136] px-4 pb-4 pt-5">
        <div class="flex items-center justify-between gap-3">
          <div class="flex items-center gap-3">
            <div class="flex h-10 w-10 items-center justify-center rounded-xl border border-[#38bdf8]/35 bg-[#38bdf8]/12 text-[#8ed5ff] shadow-[0_0_18px_rgba(56,189,248,0.18)]">
              <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor" class="h-5 w-5">
                <path d="M12 3 1 9l11 6 9-4.91V17h2V9L12 3Zm0 9.74L5.04 9 12 5.26 18.96 9 12 12.74ZM5 12.91v4.85L12 21l7-3.24v-4.85l-7 3.82-7-3.82Z" />
              </svg>
            </div>
            <div>
              <div class="text-lg font-bold tracking-tight text-[#f7fafc]">BenchThread 助手</div>
              <div class="text-[10px] uppercase tracking-[0.28em] text-[#7f8b93]">编排指挥中心</div>
            </div>
          </div>
          <Show when={!props.embedded}><button
            onClick={() => props.onHide?.()}
            class="inline-flex h-8 w-8 items-center justify-center rounded border border-[#303539] bg-[#171c20] text-[#8b949e] transition-colors hover:border-[#7bd0ff]/35 hover:text-[#8ed5ff]"
            title="隐藏侧栏"
          >
            <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor" class="h-4 w-4">
              <path d="M15.41 7.41 14 6l-6 6 6 6 1.41-1.41L10.83 12z" />
            </svg>
          </button></Show>
        </div>

        <Show when={!props.embedded}><button
          onClick={handleNewSession}
          class="task-create-primary mt-5 flex w-full items-center justify-center gap-2 px-4 text-sm font-semibold"
        >
          <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor" class="h-4 w-4">
            <path d="M19 13h-6v6h-2v-6H5v-2h6V5h2v6h6v2Z" />
          </svg>
          新建任务
        </button></Show>

        <div class="session-shortcuts-secondary mt-5 space-y-1 text-xs">
          <button
            type="button"
            aria-label="返回当前聊天" data-hint=""
            class="flex w-full items-center gap-3 rounded-lg border border-[#38bdf8]/25 bg-[#38bdf8]/10 px-3 py-2 text-[#8ed5ff] transition-colors hover:bg-[#38bdf8]/16"
            onClick={() => { if (sources && !localActive()) sources.homeAction(); else props.onOpenHome?.(); }}
          >
            <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor" class="h-4 w-4">
              <path d="M3 13h8V3H3v10Zm0 8h8v-6H3v6Zm10 0h8V11h-8v10Zm0-18v6h8V3h-8Z" />
            </svg>
            <span>主页</span>
          </button>
          <button
            type="button"
            aria-label="历史记录" data-hint="查看历史记录"
            class="flex w-full items-center gap-3 rounded-lg px-3 py-2 text-[#7f8b93] transition-colors hover:bg-[#171c20] hover:text-[#dee3e8]"
            onClick={() => { if (sources && !localActive()) sources.historyAction(); else props.onOpenHistory?.(); }}
          >
            <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor" class="h-4 w-4">
              <path d="M13 3a9 9 0 1 0 8.95 10H20a7 7 0 1 1-2.05-4.95l-3.95 3.95H21V5l-3.64 3.64A8.96 8.96 0 0 0 13 3Z" />
            </svg>
            <span>历史记录</span>
          </button>
        </div>
      </div>

      <div class="session-list-header shrink-0 px-2 py-2">
        <div class="mb-2 flex items-center justify-between">
          <div>
            <div class="text-[11px] font-semibold uppercase tracking-[0.22em] text-[#7bd0ff]">{combined() ? '会话' : grouped() ? '工作区' : '最近任务'}</div>
          </div>
          <Show when={!combined()}><div class="rounded-full border border-[#3e484f] bg-[#171c20] px-2 py-1 text-[10px] text-[#bdc8d1]">
            {visibleSessions().length}
          </div></Show>
          <button type="button" class="session-workspace-toggle" aria-label="按工作区分组" aria-pressed={grouped()}
            data-hint={grouped() ? '切换为会话列表' : '按工作区分组'} onClick={() => {
              setContextMenu(null);
              saveWorkspaces({grouped: !grouped()});
            }}>
            <svg aria-hidden="true" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor"
              stroke-width="1.7" stroke-linejoin="round" stroke-linecap="round">
              <Show when={grouped()} fallback={<path d="M3 6h.5M8 6h13M3 12h.5M8 12h13M3 18h.5M8 18h13"/>}>
                <path d="M3 7V5h6l2 2h10v13H3zM3 11h18"/>
              </Show>
            </svg>
          </button>
        </div>
        <div class="session-list-tools session-list-tools--workspaces">
          <div class="session-search-morph" data-open={searchOpen()} onFocusOut={event => {
            if (!event.currentTarget.contains(event.relatedTarget as Node | null) && !sessionSearch()) setSearchOpen(false);
          }} onKeyDown={event => { if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); closeSessionSearch(); } }}>
            <button ref={searchButton} type="button" class="session-search-toggle" aria-label="搜索会话" data-hint="" aria-expanded={searchOpen()}
              onClick={() => { setSearchOpen(true); queueMicrotask(() => searchInput.focus()); }}>
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true"><circle cx="10.5" cy="10.5" r="6.5" /><path d="m16 16 4.5 4.5" /></svg>
              <span>搜索</span>
            </button>
            <input ref={searchInput} type="search" value={sessionSearch()} onInput={event=>setSessionSearch(event.currentTarget.value)} placeholder="任务或工作区" aria-label="搜索任务" tabIndex={searchOpen() ? 0 : -1} disabled={!searchOpen()} />
            <button type="button" class="session-search-close" aria-label="清除并收起搜索" data-hint="" tabIndex={searchOpen() ? 0 : -1} disabled={!searchOpen()} onClick={closeSessionSearch}>×</button>
          </div>
          <select value={sessionFilter()} onChange={event=>setSessionFilter(event.currentTarget.value as ReturnType<typeof sessionFilter>)} aria-label="筛选任务状态">
            <option value="all">全部状态</option><option value="active">运行中</option><option value="attention">待处理</option><option value="completed">已完成</option><option value="later">稍后查看 ({laterCount()})</option>
          </select>
        </div>
      </div>
      <div class="sr-only" role="status" aria-live="polite">{sortAnnouncement()}</div>
      <div ref={sessionScroll} class="session-list-scroll min-h-0 flex-1 overflow-y-auto px-2 py-2" data-context-open={Boolean(contextMenu())} data-multi-site={combined() || undefined}>
        {sources?.home}
        <Show when={!sources || sources.localOpen() || filtering()}>
        <Show
          when={grouped() ? workspaceGroups().length > 0 : visibleSessions().length > 0}
          fallback={
            <div class={combined() ? 'wb-no-rows' : 'rounded-2xl border border-dashed border-[#3e484f] bg-[#171c20]/80 px-4 py-6 text-center text-[#8b949e]'}>
              <span class={combined() ? 'text-xs' : 'block text-sm'} role="status">{filtering() ? '没有匹配的任务' : '还没有任务'}</span>
              <Show when={!combined() || filtering()}>
              <button
                type="button"
                onClick={() => {
                  if (!filtering()) return handleNewSession();
                  setSessionFilter('all');
                  closeSessionSearch();
                }}
                class={combined() ? 'ml-2 text-xs underline' : 'mt-3 rounded-lg border border-[#38bdf8]/35 bg-[#38bdf8]/10 px-3 py-2 text-xs font-semibold text-[#8ed5ff] transition-colors hover:bg-[#38bdf8]/18'}
              >
                {filtering() ? '清除筛选' : '创建第一个任务'}
              </button>
              </Show>
            </div>
          }
        >
          <div class="space-y-1">
            <For each={renderedGroups()}>{id=>{
              const group={id,get title(){return workspaceGroups().find(item=>item.id===id)?.title||'';},get sessions(){return grouped()?workspaceGroups().find(item=>item.id===id)?.sessions||[]:visibleSessions();}};
              const rows = createMemo(() => new Map(group.sessions.map(item => [item.session_id, item] as const)));
              const workspaceId = id.startsWith('id:') ? id.slice(3) : '';
              const collapsed = () => grouped() && workspacePreferences().collapsed.includes(id) && !sessionSearch().trim();
              const activity = () => collapsed() ? activityByWorkspace()?.get(id) : undefined;
              const activityLabel = () => {
                const state = activity();
                return state && activityLabels[state].workspace;
              };
              const archivedOnly = () => group.sessions.length ? 0 : archiveCounts().get(workspaceId) || 0;
              const countLabel = () => archivedOnly() ? `${archivedOnly()} 个已归档会话`
                : `${group.sessions.length} 个${sessionSearch().trim() ? '匹配' : ''}会话`;
              return <section classList={{'session-workspace-group':grouped()}} style={grouped()?{'--workspace-hue':String(workspaceAccentHue(group.id))}:undefined} data-current={localActive()&&grouped()&&group.sessions.some(session=>session.session_id===sessionStore.currentSessionId())?'true':undefined} data-workspace-sort-id={grouped()?group.id:undefined} data-sort-group={grouped()?String(workspacePreferences().pinned.includes(group.id)):undefined}>
              <Show when={grouped()}>
                <WorkspaceHeading title={group.title} hint={activityLabel()} expanded={!collapsed()}
                    toggle={() => toggleWorkspace('collapsed', group.id)}
                    count={archivedOnly() ? '归档 ' + archivedOnly() : group.sessions.length} countLabel={countLabel()}
                    create={combined() && workspaceId ? () => void openWorkdirModal(workspaceId) : undefined}
                    createLabel={'在本机' + group.title + '新建会话'}
                    pinned={workspacePreferences().pinned.includes(group.id)}
                    togglePin={() => toggleWorkspace('pinned', group.id)}
                    rename={name => renameWorkspace(group.id, name)}
                    editFolders={ProjectFolders && workspaceId ? () => void editProjectFolders(workspaceId) : undefined}
                    canMove={step => {
                      const peers = workspaceMoveGroup(group.id);
                      return !!peers[peers.indexOf(group.id) + step];
                    }}
                    move={step => stepWorkspace(group.id, step)}
                    disabled={!!clearingWorkspace() || workspaceMutationActive()} clearing={!!workspaceId && clearingWorkspace() === workspaceId}
                    remove={workspaceId ? () => void handleDeleteWorkdir(workspaceId, group.title) : undefined}
                    clear={workspaceId ? () => void handleClearWorkspaceSessions(workspaceId, group.title) : undefined}>
                    <ActivityMenuIcon state={activity()}/>
                </WorkspaceHeading>
              </Show>
              <div class="space-y-1" hidden={collapsed()}>
            <For each={Array.from(rows().keys())}>
              {sessionId => {
                // Background refreshes replace records, not tasks. Keep the row and keyboard focus.
                const session = createMemo<ReturnType<typeof visibleSessions>[number]>(
                  previous => rows().get(sessionId) ?? previous, rows().get(sessionId)!,
                );
                const runtime = () => rowRuntime(session());
                const rowActivity = createMemo(() => grouped() && !collapsed()
                  ? sessionActivity(session(), running(session()), pendingAction(session())) : undefined);
                const rowActivityLabel = () => {
                  const state = rowActivity();
                  return state && activityLabels[state].session;
                };
                const outcomeBadge = () => taskRuntimeSessionOutcomeBadge(session().task_runtime, session().goal_terminal_status, session().goal_status);
                const runtimeLabel = createMemo(() => {
                  const state = rowActivity();
                  if (state && state !== 'running' && state !== 'unread') return activityLabels[state].session;
                  const later = snooze.get(session().session_id);
                  if (later?.until===null) return '需要我时恢复';
                  if (later) return (later.wakeOnFinish ? '完成或 ' : '') + new Date(later.until).toLocaleString([], {month:'numeric', day:'numeric', hour:'2-digit', minute:'2-digit'}) + ' 恢复';
                  if (sessionFilter() === 'attention') return attention(session())?.label || outcomeBadge()?.label || '';
                  const runtimeStatus = String(runtime().status || '');
                  if (runtime().permissionRequest) return '等待权限';
                  if (runtime().questionRequest) return '等待回答';
                  if (session().goal_status && !runtime().isRunning) return outcomeBadge()?.label || '';
                  if (runtimeStatus.includes('待接入指导（单步）') || runtimeStatus.includes('待继续（单步）')) return '待接入';
                  if (runtimeStatus.includes('待执行追加指导（单步）')) return '待执行';
                  if (runtime().runningTool?.tool_name) {
                    return toolDisplayLabel(runtime().runningTool?.tool_name);
                  }
                  if (runtime().isRunning) return '运行中';
                  return outcomeBadge()?.label || '空闲';
                });
                const runtimeBadgeClass = () => {
                  const runtimeStatus = String(runtime().status || '');
                  if (runtime().permissionRequest) {
                    return 'border-[#f1a02b]/30 bg-[#f1a02b]/12 text-[#ffc176]';
                  }
                  if (runtime().questionRequest) {
                    return 'border-[#38bdf8]/30 bg-[#38bdf8]/12 text-[#8ed5ff]';
                  }
                  if (runtimeStatus.includes('待接入指导（单步）') || runtimeStatus.includes('待继续（单步）')) {
                    return 'border-[#4ecdc4]/30 bg-[#4ecdc4]/12 text-[#9df3ed]';
                  }
                  if (runtimeStatus.includes('待执行追加指导（单步）')) {
                    return 'border-[#f5c451]/30 bg-[#f5c451]/12 text-[#ffe49a]';
                  }
                  if (runtime().runningTool?.tool_name || runtime().isRunning) {
                    return 'border-[#38b46a]/30 bg-[#38b46a]/10 text-[#9ee6bb]';
                  }
                  return outcomeBadge()?.class || 'border-[#3e484f] bg-[#171c20] text-[#9faeb7]';
                };
                const sessionTitle = () => session().title || session().messages[0]?.content || '新会话';
                const isResearchSession = () => Boolean(researchLink(session()));
                const label = () => grouped() ? '' : workspacePreferences().names[sessionWorkspaceKey(session())] || props.workspaceLabel?.(session().workspace_id || session().workdir_name || '') || session().workdir_name;
                // Keep tool names, but don't repeat the indicator as a second badge.
                const showStatus = () => runtimeLabel() !== '空闲'
                  && runtimeLabel() !== rowActivityLabel()
                  && !(grouped() && ['运行中', '已完成'].includes(runtimeLabel()));
                const sessionDescription = () => [sessionTitle(), isResearchSession() ? '已关联课题' : '', label(),
                  formatTime(getSessionDisplayTimestamp(session())), !rowActivity() || showStatus() ? runtimeLabel() : '',
                  rowActivityLabel(),
                ].filter(Boolean).join(' · ');

                return <SessionRow id={sessionId} title={sessionTitle()} description={sessionDescription()}
                  current={localActive() && sessionStore.currentSessionId() === sessionId}
                  sort={sessionSortGroup(session())} pin={!desktop() && pinnedSessions().includes(sessionId)}
                  research={isResearchSession()} activity={rowActivity()} activityLabel={rowActivityLabel()}
                  label={label()} running={runtime().isRunning} time={getSessionDisplayTimestamp(session())}
                  status={runtimeLabel()} showStatus={showStatus()} badge={runtimeBadgeClass()}
                  select={() => openSessionRow(session())} move={step => moveSession(sessionId,step)}/>;
              }}
            </For>
              </div>
            </section>;}}</For>
          </div>
        </Show>
        <Show when={!filtering()}>
          <WorkspaceTrash items={trashItems()}
            label={item => item.list_alias || workspacePreferences().names['id:' + item.workspace_id] || item.display_name || item.workspace_id}
            original={item => item.display_name || item.workspace_id}
            disabled={workspaceMutationActive() || !!clearingWorkspace()}
            restore={item => void handleRestoreWorkdir(item.workspace_id)}
            purge={item => void handlePurgeWorkdir(item.workspace_id)}/>
        </Show>
        </Show>
        {sessionFilter() !== 'later' && sources?.stations(sessionSearch, () => sessionFilter() as import('./sessionSources').SessionFilter, stationRow, grouped)}
      </div>

      <Show when={contextMenu()} keyed>{menu =>
        <Portal><div ref={panel => {
          onCleanup(watchSessionMenu(panel, sessionScroll.closest<HTMLElement>('.studio-explorer') || sessionScroll, menu));
          queueMicrotask(() => {
            if (!panel.isConnected || contextMenu() !== menu) return;
            const buttons = panel.querySelectorAll<HTMLButtonElement>('button:enabled');
            buttons[Math.min(menuFocusIndex, buttons.length-1)]?.focus({preventScroll:true});
          });
        }} class="session-context-menu" role="menu" aria-label="会话操作" style={{left:`${menu.x}px`,top:`${menu.y}px`}}
        onFocusOut={event => {
          if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget as Node) && contextMenu() === menu) setContextMenu(null);
        }}
        onKeyDown={event => {
          if (!['ArrowDown','ArrowUp','Home','End'].includes(event.key)) return;
          event.preventDefault();
          const buttons = [...event.currentTarget.querySelectorAll<HTMLButtonElement>('button:enabled')];
          const index = buttons.indexOf(event.target as HTMLButtonElement);
          menuFocusIndex = event.key === 'Home' ? 0 : event.key === 'End' ? buttons.length-1 :
            (index + (event.key === 'ArrowDown' ? 1 : -1) + buttons.length) % buttons.length;
          buttons[menuFocusIndex]?.focus();
        }}>
          <button role="menuitem" disabled={menu.station ? !menu.station.canMove(-1) : sortGroup(menu.sessionId).indexOf(menu.sessionId)<=0}
            onClick={()=>moveFromMenu(menu,-1)}>上移</button>
          <button role="menuitem" disabled={menu.station ? !menu.station.canMove(1) : sortGroup(menu.sessionId).indexOf(menu.sessionId)>=sortGroup(menu.sessionId).length-1}
            onClick={()=>moveFromMenu(menu,1)}>下移</button>
          <Show when={menu.station || !desktop()}><button role="menuitem" onClick={event=>{
            setContextMenu(null);
            if (menu.station) menu.station.togglePin(); else togglePinnedSession(event,menu.sessionId);
          }}>{(menu.station ? menu.station.pinned : pinnedSessions().includes(menu.sessionId)) ? '取消置顶' : '置顶'}</button></Show>
          <button role="menuitem" onClick={()=>menuAction(menu,'rename')}>重命名</button>
          <Show when={!menu.station && !namedSite} fallback={
            <button role="menuitem" disabled title="本站未开放会话关联">关联到课题</button>
          }>
          <Show when={!menu.isResearch}><button role="menuitem" disabled={!menu.researchId} title={menu.researchUnavailableReason || undefined} onClick={event=>{if(!menu.researchId)return;setContextMenu(null);void handleBindSessionToResearch(event,menu);}}>{menu.researchId ? '关联到课题' : menu.researchUnavailableReason}</button></Show>
          <Show when={menu.isResearch}><button role="menuitem" onClick={event=>{setContextMenu(null);void handleUnbindSessionFromResearch(event,menu);}}>解除课题关联</button></Show>
          </Show>
          <Show when={!menu.isResearch && !menu.researchId}>
            <button role="menuitem" onClick={()=>menuAction(menu,'research')}>查看研究课题与候选</button>
          </Show>
          <Show when={!menu.station}>
            <Show when={snooze.get(menu.sessionId)} fallback={<>
              <button role="menuitem" onClick={()=>deferSession(menu.sessionId,1)}>稍后查看 · 1 小时</button>
              <button role="menuitem" onClick={()=>deferSession(menu.sessionId,'tomorrow')}>明早 9 点恢复</button>
              <button role="menuitem" onClick={()=>deferSession(menu.sessionId,24,true)}>完成时恢复 · 最长 24 小时</button>
              <button role="menuitem" onClick={()=>deferSession(menu.sessionId,'attention')}>异常或需要我时恢复</button>
            </>}>
              <button role="menuitem" onClick={()=>deferSession(menu.sessionId,0)}>恢复显示</button>
            </Show>
          </Show>
          <button role="menuitem" disabled={menu.station?.running} onClick={()=>menuAction(menu,'archive')}>归档</button>
          <button role="menuitem" class="danger" disabled={menu.station ? menu.station.running : Boolean(deletingSessionIds()[menu.sessionId])}
            onClick={()=>menuAction(menu,'delete')}>删除</button>
        </div></Portal>
      }</Show>

      <Show keyed when={editingProject()}>{id => <FeedbackDialog title="编辑工作区" eyebrow="本机项目" icon={<FolderIcon/>} onClose={() => setEditingProject('')}>
        {ProjectFolders && <ProjectFolders workspace={id} changed={refreshWorkdirs}/>}
        <footer class="feedback-dialog-actions"><button type="button" onClick={() => setEditingProject('')}>完成</button></footer>
      </FeedbackDialog>}</Show>
      <Show when={renamingSession()}>{target => <Portal>
        <FeedbackDialog title="重命名会话" onClose={()=>setRenamingSession(null)}>
          <form onSubmit={event=>{event.preventDefault();void handleRenameSession(target().sessionId,target().title);}}>
            <input
              ref={element=>queueMicrotask(()=>{element.focus();element.select();})}
              class="mt-3 h-9 w-full rounded border border-[var(--tcode-border)] bg-[var(--tcode-bg)] px-3 text-sm text-[var(--tcode-text)] outline-none focus:border-[var(--tcode-primary)]"
              value={target().title}
              aria-label="输入新的会话名称"
              onInput={event=>setRenamingSession({sessionId:target().sessionId,title:event.currentTarget.value})}
              onKeyDown={event=>{if(event.key==='Escape'){event.preventDefault();setRenamingSession(null);}}}
            />
            <div class="feedback-dialog-actions">
              <button type="button" class="btn btn-sm" onClick={()=>setRenamingSession(null)}>取消</button>
              <button type="submit" class="feedback-primary" disabled={!target().title.trim()}>保存名称</button>
            </div>
          </form>
        </FeedbackDialog></Portal>
      }</Show>

      <Show when={deleteConfirmation()} keyed>{target => <Portal>
        <FeedbackDialog title="确认删除会话？" tone="danger" onClose={()=>setDeleteConfirmation(null)}>
            <p>{namedSite ? (siteName() + ' · ') : ''}“{target.title || '未命名会话'}”将被永久删除，此操作无法撤销。</p>
            <div class="feedback-dialog-actions">
              <button autofocus onClick={()=>setDeleteConfirmation(null)}>取消</button>
              <button class="feedback-primary" disabled={Boolean(deletingSessionIds()[target.sessionId])} onClick={()=>{setDeleteConfirmation(null);void handleDeleteSession(target.sessionId);}}>确认删除</button>
            </div>
        </FeedbackDialog></Portal>
      }</Show>

      <details class="studio-session-status border-t border-[#2a3136] px-4 py-4">
        <summary>系统状态与用量</summary>
        <div class="rounded-2xl border border-[#2a3136] bg-[#13191d] p-4">
          <div class="mt-3 space-y-2 text-xs text-[#bdc8d1]">
            <div class="flex items-center justify-between">
              <span class="text-[#7f8b93]">直连 MCP</span>
              <span>{directConnectedCount()}/{directServerCount()}</span>
            </div>
            <div class="flex items-center justify-between">
              <span class="text-[#7f8b93]">队列 MCP</span>
              <span>{routedServerCount()}</span>
            </div>
            <button
              type="button"
              class="flex w-full items-center justify-between rounded-lg border border-transparent px-1.5 py-1 text-left transition-colors hover:border-[#7bd0ff]/30 hover:bg-[#12212a]"
              onClick={() => setShowUsageDetail(true)}
              title="查看每个 session 与 agent 的 token 用量"
            >
              <span class="text-[#7f8b93]">累计令牌</span>
              <span class="font-mono text-[#7ee787]" title={sessionStore.usageStats().totalTokens.toLocaleString()}>{formatUsageTokens(sessionStore.usageStats().totalTokens)}</span>
            </button>
            <button
              type="button"
              class="flex w-full items-center justify-between rounded-lg border border-transparent px-1.5 py-1 text-left transition-colors hover:border-[#7bd0ff]/30 hover:bg-[#12212a]"
              onClick={() => setShowUsageDetail(true)}
              title="查看输入/输出 token 明细"
            >
              <span class="text-[#7f8b93]">输入 / 输出</span>
              <span class="font-mono" title={`${sessionStore.usageStats().promptTokens.toLocaleString()} / ${sessionStore.usageStats().completionTokens.toLocaleString()}`}>{formatUsageTokens(sessionStore.usageStats().promptTokens)} / {formatUsageTokens(sessionStore.usageStats().completionTokens)}</span>
            </button>
          </div>
        </div>
      </details>

      <Show when={showUsageDetail()}>
        <UsageDetailModal onClose={() => setShowUsageDetail(false)} />
      </Show>

      {/* Resize handle */}
      <Show when={!props.embedded}>
      <div
        class="absolute bottom-0 right-0 top-0 z-50 w-1 cursor-col-resize transition-colors hover:bg-[#38bdf8]"
        onMouseDown={(e) => {
          e.preventDefault();
          const handleMouseMove = (moveEvent: MouseEvent) => {
            const newWidth = Math.max(200, Math.min(500, moveEvent.clientX));
            props.onWidthChange?.(newWidth);
          };
          const handleMouseUp = () => {
            document.removeEventListener('mousemove', handleMouseMove);
            document.removeEventListener('mouseup', handleMouseUp);
          };
          document.addEventListener('mousemove', handleMouseMove);
          document.addEventListener('mouseup', handleMouseUp);
        }}
      />
      </Show>

      <Show when={creatingProject() && CreateProject}>
        {CreateProject && <CreateProject onClose={() => setCreatingProject(false)} onCreated={async project => {
          setCreatingProject(false);
          setWorkdirError(project.warning || '');
          try {
            await refreshWorkdirs();
            if (!disposed) { setNewWorkdirName(''); setSelectedWorkdirName(project.name); }
          } catch {
            if (!disposed) setWorkdirError('工作区已创建，暂时无法刷新列表。重新打开「新建任务」即可选择。');
          }
        }}/>}
      </Show>
      <Show when={showWorkdirModal()}><Portal>
        <div class="task-create-overlay fixed inset-0 z-[100] flex items-center justify-center bg-black/60 p-4 backdrop-blur-sm">
          <div role="dialog" aria-labelledby="new-task-heading" class="task-create-panel flex max-h-[90dvh] w-full max-w-xl flex-col overflow-hidden rounded-2xl border shadow-2xl">
            <div class="flex items-center justify-between border-b border-[#2a3136] px-5 py-4">
              <div>
                <h2 id="new-task-heading" class="text-xl font-semibold">新建任务</h2>
                <p class="mt-1 text-sm text-[var(--tcode-text-muted)]">选择保存这次对话和产物的工作区。创建后不能更换。</p>
              </div>
              <button
                class="inline-flex h-8 items-center justify-center rounded border border-[#303539] bg-[#171c20] px-3 text-xs text-[#8b949e] transition-colors hover:border-[#7bd0ff]/35 hover:text-[#8ed5ff]"
                onClick={() => setShowWorkdirModal(false)}
                disabled={workspaceMutationActive()}
              >
                关闭
              </button>
            </div>
            <div class="min-h-0 space-y-4 overflow-y-auto px-5 py-5">
              <div class="flex flex-wrap items-center gap-3 text-sm">
                <strong class="mr-auto">工作区 <span class="ml-1 text-xs font-normal">{workdirs().length}</span></strong>
                <button class="btn btn-sm" type="button" disabled={workspaceMutationActive()}
                  onClick={() => { setWorkdirError(''); setBatchOpen(true); }}>批量管理</button>
                <button class="btn btn-sm" type="button" disabled={workspaceMutationActive()} aria-pressed={manageWorkdirs()} onClick={() => setManageWorkdirs(!manageWorkdirs())}>{manageWorkdirs() ? '完成管理' : '管理'}</button>
              </div>
              <Show when={CreateProject}>
                <button class="task-create-local-workspace" type="button" disabled={workspaceMutationActive()}
                  onClick={() => setCreatingProject(true)}>
                  <FolderIcon/>
                  <span><strong>从本地文件夹创建工作区</strong><small>可关联多个本机文件夹</small></span>
                </button>
              </Show>
              <Show keyed when={manageWorkdirs() && ProjectFolders && workdirs().find(d => d.name === selectedWorkdirName())?.project_name && selectedWorkdirName()}>
                {id => ProjectFolders && <ProjectFolders workspace={id} changed={refreshWorkdirs}/>}
              </Show>
              <div class="max-h-56 overflow-y-auto rounded-2xl border border-[#2a3136] bg-[#0f1418]">
                <For each={workdirs()}>
                  {(dir) => (
                    <div class="task-workdir-row flex min-h-12 items-center border-b border-[#2a3136] last:border-b-0" data-selected={selectedRow() === dir.name}>
                      <label class="flex min-w-0 flex-1 cursor-pointer items-center gap-3 px-4 py-3">
                        <input
                          type="radio"
                          name="workdir"
                          class="h-4 w-4 shrink-0 accent-[#38bdf8]"
                          checked={selectedRow() === dir.name}
                          onChange={() => chooseWorkdir(dir.name)}
                          disabled={workspaceMutationActive()}
                        />
                        <span class="truncate text-sm text-[#e6edf3]" title={dir.project_name || dir.display_name || dir.name}>{dir.project_name || dir.display_name || dir.name}</span>
                      </label>
                      <Show when={manageWorkdirs()}>
                      <button
                        type="button"
                        class="mr-3 inline-flex h-8 shrink-0 items-center justify-center rounded border border-[#6b2d2d] px-2.5 text-xs text-[#ff9c96] transition-colors hover:bg-[#3a1d1d] disabled:cursor-not-allowed disabled:opacity-50"
                        title={`删除工作目录 ${dir.display_name || dir.name}`}
                        aria-label={`删除工作目录 ${dir.display_name || dir.name}`}
                        onClick={() => void handleDeleteWorkdir(dir.name)}
                        disabled={workspaceMutationActive() || creatingSession()}
                      >
                        {deletingWorkdirName() === dir.name ? '移入中...' : '移入回收站'}
                      </button>
                      </Show>
                    </div>
                  )}
                </For>
              </div>
              <Show when={manageWorkdirs() && workdirs().some(dir => dir.project_name)}>
                <p class="text-xs text-[var(--tcode-text-muted)]">解除关联后，该工作区的所有任务将无法读取原文件夹；文件和聊天记录不会删除。</p>
              </Show>
              <Show when={manageWorkdirs() && deletedWorkdirs().length > 0}>
                <div class="space-y-2">
                  <div class="flex items-center justify-between text-xs text-[#9faeb7]">
                    <span>{namedSite ? '已删除工作区' : '已删除工作区与残留'}</span>
                    <span>{deletedWorkdirs().length} 个工作区</span>
                  </div>
                  <div class="max-h-40 overflow-y-auto rounded-lg border border-[#3a3030] bg-[#120f10]">
                    <For each={deletedWorkdirs()}>
                      {(dir) => (
                        <div class="flex min-h-12 items-center gap-2 border-b border-[#30282a] px-3 py-2 last:border-b-0">
                          <div class="min-w-0 flex-1">
                            <div class="truncate text-sm text-[#e6edf3]" title={dir.display_name || dir.workspace_id}>
                              {dir.display_name || dir.workspace_id}
                            </div>
                            <div class="truncate text-[11px] text-[#9a8588]">
                              {dir.status === 'deleting'
                                ? `上次删除未完成：${dir.last_error || '可恢复 Workspace 或重试删除'}`
                                : dir.status === 'purging'
                                ? dir.purge_running
                                  ? '正在永久删除'
                                  : '清理已中断，可以继续清理'
                                : dir.status === 'purge_failed'
                                  ? `删除失败：${dir.last_error || '未知错误'}`
                                  : dir.status === 'purged'
                                    ? '已永久删除，但检测到残留文件；不能恢复'
                                    : '文件和历史仍保留'}
                            </div>
                          </div>
                          <Show when={dir.status === 'deleted' || (!namedSite && dir.status === 'deleting')}>
                            <button
                              type="button"
                              class="inline-flex h-8 shrink-0 items-center justify-center rounded border border-[#303539] px-2.5 text-xs text-[#9faeb7] transition-colors hover:border-[#7bd0ff]/35 hover:text-[#8ed5ff] disabled:opacity-50"
                              title={`恢复 Workspace ${dir.display_name || dir.workspace_id}`}
                              onClick={() => void handleRestoreWorkdir(dir.workspace_id)}
                              disabled={workspaceMutationActive() || !dir.files_present}
                            >
                              {restoringWorkdirName() === dir.workspace_id ? '恢复中...' : '恢复'}
                            </button>
                          </Show>
                          <Show when={!namedSite || ['deleted', 'purging', 'purge_failed'].includes(dir.status)}>
                          <Show
                            when={dir.status === 'deleting'}
                            fallback={(
                              <button
                                type="button"
                                class="inline-flex h-8 shrink-0 items-center justify-center rounded border border-[#7c3030] px-2.5 text-xs text-[#ff9c96] transition-colors hover:bg-[#3a1d1d] disabled:opacity-50"
                                title={dir.status === 'purged'
                                  ? `清理 Workspace ${dir.display_name || dir.workspace_id} 的残留文件`
                                  : `永久删除 Workspace ${dir.display_name || dir.workspace_id}`}
                                onClick={() => void handlePurgeWorkdir(dir.workspace_id)}
                                disabled={workspaceMutationActive() || (dir.status === 'purging' && dir.purge_running)}
                              >
                                {purgingWorkdirName() === dir.workspace_id || (dir.status === 'purging' && dir.purge_running)
                                  ? '清理中...'
                                  : dir.status === 'purged'
                                    ? '清理残留'
                                    : dir.status === 'purge_failed' || dir.status === 'purging'
                                      ? '重试清理'
                                      : '永久删除'}
                              </button>
                            )}
                          >
                            <button
                              type="button"
                              class="inline-flex h-8 shrink-0 items-center justify-center rounded border border-[#7c3030] px-2.5 text-xs text-[#ff9c96] transition-colors hover:bg-[#3a1d1d] disabled:opacity-50"
                              title={`重试删除 Workspace ${dir.display_name || dir.workspace_id}`}
                              onClick={() => void handleDeleteWorkdir(dir.workspace_id)}
                              disabled={workspaceMutationActive()}
                            >
                              {deletingWorkdirName() === dir.workspace_id ? '删除中...' : '重试删除'}
                            </button>
                          </Show>
                          </Show>
                        </div>
                      )}
                    </For>
                  </div>
                </div>
              </Show>
              <label class="block text-sm font-semibold" for="new-task-workdir">新建工作区</label>
              <div class="flex gap-2">
                <input
                  class="flex-1 rounded-xl border border-[#2a3136] bg-[#0f1418] px-3 py-2 text-sm text-[#e6edf3] outline-none transition-colors placeholder:text-[#6f7d87] focus:border-[#7bd0ff]/45"
                  id="new-task-workdir" style="min-width:0" placeholder="输入工作区名称"
                  value={newWorkdirName()}
                  onInput={(e) => { setNewWorkdirName(e.currentTarget.value); setWorkdirError(''); }}
                  disabled={workspaceMutationActive()}
                />
                <button
                  class="inline-flex items-center justify-center rounded-xl border border-[#38bdf8]/35 bg-[#38bdf8]/12 px-4 text-sm font-semibold text-[#8ed5ff] transition-colors hover:bg-[#38bdf8]/18 disabled:opacity-50"
                  onClick={() => void handleConfirmCreateSession(false)}
                  disabled={!pendingWorkdir() || workspaceMutationActive()}
                >
                  仅添加
                </button>
              </div>
              <Show when={workdirError()}>
                <div class="text-xs text-[#ff9c96]" role="alert">{workdirError()}</div>
              </Show>
            </div>
            <div class="flex justify-end gap-2 border-t border-[#2a3136] px-5 py-4">
              <button
                class="inline-flex items-center justify-center rounded-xl border border-[#303539] bg-[#171c20] px-4 py-2 text-sm text-[#8b949e] transition-colors hover:border-[#7bd0ff]/35 hover:text-[#8ed5ff]"
                onClick={() => setShowWorkdirModal(false)}
                disabled={workspaceMutationActive()}
              >
                取消
              </button>
              <button
                class="task-create-primary inline-flex items-center justify-center px-5 text-sm font-semibold disabled:cursor-not-allowed disabled:opacity-50"
                onClick={() => void handleConfirmCreateSession(true)}
                disabled={workspaceMutationActive() || !(pendingWorkdir() || selectedRow())}
              >
                {creatingSession() ? '创建中…' : pendingWorkdir() ? '添加并创建任务' : '创建任务'}
              </button>
            </div>
          </div>
        </div>
      </Portal></Show>

      <Show when={batchOpen()}>
        <WorkspaceBatchDialog active={workdirs()} deleted={deletedWorkdirs()} onClose={() => setBatchOpen(false)}
          onRefresh={async () => {
            const remaining = await refreshWorkdirs();
            if (!remaining.some(item => item.name === selectedWorkdirName())) {
              setSelectedWorkdirName(remaining[0]?.name || '');
            }
            await loadSessions();
          }}/>
      </Show>
    </div>
  );
}
