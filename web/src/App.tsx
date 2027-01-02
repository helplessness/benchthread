import { bindWorkspace } from './web/installedWorkspace';
import type { JobRead } from './api/symphony';
import { openResultSession } from './components/ResultConversation';
import { workspaceStorage, namedSite, installedOwner, tellShell, pageAvailable, siteScope } from './siteSession';
import { useClientPlatform } from './clientPlatform';
import { getWorkdirs, type WorkdirItem } from './api/workdirs';
import {hypothesisMapLink,type HypothesisFocus} from './api/hypothesisMap';
import { AppLoading, LazyPanelFallback, PanelBoundary, WorkspaceInitError } from './components/WorkspaceLoading';
import { displayWorkspacePath } from './utils/filePreview';
import { normalizeInlineFilePath } from './utils/inlineFiles';
import { generateId } from './utils/id';
import { confirmAction, showFeedback } from './components/FeedbackDialog';
import { researchChangesLink, type ResearchChangeFocus } from './api/researchChanges';
import { listResearchProjects } from './api/research';
import {
  createSignal,
  onMount,
  Show,
  For,
  Suspense,
  createEffect,
  on,
  onCleanup,
  createMemo,
  createResource,
  lazy,
  untrack,
  type Component,
  type JSX,
} from 'solid-js';
import type { StudioShellProps } from './components/studioControls';
import PluginWorkspacePanel, {type PanelDescriptor} from './components/PluginWorkspacePanel';
import { StudioGlyph } from './components/StudioGlyph';
import RunDirectory from './components/RunDirectory';
import { presentChatTurns } from './utils/chatPresentation';
import { isCollaborationPage, studioPageFromHash, studioPages, type StudioPage } from './utils/studioLayout';
import type { ResearchFocus } from './utils/wikiNavigation';
import { companionKey, includeCompanion, isMessagePreview, isSideChatView, parseCompanionState, restoreSideChatTabs, workspaceCompanions, type CompanionView } from './utils/companionState';
import type { CollaborationTab } from './components/CollaborationPanel';
import { addSmartReference, composerDrafts, composerKey } from './stores/composer';
import { readSideChatSelection, saveSideChatSelection, sideChatDraftKey } from './utils/sideChat';
import { activeRuntimeNotices, sessionWorkspaceId, taskRuntimeSessionOutcomeBadge, type RuntimeNotice } from './utils/sessionRuntimeNotices';
import { workspaceDisplayLabel } from './utils/sessionWorkspaces';
import { reviewDecisions } from './api/humanReview';
import { getChatRuntimeStatus, hasActiveChatSocket } from './api/chat';
import { actionNotices } from './utils/actionNotices';
import type { FindingSummary } from './api/sessions';
import type { StructureRequest } from './components/StructureWorkspace';
import { sessionStore, toVisibleAgentName } from './stores/session';
import type { SearchHit } from './api/globalSearch';
import { getPendingReviewNotices, getSession, getSessions, getSymphonyLocalIssues, getTeamCatalog, listScheduledNotifications, listWorkflowRuns, type AuthUser, type ReviewNoticeItem, type KanbanCard, type MCPServerStatus, type SymphonyLocalIssue, type WorkflowRun } from './api/client';
import { agentDisplayLabel } from './components/composer/executionLabels';
import { hydrateTeamCatalog, usesFixedScheduler } from './utils/teamRegistry';
import { dismissDetailsOnOutsideClick } from './utils/dismissDetails';
import { installButtonFeedback } from './utils/buttonFeedback';
import TaskLifecycleStrip from './components/TaskLifecycleStrip';
import { loadResearchNavigation, researchModuleVisible } from './utils/researchNavigation';
import { createSessionNavigator, sessionFromDetail, sessionFromSummary } from './stores/sessionNavigation';
import { createSessionPlaces } from './stores/sessionPlaces';
import { inProject, researchLink, SessionPlaces, sessionTitle, type Continuation, type SessionTab } from './utils/sessionPlaces';
import { excerptEvent, type ExcerptPreview } from './api/sessionExcerpt';
import type { SwitchRequest } from './components/SessionSwitcher';
import './components/SessionNavigation.css';
import { availableSettingsSections, type SettingsSection } from './utils/settingsSections';
import { CITATION_OPEN_EVENT, type CitationOpenDetail, type CitationRef } from './utils/citations';
import { askSideQuestion, deleteSession, getSideChats, pluginPanelQuery, type SubagentItem } from './api/client';

// 应用入口只保留鉴权与页面骨架；会话、聊天在登录确认后加载，其他工作区
// 在用户打开时加载，避免 Wiki、研究、CodeMirror 等功能进入初始入口。
const ChatView = lazy(() => import('./components/ChatView'));
const MessageInput = lazy(() => import('./components/MessageInput'));
const SessionExcerptDialog = lazy(() => import('./components/SessionExcerptDialog'));
const SessionSwitcher = lazy(() => import('./components/SessionSwitcher'));
const SessionList = lazy(() => import('./components/SessionList'));
const AsyncCompletionNotifications = lazy(() => import('./components/AsyncCompletionNotifications'));
const CommandPalette = lazy(() => import('./components/CommandPalette'));
const FileBrowser = lazy(() => import('./components/FileBrowser'));
const ChangesWorkspace = lazy(() => import('./components/changes/ChangesWorkspace'));
const CollaborationPanel = lazy(() => import('./components/CollaborationPanel'));
const SideChatWorkspace = lazy(() => import('./components/SideChatWorkspace'));
const SymphonyWorkspace = lazy(() => import('./components/SymphonyWorkspace'));
const PluginPanel = lazy(() => import('./components/PluginPanel'));
const ArchivedSessionsModal = lazy(() => import('./components/ArchivedSessionsModal'));
const KanbanWorkspace = lazy(() => import('./components/KanbanWorkspace'));
const SkillLibrary = lazy(() => import('./components/SkillLibrary'));
const ScheduledTasksWorkspace = lazy(() => import('./components/ScheduledTasksWorkspace'));
const PaperWikiWorkspace = lazy(() => import('./components/PaperWikiWorkspace'));
const ResearchWorkspace = lazy(() => import('./components/ResearchWorkspace'));
const ResourceLibraryWorkspace = lazy(() => import('./components/ResourceLibraryWorkspace'));
const PaperLibraryPreviewPanel = lazy(() => import('./components/PaperLibraryPreviewPanel'));
const ProteinRunsWorkspace = lazy(() => import('./components/ProteinRunsWorkspace'));
const HumanReviewPanel = lazy(() => import('./components/HumanReviewPanel'));
const WorkflowWorkspacePanel = lazy(() => import('./components/WorkflowWorkspacePanel'));
const StructureWorkspace = lazy(() => import('./components/StructureWorkspace'));
const FilePreviewPanel = lazy(() => import('./components/FilePreviewPanel'));
const OntologyWorkspace = lazy(() => import('./components/OntologyWorkspace'));
const EvidencePanel = lazy(() => import('./components/EvidencePanel'));
const WikiSaveAnswerDialog = lazy(() => import('./components/WikiSaveAnswerDialog'));

function WorkspaceSlot(props: { active: boolean; children: JSX.Element; scroll?: boolean }) {
  const [visited, setVisited] = createSignal(false);
  createEffect(() => { if (props.active) setVisited(true); });
  return <Show when={visited()}><div class={props.scroll ? 'studio-page studio-page-scroll' : 'studio-page'} hidden={!props.active}><PanelBoundary>{props.children}</PanelBoundary></div></Show>;
}

type SchedulerMode = 'supervisor' | 'chain' | 'swarm' | 'auto_swarm_builder';

type AppProps = {
  Shell: Component<StudioShellProps>;
  user: AuthUser;
  accountMenu: JSX.Element;
  openSettings?: (section?: SettingsSection) => void;
  SettingsWindow?: Component<{workspaceId?: string; onOpenTasks?:()=>void}>;
};

export default function App(props: AppProps) {
  const { surface, connectBrowserTabs, MobileSettings } = useClientPlatform();
  const isDesktop = surface === 'desktop';
  onMount(() => onCleanup(installButtonFeedback()));
  const StudioShell = props.Shell;
  const { SettingsWindow } = props;
  let sessionInfoDetails!: HTMLDetailsElement;
  onMount(() => onCleanup(dismissDetailsOnOutsideClick(() => sessionInfoDetails)));
  const requestedPage = studioPageFromHash(window.location.hash);
  const initialPage = pageAvailable(requestedPage) ? requestedPage : "console";
  let startupSettingsPage = (initialPage === 'mcp' || initialPage === 'settings') ? initialPage : undefined;
  const [mainSection, setMainSection] = createSignal<StudioPage>(startupSettingsPage ? 'console' : initialPage);
  const [excerpt, setExcerpt] = createSignal<ExcerptPreview>();
  const [sidebarCloseRequest, setSidebarCloseRequest] = createSignal(0);
  const [switchRequest, setSwitchRequest] = createSignal<SwitchRequest>();
  const [showHistoryModal, setShowHistoryModal] = createSignal(false);
  const [showCommandPalette, setShowCommandPalette] = createSignal(false);
  const [showSkillLibrary, setShowSkillLibrary] = createSignal(false);
  const [sideChats, setSideChats] = createSignal<SubagentItem[]>([]);
  const [creatingSideChat, setCreatingSideChat] = createSignal(false);
  const [closingSideChats, setClosingSideChats] = createSignal<string[]>([]);
  const [sideChatError, setSideChatError] = createSignal('');
  let sideChatSyncGeneration = 0;
  let sideChatRead: AbortController | undefined;
  const retireSideChatList = () => {
    sideChatRead?.abort();
    sideChatRead = undefined;
    return ++sideChatSyncGeneration;
  };
  onCleanup(retireSideChatList);
  const [activeDiscussionSessionId, setActiveDiscussionSessionId] = createSignal('');
  const [collaborationTab, setCollaborationTab] = createSignal<CollaborationTab>('tasks');
  const [discussionOpen, setDiscussionOpen] = createSignal(false);
  const [inspectorRequest, setInspectorRequest] = createSignal(0);
  const [inspectorCloseRequest, setInspectorCloseRequest] = createSignal(0);
  const [inspectorVisible, setInspectorVisible] = createSignal(true);
  const [citationRequest, setCitationRequest] = createSignal<{ ref: CitationRef; key: number; scope: string }>();
  const [answerToSave, setAnswerToSave] = createSignal<{text:string; ids:string[]; workspace:string; sideSessionId?:string}>();
  let citationTrigger: HTMLElement | null = null;
  const previewView = (path: string, source?: import('./api/sitePreview').SiteFileSource | {sideSessionId: string}): CompanionView =>
    `preview:${encodeURIComponent(path)}${source ? '#' + encodeURIComponent(JSON.stringify(source)) : ''}`;
  const paperPreviewView = (id: string, title: string): CompanionView => `paper:${encodeURIComponent(JSON.stringify({id,title}))}`;
  const isPreviewView = (view: CompanionView) => view.startsWith('preview:');
  const isPaperPreviewView = (view: CompanionView) => view.startsWith('paper:');
  const isPageView = (view: CompanionView) => view.startsWith('page:');
  const companionPage = (view: CompanionView) => view.slice('page:'.length) as StudioPage;
  const previewPath = (view: CompanionView) => isPreviewView(view) ? decodeURIComponent(view.slice('preview:'.length).split('#')[0]) : '';
  const previewSource = (view: CompanionView) => {
    if (!view.includes('#')) return;
    try { return JSON.parse(decodeURIComponent(view.split('#')[1])); } catch { return; }
  };
  const previewPaper = (view: CompanionView): {id:string;title:string} => {
    if (!isPaperPreviewView(view)) return {id:'',title:''};
    try { return JSON.parse(decodeURIComponent(view.slice('paper:'.length))); } catch { return {id:'',title:'文献'}; }
  };
  const companionLabel = (view: CompanionView) => {
    if (view.startsWith('plugin:')) return pluginPanels().find(item => panelView(item) === view)?.title || '插件面板';
    if (view.startsWith('browser:')) return browserTabs?.label(view.slice(8)) || '浏览器';
    if (view === 'collaboration') return '协作';
    if (isSideChatView(view)) {
      const item = sideChats().find(item=>item.session_id===view.slice(9));
      const title = item?.title?.replace(/^侧边聊天\s*·\s*/, '') || '';
      return title && title !== '侧边聊天' ? title : `侧聊 ${Math.max(1, sideChats().findIndex(item=>item.session_id===view.slice(9)) + 1)}`;
    }
    if (view === 'assets') return '文件';
    if (view === 'changes') return '改动审阅';
    if (view === 'structure') return '三维结构';
    if (view === 'evidence') return '来源证据';
    if (isPageView(view)) return studioPages.find(item => item.id === companionPage(view))?.label || '功能';
    if (isPaperPreviewView(view)) return previewPaper(view).title || '文献';
    return previewPath(view).split('/').pop() || '文件';
  };
  const companionTitle = (view: CompanionView) => isPreviewView(view) ? displayWorkspacePath(previewPath(view), isDesktop) : companionLabel(view);
  const [companionView, setCompanionView] = createSignal<CompanionView>('collaboration');
  const [workspaceMerged,setWorkspaceMerged]=createSignal(false);
  const [mergedMainActive,setMergedMainActive]=createSignal(false);
  const [splitRequest,setSplitRequest]=createSignal(0);
  createEffect(on(()=>inspectorRequest(),()=>setMergedMainActive(false),{defer:true}));
  const [companionTabs, setCompanionTabs] = createSignal<CompanionView[]>(['collaboration']);
  const [closedCompanionTabs, setClosedCompanionTabs] = createSignal<CompanionView[]>([]);
  let restoredCompanionScope = '';
  const openCompanion = (view: CompanionView) => {
    setCompanionTabs(previous => includeCompanion(previous, view));
    setClosedCompanionTabs(previous => previous.filter(item => item !== view));
    setCompanionView(view);
    setInspectorRequest(value => value + 1);
  };
  const removeCompanion = (view: CompanionView) => {
    const index = companionTabs().indexOf(view);
    if (index < 0) return;
    if (view.startsWith('browser:')) browserTabs?.close(view.slice(8));
    const remaining = companionTabs().filter(item => item !== view);
    setCompanionTabs(remaining);
    if (!isSideChatView(view)) setClosedCompanionTabs(previous => [...previous.filter(item => item !== view), view].slice(-8));
    if (companionView() === view && remaining.length) setCompanionView(remaining[Math.min(index, remaining.length - 1)]);
    if (!remaining.length) {
      setCompanionView('collaboration');
      setInspectorCloseRequest(value => value + 1);
    }
  };
  const closeCompanion = async (view: CompanionView) => {
    if (!isSideChatView(view)) { removeCompanion(view); return; }
    const id = view.slice(9);
    const parent = sessionStore.currentSessionId() || '';
    if (closingSideChats().includes(id)) return;
    const owner = identity();
    if (!await confirmAction('这会删除这段侧聊的消息和未发送草稿。只想暂时隐藏时，请收起右侧面板。', {
      title: `删除「${companionLabel(view)}」？`, tone: 'danger', confirmLabel: '删除侧聊',
    })) return;
    if (owner !== identity() || parent !== sessionStore.currentSessionId() ||
        !companionTabs().includes(view) || closingSideChats().includes(id)) return;
    setClosingSideChats(current=>[...current,id]); setSideChatError('');
    const item = sideChats().find(item=>item.session_id===id);
    setSideChats(current=>current.filter(item=>item.session_id!==id));
    removeCompanion(view);
    try {
      // Hide immediately; keep polling durable deletion without blocking UI.
      await deleteSession(id);
      composerDrafts.update(sideChatDraftKey(parent,id), {text:''});
      if (sessionStore.currentSessionId() === parent) {
        setSideChats(current=>current.filter(item=>item.session_id!==id));
        removeCompanion(view);
      }
      if (readSideChatSelection(parent) === id) saveSideChatSelection(parent, '');
      sessionStore.refreshSubagents();
    } catch (error) {
      if (sessionStore.currentSessionId() === parent) {
        if (item) setSideChats(current=>[...current.filter(value=>value.session_id!==id),item]);
        openCompanion(view);
        setSideChatError(error instanceof Error ? error.message : '关闭侧聊失败');
      }
    } finally { setClosingSideChats(current=>current.filter(item=>item!==id)); }
  };
  const syncSideChats = async (parent: string, reveal = false) => {
    const originalView = companionView(), originalVisibility = inspectorVisible();
    const request = inspectorRequest();
    const generation = retireSideChatList();
    if (namedSite) sideChatRead = new AbortController();
    const owner = identity();
    try {
      const items = await (sideChatRead ? getSideChats(parent, sideChatRead.signal) : getSideChats(parent));
      if (generation !== sideChatSyncGeneration || parent !== sessionStore.currentSessionId() || owner !== identity()) return;
      const open = items.filter(item=>!closingSideChats().includes(item.session_id));
      setSideChats(open);
      // Remove states hydrated by an older client/backend from the main dock.
      const sideIds = new Set(items.map(item=>item.session_id));
      for (const state of sessionStore.subagentStates()) {
        if (sideIds.has(state.session_id)) sessionStore.removeSubagentSession(state.session_id);
      }
      const restored = restoreSideChatTabs({tabs:companionTabs(),active:companionView(),closed:closedCompanionTabs()}, open.map(item=>item.session_id), readSideChatSelection(parent) || '');
      setCompanionTabs(restored.tabs); setClosedCompanionTabs(restored.closed);
      if (reveal && open.length && request === inspectorRequest() && originalView === companionView()
        && inspectorVisible() === originalVisibility) openCompanion(`sidechat:${open.find(item=>item.session_id===readSideChatSelection(parent))?.session_id || open[open.length - 1].session_id}`);
      else setCompanionView(restored.active);
    } catch (error) {
      if (generation === sideChatSyncGeneration && parent === sessionStore.currentSessionId()) setSideChatError(error instanceof Error ? error.message : '加载侧聊失败');
    }
  };
  const createSideChat = async (sourceMessageId = '') => {
    const parent = sessionStore.currentSessionId() || '';
    const owner = identity();
    const agent = sessionStore.currentSession()?.agent_name || 'general';
    if (!parent || creatingSideChat()) return;
    setCreatingSideChat(true); setSideChatError('');
    try {
      const created = await askSideQuestion(parent, '', agent, {createOnly:true,sourceMessageId});
      if (!created) throw new Error('创建侧聊失败');
      if (owner !== identity()) return;
      saveSideChatSelection(parent,created.session_id);
      if (parent !== sessionStore.currentSessionId()) return;
      retireSideChatList(); // Ignore a list started before this tab was persisted.
      setSideChats(current=>[...current,{session_id:created.session_id,parent_session_id:parent,agent_name:created.agent_name,title:'侧边聊天',status:'idle',created_at:Date.now()/1000,message_count:0,last_message:'',side_question:true}]);
      openCompanion(`sidechat:${created.session_id}`);
    } catch (error) {
      if (parent === sessionStore.currentSessionId()) setSideChatError(error instanceof Error ? error.message : '创建侧聊失败');
    } finally { setCreatingSideChat(false); }
  };
  const browserTabs = connectBrowserTabs?.(
    () => companionView().startsWith('browser:') ? companionView().slice(8) : '',
    (session, open) => {
      const view: CompanionView = `browser:${session}`;
      if (open) openCompanion(view);
      else if (companionTabs().includes(view)) void closeCompanion(view);
    },
  );
  const closeCitation = () => {
    places.reading().source = undefined;
    closeCompanion('evidence');
    setCitationRequest(undefined);
    queueMicrotask(() => citationTrigger?.isConnected && citationTrigger.focus());
  };
  onMount(() => {
    document.documentElement.dataset.compact = workspaceStorage().getItem('tcode.settings.compact') === '1' ? 'true' : 'false';
    document.documentElement.dataset.reduceMotion = workspaceStorage().getItem('tcode.settings.reduceMotion') === '1' ? 'true' : 'false';
    const open = (event: Event) => {
      const detail = (event as CustomEvent<CitationOpenDetail>).detail;
      if (!detail?.ref?.id) return;
      citationTrigger = detail.trigger || document.activeElement as HTMLElement | null;
      setCitationRequest({ ref: detail.ref, key: Date.now(), scope: places.key() });
      openCompanion('evidence');
      setMainSection('console');
    };
    const key = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && inspectorVisible() && companionView() === 'evidence' && !document.querySelector('dialog[open], [role="dialog"][aria-modal="true"]')) closeCitation();
    };
    window.addEventListener(CITATION_OPEN_EVENT, open);
    window.addEventListener('keydown', key);
    onCleanup(() => { window.removeEventListener(CITATION_OPEN_EVENT, open); window.removeEventListener('keydown', key); });
  });
  const lastClosedCompanion = () => {
    const closed = closedCompanionTabs();
    return closed[closed.length - 1];
  };
  const reopenCompanion = () => {
    const view = lastClosedCompanion();
    if (view?.startsWith('browser:')) browserTabs?.reopen();
    else if (view) openCompanion(view);
  };
  const currentGeneration = () => currentSession()?.metadata?.workspace_generation
    ?? workdirs().find(row => row.name === currentWorkspaceId())?.generation;
  const companionStorageKey = () => companionKey(identity(), currentWorkspaceId(), currentGeneration());
  const forgetWorkspace = (workspace: string, generation: number) => {
    const key = companionKey(identity(), workspace, generation);
    if (!key) return;
    composerDrafts.retireWorkspace(workspace, generation);
    workspaceStorage().removeItem(key);
  };
  createEffect(() => {
    const session = currentSession();
    if (session) composerDrafts.track(session.session_id, currentWorkspaceId(), currentGeneration());
  });
  createEffect(on(companionStorageKey, key => {
    if (key === restoredCompanionScope) return;
    const saved = parseCompanionState(key ? workspaceStorage().getItem(key) : null, page => page !== 'settings');
    const unrelated = workspaceCompanions(saved);
    restoredCompanionScope = key;
    setCompanionTabs(unrelated.tabs); setCompanionView(unrelated.active); setClosedCompanionTabs(unrelated.closed);
  }));
  createEffect(() => {
    const key = companionStorageKey();
    if (!key || key !== restoredCompanionScope) return;
    // Side tabs are restored from their parent-scoped database records, never
    // from this workspace-wide preference (which would leak tabs across chats).
    const state = {
      tabs: companionTabs(), active: companionView(), closed: closedCompanionTabs(),
    };
    const stored = workspaceCompanions(state);
    workspaceStorage().setItem(key, JSON.stringify(stored));
  });
  const [workflowAlertRuns, setWorkflowAlertRuns] = createSignal<WorkflowRun[] | null>(null);
  const [reviewAlerts, setReviewAlerts] = createSignal<ReviewNoticeItem[] | null>(null);
  const [resolvedReviews, setResolvedReviews] = createSignal(new Set<string>());
  const [findingAlerts, setFindingAlerts] = createSignal<FindingSummary>();
  const [incompleteAlerts, setIncompleteAlerts] = createSignal(false);
  const [offline, setOffline] = createSignal(!navigator.onLine);
  onMount(() => {
    const update = () => setOffline(!navigator.onLine);
    window.addEventListener('offline', update);
    window.addEventListener('online', update);
    onCleanup(() => { window.removeEventListener('offline', update); window.removeEventListener('online', update); });
  });
  const reviewKey = (workdir:string | undefined, id:string) => JSON.stringify([workdir || '', id]);
  const stillPending = (notice: RuntimeNotice) => notice.page !== 'review'
    || !resolvedReviews().has(reviewKey(notice.workspaceId, notice.reviewId || notice.externalId));
  const [asyncIssueAlerts, setAsyncIssueAlerts] = createSignal<SymphonyLocalIssue[] | null>(null);
  const [alertScope, setAlertScope] = createSignal('');
  const [restoredPanelKey, setRestoredPanelKey] = createSignal('');
  const panelPlaces = new SessionPlaces<{view: CompanionView; visible: boolean; citation?: CitationRef}>();
  createEffect(() => panelPlaces.retain(places.liveKeys()));
  createEffect(on(() => JSON.stringify([identity(), currentWorkspaceId(), sessionStore.currentSessionId(), places.key()]), () => {
    const id = sessionStore.currentSessionId() || '';
    const previous = panelPlaces.get(places.key());
    const leavingPreview = isMessagePreview(companionView());
    const restored = workspaceCompanions({tabs: companionTabs(), active: companionView(), closed: closedCompanionTabs()});
    // Return to this conversation's tab without replacing other open files.
    const desired = previous?.view;
    let active = restored.active;
    if (desired && !isSideChatView(desired)) {
      if ((isPreviewView(desired) || isPaperPreviewView(desired)) && !restored.closed.includes(desired)) {
        restored.tabs = includeCompanion(restored.tabs, desired);
      }
      if (restored.tabs.includes(desired) || desired === 'evidence' && previous?.citation) active = desired;
    }
    // Citations belong to one session, even across two conversations in the
    // same project. They must never be resolved with another session's ID.
    restored.tabs = restored.tabs.filter(tab => tab !== 'evidence');
    if (previous?.citation) restored.tabs.push('evidence');
    if (!restored.tabs.length) restored.tabs.push('collaboration');
    if (!restored.tabs.includes(active)) active = restored.tabs[restored.tabs.length - 1];
    retireSideChatList();
    setSideChats([]); setSideChatError(''); setDiscussionOpen(false);
    setCompanionTabs(restored.tabs);
    setClosedCompanionTabs(restored.closed.filter(item => item !== 'evidence' && !restored.tabs.includes(item)));
    setCompanionView(active);
    setActiveDiscussionSessionId('');
    citationTrigger = null;
    setCitationRequest(previous?.citation ? {ref: previous.citation, key: Date.now(), scope: places.key()} : undefined);
    setAnswerToSave(undefined);
    if (previous && previous.visible !== inspectorVisible()) {
      if (previous.visible) setInspectorRequest(value => value + 1);
      else setInspectorCloseRequest(value => value + 1);
    } else if (!previous && (leavingPreview || isPreviewView(active) || isPaperPreviewView(active) || active === 'page:research')) {
      setInspectorCloseRequest(value => value + 1);
    }
    setRestoredPanelKey(places.key());
    if (id && identity()) void syncSideChats(id, !previous || Boolean(previous.visible && isSideChatView(previous.view)));
  }));
  createEffect(() => {
    // A session signal can notify subscribers in either order. Do not save
    // the old panel under the incoming key before restoration has run.
    if (restoredPanelKey() !== places.key()) return;
    panelPlaces.remember(restoredPanelKey(), {view: companionView(), visible: inspectorVisible(), citation: citationRequest()?.ref});
  });
  createEffect(on(() => sessionStore.subagentsVersion(), () => {
    const parent = sessionStore.currentSessionId();
    if (parent) void syncSideChats(parent);
  }, {defer:true}));
  createEffect(() => {
    const view = companionView();
    const parent = sessionStore.currentSessionId() || '';
    if (isSideChatView(view) && sideChats().some(item=>item.session_id===view.slice(9) && item.parent_session_id===parent)) saveSideChatSelection(parent,view.slice(9));
  });
  const [sessionLauncherRequest, setSessionLauncherRequest] = createSignal(0);
  const [mcpServers, setMcpServers] = createSignal<MCPServerStatus[]>([]);
  const [mcpStatusLoaded, setMcpStatusLoaded] = createSignal(false);
  const [mcpStatusError, setMcpStatusError] = createSignal('');
  const [skills, setSkills] = createSignal<{ name: string; description: string }[]>([]);
  const [workspaceInitState, setWorkspaceInitState] = createSignal<'loading' | 'failed' | 'ready'>('loading');
  const [workspaceInitStage, setWorkspaceInitStage] = createSignal('正在加载会话…');
  let workspaceInitGeneration = 0;
  let workspaceInitAbort: AbortController | null = null;
  const currentUser = () => props.user;
  const [reviewRequest,setReviewRequest] = createSignal<{pendingOnly?:boolean;reviewId?:string;reviewIdentifier?:string;sideSessionId?:string;parentId?:string}>();
  const [workflowRequest,setWorkflowRequest] = createSignal<{sessionId?:string;runId?:string;templateKey?:string;draftId?:string}>();
  const [proteinRunRequest, setProteinRunRequest] = createSignal<{runId: string; key: number}>();
  const [searchMessageFocus, setSearchMessageFocus] = createSignal<{sessionId: string; messageId?: string; key: number}>();
  const [wikiFocus, setWikiFocus] = createSignal<ResearchFocus>();
  const [evidenceFocus, setEvidenceFocus] = createSignal<ResearchFocus>();
  const chatTurns = createMemo(() => presentChatTurns(sessionStore.messages(), sessionStore.isRunning()));
  const [searchSkill, setSearchSkill] = createSignal('');
  const [searchRecordFocus, setSearchRecordFocus] = createSignal<{kind: string; id: string; key: number; account?: boolean; pending?: JobRead; project?: SearchHit['project']; comparison?:ResearchChangeFocus;hypothesis?:HypothesisFocus}>();
  const [webTaskBoard, setWebTaskBoard] = createSignal(false);
  const clearJobFocus = (key?: number) => setSearchRecordFocus(current =>
    current?.kind === 'job' && (key === undefined || current.key === key) ? undefined : current);
  createEffect(on(sessionStore.currentSessionId, () => clearJobFocus(), {defer: true}));
  const [structureRequest,setStructureRequest] = createSignal<StructureRequest>();
  const identity = () => props.user ? `${props.user.user_id}:${props.user.tenant_id}` : '';
  const [directory, setDirectory] = createSignal<{owner: string; rows: WorkdirItem[]}>();
  let directoryRevision = 0;
  const refreshDirectory = async () => {
    const owner = identity(), revision = ++directoryRevision;
    const {workdirs} = await getWorkdirs();
    if (identity() !== owner) return [];
    if (revision === directoryRevision) {
      setDirectory(prior => prior?.owner === owner && JSON.stringify(prior.rows) === JSON.stringify(workdirs)
        ? prior : { owner, rows: workdirs });
    }
    return workdirs;
  };
  createEffect(on(identity, () => { void refreshDirectory().catch(() => undefined); }));
  const workdirs = () => directory()?.owner === identity() ? directory()!.rows : [];
  const workspaceLabels = createMemo(() => new Map(workdirs().map(row => [
    row.name, (namedSite && row.folder?.alias) || row.project_name || row.display_name || row.name,
  ])));
  const workspaceLabel = (id: string) => workspaceDisplayLabel(id, workspaceLabels().get(id));
  const seenScheduledNotificationIds = new Set<string>();

  const getEffectiveSchedulerMode = (
    agentName?: string | null,
    schedulerMode?: SchedulerMode | null,
  ): SchedulerMode => (
    usesFixedScheduler(agentName || '')
      ? 'supervisor'
      : (schedulerMode || 'supervisor')
  );

  const mcpConnectedCount = () => mcpServers().filter((server) => server.connected).length;
  const asyncMCPServers = () => mcpServers().filter((server) => server.route_mode === 'job_protocol');
  const asyncMCPConnectedCount = () => asyncMCPServers().filter((server) => server.connected).length;
  const mcpTooltip = () => {
    if (namedSite) return pageAvailable('mcp') ? '查看本站可用的工具' : '本站未开放计算工具';
    if (mcpStatusError()) return mcpStatusError();
    if (!mcpStatusLoaded()) return '正在读取 MCP 状态';
    if (mcpServers().length === 0) return '尚未配置 MCP 服务，点击打开配置';
    return mcpServers()
      .map((server) => `${server.name}: ${server.connected ? 'MCP 已连接' : '未连接'} · ${server.route_label || (server.user_callable ? '直接调用' : '异步路由')}${server.error ? ` · ${server.error}` : ''}`)
      .join('\n');
  };
  let mcpStatusInFlight: Promise<void> | null = null;

  const refreshMcpStatus = () => {
    if (mcpStatusInFlight) return mcpStatusInFlight;
    mcpStatusInFlight = fetch('/api/mcp/status?refresh_failed=true')
      .then(async (response) => {
        if (!response.ok) throw new Error(`MCP status failed: ${response.status}`);
        const data = await response.json();
        setMcpServers(data.servers || []);
        setMcpStatusError('');
      })
      .catch((e) => {
        console.error('Failed to load MCP status:', e);
        setMcpStatusError('MCP 状态加载失败，点击打开详情后可重试');
      })
      .finally(() => {
        setMcpStatusLoaded(true);
        mcpStatusInFlight = null;
      });
    return mcpStatusInFlight;
  };

  const loadStatus = async (signal?: AbortSignal) => {
    if (!namedSite) void refreshMcpStatus();
    const activeSession = sessionStore.currentSession();

    const [skillsResult, teamsResult] = await Promise.allSettled([
      // The desktop owns the navigation tree. Its installed page needs
      // the composer's catalogue, not a second request for a hidden count.
      installedOwner || (namedSite && !activeSession?.workdir_name) ? Promise.resolve({ skills: [] }) :
      fetch(namedSite ? '/api/skills?workspace_id=' + encodeURIComponent(activeSession!.workdir_name!) : '/api/skills', { signal }).then((response) => {
        if (!response.ok) throw new Error(`Skills status failed: ${response.status}`);
        return response.json();
      }),
      getTeamCatalog(activeSession?.session_id, activeSession?.workdir_name),
    ]);
    if (signal?.aborted || disposed) return;
    if (skillsResult.status === 'fulfilled') {
      setSkills(skillsResult.value.skills || []);
    } else {
      console.error('Failed to load skills:', skillsResult.reason);
    }
    if (teamsResult.status === 'fulfilled') {
      hydrateTeamCatalog(teamsResult.value);
    } else {
      hydrateTeamCatalog([]);
      console.error('Failed to load team catalog:', teamsResult.reason);
    }
  };

  let disposed = false;
  const places = createSessionPlaces(identity);
  const researchSessionTab = places.tab;
  const setResearchSessionTab = places.select;
  const navigation = createSessionNavigator(identity, () => disposed, () => {
    navigate('console');
    setMergedMainActive(true);
  }, message => { void showFeedback(message); });
  const switchSessions = () => setSwitchRequest({});
  const switchRelated = () => setSwitchRequest({project: places.project()});
  const goPrevious = () => {
    const last = places.previous();
    if (last) void navigation.open(last.session_id);
  };
  const showConversation = () => {
    const id = sessionStore.currentSessionId();
    setResearchSessionTab('task');
    setMergedMainActive(true);
    requestAnimationFrame(() => {
      if (id === sessionStore.currentSessionId()) window.dispatchEvent(new CustomEvent('tcode-focus-composer'));
    });
  };
  const openResearchSession = (event: Event) => {
    const detail = (event as CustomEvent<Continuation>).detail;
    if (!detail?.researchId || !detail.workspaceId || detail.workspaceId !== currentWorkspaceId()) return;
    const related = sessionStore.sessions().filter(item => inProject(item, detail));
    const target = related.find(item => item.session_id === detail.sessionId);
    if (detail.sessionId && !target) {
      void showFeedback('该会话已不在当前课题的可用列表中，请查看会话历史。');
      return;
    }
    if (event.type === 'tcode-open-research-session') {
      if (target) void navigation.open(target.session_id, {expected: target})
        .catch(error => showFeedback(error instanceof Error ? error.message : '会话读取失败'));
      return;
    }
    const current = detail.prompt && related.find(item => item.session_id === sessionStore.currentSessionId());
    const choice = target || current || (related.length === 1 ? related[0] : undefined);
    setSwitchRequest({project: detail, continuation: detail, target: choice?.session_id});
  };
  const initializeWorkspace = async () => {
    const generation = ++workspaceInitGeneration;
    workspaceInitAbort?.abort();
    const controller = new AbortController(); workspaceInitAbort = controller;
    const runStage = async <T,>(stage: string, timeoutMs: number, work: (signal: AbortSignal) => Promise<T>): Promise<T> => {
      const startedAt = performance.now();
      if (generation === workspaceInitGeneration) setWorkspaceInitStage(stage);
      console.info('[workspace-init]', { event: 'start', stage, generation });
      let timer: ReturnType<typeof setTimeout> | undefined;
      try {
        const value = await Promise.race([
          work(controller.signal),
          new Promise<never>((_, reject) => {
            timer = setTimeout(() => {
              controller.abort();
              reject(new Error(`workspace_init_timeout:${stage}`));
            }, timeoutMs);
          }),
        ]);
        console.info('[workspace-init]', { event: 'end', stage, generation, duration_ms: Math.round(performance.now() - startedAt) });
        return value;
      } catch (error) {
        console.error('[workspace-init]', { event: 'error', stage, generation, duration_ms: Math.round(performance.now() - startedAt), error });
        throw error;
      } finally {
        if (timer) clearTimeout(timer);
      }
    };
    // Installed pages have an empty, memory-only store. The outer tree owns
    // the catalogue, and createSessionNavigator verifies the selected detail
    // before switching. Never block the first click on a second full list.
    if (installedOwner) return;
    // Reconcile the browser cache before any standalone panel can use it.
    const backendSessions = await runStage('正在加载会话…', 15_000, signal => getSessions({ signal }));
    if (generation !== workspaceInitGeneration || controller.signal.aborted) return;
    sessionStore.mergeSessions(backendSessions.map(item => sessionFromSummary(item)), 'active');

    const sessions = sessionStore.sessions();
    const currentSessionId = sessionStore.currentSessionId();
    
    if (currentSessionId) {
      // Restore the current session's messages
      const currentSession = sessions.find(s => s.session_id === currentSessionId);
      if (currentSession) {
        // Opening history is read-only. Start workers on an explicit action, not on app startup.
        await runStage('正在加载工作区能力…', 15_000, loadStatus);
        if (generation !== workspaceInitGeneration || controller.signal.aborted ||
            currentSessionId !== sessionStore.currentSessionId()) return;
        sessionStore.setMessages(currentSession.messages);
        const restoredAgentName = currentSession.agent_name || '';
        const visibleRestoredAgentName = toVisibleAgentName(restoredAgentName);
        if (restoredAgentName) {
          sessionStore.setSelectedAgentName(visibleRestoredAgentName || restoredAgentName);
        }
        sessionStore.setSelectedSchedulerMode(
          getEffectiveSchedulerMode(visibleRestoredAgentName || restoredAgentName, currentSession.scheduler_mode)
        );
        return;
      } else {
        // Current session not found, switch to first available
        if (sessions.length > 0) {
          sessionStore.switchSession(sessions[0].session_id);
        } else {
          sessionStore.clearCurrentSession();
        }
      }
    } else {
      // No current session ID, use the first session
      if (sessions.length > 0) {
        sessionStore.switchSession(sessions[0].session_id);
      }
    }
    
    await runStage('正在加载工作区能力…', 15_000, loadStatus);
  };

  if (installedOwner) createEffect(on(sessionStore.currentSessionId, id => {
    if (id) void loadStatus();
  }));

  const startWorkspace = async () => {
    setWorkspaceInitState('loading');
    try {
      await initializeWorkspace();
      if (disposed) return;
      setWorkspaceInitState('ready');
      // Restore the scoped tabs first, but do not replay a link the user has left.
      if (startupSettingsPage) {
        const page = startupSettingsPage;
        startupSettingsPage = undefined;
        if (studioPageFromHash(window.location.hash) === page) navigate(page);
      }
    } catch (error) {
      if (disposed) return;
      console.error('Failed to initialize workspace:', error);
      setWorkspaceInitState('failed');
      if (installedOwner) tellShell({ kind: 'startup-failed' });
    }
  };

  onMount(() => {
    if (props.user.tenant_status === 'inactive') {
      setWorkspaceInitState('ready');
      return;
    }
    void startWorkspace();

    const syncScheduledResults = async () => {
      if (!currentUser() || currentUser()?.tenant_status === 'inactive') return;
      try {
        const data = await listScheduledNotifications();
        if (disposed) return;
        const unseen = (data.notifications || []).filter((item) => {
          const id = String(item.id || '').trim();
          return id && !seenScheduledNotificationIds.has(id);
        });
        for (const item of unseen) {
          const id = String(item.id || '').trim();
          const sourceSessionId = String(item.source_session_id || '').trim();
          if (id && !sourceSessionId) seenScheduledNotificationIds.add(id);
        }
        const sourceSessionIds = Array.from(new Set(
          unseen
            .map((item) => String(item.source_session_id || '').trim())
            .filter(Boolean),
        ));
        for (const sourceSessionId of sourceSessionIds) {
          if (
            sessionStore.currentSessionId() === sourceSessionId
            && sessionStore.isRunning()
          ) {
            continue;
          }
          const detail = await getSession(sourceSessionId, { bustCache: true });
          if (disposed) return;
          if (!detail) continue;
          sessionStore.setSessions((prev) => prev.map((session) => (
            session.session_id === sourceSessionId
              ? {
                  ...session,
                  messages: detail.messages || [],
                  updated_at: Date.now(),
                }
              : session
          )));
          if (sessionStore.currentSessionId() === sourceSessionId) {
            sessionStore.setMessages(detail.messages || []);
            const latest = unseen.find((item) => item.source_session_id === sourceSessionId);
            if (latest) sessionStore.setStatus(latest.title || '定时任务已完成');
          }
          for (const item of unseen) {
            if (String(item.source_session_id || '').trim() !== sourceSessionId) continue;
            const id = String(item.id || '').trim();
            if (id) seenScheduledNotificationIds.add(id);
          }
        }
      } catch (error) {
        console.error('Failed to sync scheduled task results:', error);
      }
    };

    void syncScheduledResults();
    const scheduledResultTimer = window.setInterval(() => {
      void syncScheduledResults();
    }, 3000);
    onCleanup(() => window.clearInterval(scheduledResultTimer));
  });
  onCleanup(() => { disposed = true; workspaceInitGeneration += 1; workspaceInitAbort?.abort(); });

  const sessionInfoContent = (popover = false) => (
    <div class={popover ? 'studio-chat-info-popover' : 'studio-session-info'}>
      <Show when={popover}>
        <div class="studio-session-actions" aria-label="当前任务上下文">
          <button type="button" data-ripple title={`打开工作区：${workspaceLabel(currentWorkspaceId()) || '未选择'}`} onClick={()=>{sessionInfoDetails.open=false;openCompanion('assets');navigate('console');}}><span>工作区</span><b>{workspaceLabel(currentWorkspaceId()) || '未选择'}</b></button>
          <div class="task-context-agent" title="当前 Agent"><span>执行</span><b>{currentAgentLabel()}</b></div>
          <button type="button" data-ripple disabled={!pageAvailable('mcp')} title={mcpTooltip()} onClick={()=>{sessionInfoDetails.open=false;navigate('mcp');}}><span>MCP</span><b>{mcpStatusLabel()}</b></button>
          <button type="button" data-ripple title="打开协作" onClick={()=>{sessionInfoDetails.open=false;openCompanion('collaboration');}}><span>协作</span><b>{sessionStore.subagentStates().length ? `${sessionStore.subagentStates().length} 个任务` : '未启动'}</b></button>
        </div>
      </Show>
      <p>{currentSessionCode()}</p>
      <p>{currentSessionSummary()}</p>
      <p>模式：{currentAgentLabel()}</p>
      <Show when={isResearchSession()}><p>已关联课题；研究记录按内容归属，不自动收录全部消息。</p></Show>
    </div>
  );

  const navigate = (page: StudioPage, section?: SettingsSection) => {
    if (!pageAvailable(page)) return;
    if (page === 'mcp' || page === 'settings') {
      const next = section ?? (page === 'mcp' ? 'mcp' : undefined);
      props.openSettings?.(next);
      if (window.location.hash === `#/${page}`) window.history.replaceState(null, '', '#/console');
      return;
    }
    if (page === 'assets' || page === 'changes') {
      openCompanion(page);
      page = 'console';
    }
    if (page === 'structure') {
      openCompanion('structure');
      page = 'console';
    }
    if (page === 'sidechat') {
      const existing = companionTabs().find(tab=>isSideChatView(tab) && tab.slice(9)===readSideChatSelection(sessionStore.currentSessionId() || '')) || companionTabs().find(isSideChatView);
      if (existing) openCompanion(existing);
      else void createSideChat();
      page = 'console';
    }
    if (isCollaborationPage(page)) {
      openCompanion('collaboration');
      if (page === 'team') setCollaborationTab('tasks');
      else if (page === 'subagents') setCollaborationTab('tasks');
      page = 'console';
    }
    if (page !== 'console') {
      openCompanion(`page:${page}`);
      page = 'console';
    }
    setMainSection(page);
    if (window.location.hash !== `#/${page}`) window.location.hash = `/${page}`;
  };
  const focusJob = (detail: { id: string; account?: boolean; sessionId?: string; workspaceId?: string }, pending?: JobRead) => {
    const account = namedSite && detail?.account === true && /^exec-[a-f0-9]{32}$/.test(detail.id);
    if (!detail?.id || !pageAvailable('jobs') ||
        !account && (detail.sessionId !== sessionStore.currentSessionId() || detail.workspaceId !== currentWorkspaceId())) {
      pending?.cancel.abort();
      return;
    }
    setSearchRecordFocus({ kind: 'job', id: detail.id, key: Date.now(), account, pending });
    navigate('jobs');
  };
  const prefillComposer = async (text: string, prepare?: () => void, append = false) => {
    const currentKey = () => composerKey(sessionStore.currentSessionId());
    const key = currentKey(), workspace = currentWorkspaceId();
    const addition = text.trim();
    if (addition && composerDrafts.get(key).text && !append) {
      if (!await confirmAction('输入框里已有未发送的文字。把这段请求追加到草稿末尾吗？不会自动发送。', { title: '保留现有草稿', confirmLabel: '追加到草稿' })) return;
      if (currentKey() !== key || currentWorkspaceId() !== workspace) return;
    }
    navigate('console');
    prepare?.();
    if (addition) {
      const existing = composerDrafts.get(key).text;
      composerDrafts.update(key, {text: existing ? existing + '\n' + addition : addition});
    }
    window.dispatchEvent(new CustomEvent('tcode-focus-composer'));
  };
  const openServiceSettings = (section: 'mcp' | 'desktop') => {
    if (section === 'mcp') navigate('mcp');
    else navigate('settings', 'desktop');
  };
  createEffect(on(
    () => sessionStore.filePreviewRequest()?.key,
    () => {
      const req = sessionStore.filePreviewRequest();
      if (req?.path) {
        // Reuse the same file tab for the upload chip and its workspace listing.
        const path = req.siteFile ? req.path : normalizeInlineFilePath(req.path, isDesktop);
        openCompanion(previewView(path, req.sideSessionId ? {sideSessionId: req.sideSessionId} : req.siteFile));
        setMainSection('console');
      }
    },
  ));
  onMount(() => {
    if (mainSection() !== 'console') navigate(mainSection());
    const listeners: Record<string, EventListener> = {
      'tcode-prefill-composer': event => {
        const detail = (event as CustomEvent).detail;
        if (typeof detail?.text === 'string' && detail.text.trim()) void prefillComposer(detail.text, undefined, detail.append === true);
      },
      [openResultSession]: event => {
        const detail = (event as CustomEvent).detail;
        if (!namedSite || !detail?.source || detail.source !== siteScope() || !detail.session_id) return;
        void navigation.open(detail.session_id, {station: detail}).then(ok => {
          if (!ok || detail.source !== siteScope()) return;
          sessionStore.setStatus(detail.attached ? '结果已加入新会话草稿，尚未发送。' : '已打开原有草稿，内容未改动。');
          window.dispatchEvent(new CustomEvent('tcode-focus-composer'));
        }).catch(() => showFeedback('请从本站项目列表打开新会话。'));
      },
      'tcode-open-goal-result': event => focusJob((event as CustomEvent).detail),
      'tcode-open-goal-jobs': event => {
        const scope = (event as CustomEvent).detail;
        if (!pageAvailable('jobs') || !scope || scope.sessionId !== sessionStore.currentSessionId() ||
            scope.workspaceId !== currentWorkspaceId()) return;
        clearJobFocus();
        navigate('jobs');
      },
      'tcode-open-research-center': () => navigate('research'),
      [excerptEvent]: event => {
        const source = (event as CustomEvent<ExcerptPreview>).detail;
        if (places.key() && source?.sourceId === sessionStore.currentSessionId() && source.workspaceId === currentWorkspaceId()) {
          setExcerpt(source);
        }
      },
      'tcode-open-research-session': openResearchSession,
      'tcode-continue-research': openResearchSession,
      'tcode-open-finding-follow-up': event => {
        const {session, reviewId} = (event as CustomEvent).detail || {};
        if (session !== sessionStore.currentSessionId() || !places.project()) return;
        if (!reviewId) { places.openFollowUp(''); showConversation(); return; }
        places.openFollowUp(reviewId); setMergedMainActive(true);
      },
      hashchange: () => { if (window.location.hash.startsWith('#/')) navigate(studioPageFromHash(window.location.hash)); },
      'tcode-open-team-workspace': () => {navigate('subagents');setCollaborationTab('office');},
      'tcode-preview-library-file': event => {
        const path = String((event as CustomEvent).detail?.path || '');
        if (path) sessionStore.requestFilePreview(path);
      },
      'tcode-preview-library-paper': event => {
        const detail = (event as CustomEvent).detail || {};
        const id = String(detail.docId || '');
        if (id) openCompanion(paperPreviewView(id, String(detail.title || id)));
      },
      'tcode-use-library-item-in-chat': event => {
        const detail = (event as CustomEvent).detail || {};
        const text = String(detail.text || '');
        if (!text) return;
        const key = composerKey(sessionStore.currentSessionId());
        const previous = composerDrafts.get(key);
        const path = String(detail.path || '');
        const files = path && !previous.files.some(file=>file.path===path)
          ? [...previous.files, {id:generateId(),name:String(detail.name||path.split('/').pop()||path),path,displayPath:detail.displayPath,mode:'path' as const,source:'mention' as const,sessionId:sessionStore.currentSessionId()||undefined}]
          : previous.files;
        composerDrafts.update(key, {text: [previous.text, text].filter(Boolean).join('\n\n'), files});
        navigate('console');
        window.dispatchEvent(new CustomEvent('tcode-focus-composer'));
      },
      'tcode-reveal-human-review-panel': event => {
        setReviewRequest((event as CustomEvent).detail || {});
        navigate('review');
      },
      'tcode-open-side-chat': event => {
        if (!pageAvailable('sidechat')) return;
        const detail = (event as CustomEvent).detail || {};
        const parent = String(detail.parentSessionId || '');
        if (detail.pending) return;
        if (parent && parent !== sessionStore.currentSessionId() && sessionStore.sessions().some(s=>s.session_id===parent)) {
          sessionStore.switchSession(parent);
        }
        if (detail.discussion) {
          setActiveDiscussionSessionId(String(detail.sessionId || '')); setDiscussionOpen(true);
          navigate('subagents'); setCollaborationTab('discussion'); return;
        }
        if (detail.sessionId) {
          saveSideChatSelection(parent || sessionStore.currentSessionId() || '', String(detail.sessionId));
          openCompanion(`sidechat:${String(detail.sessionId)}`);
          void syncSideChats(parent || sessionStore.currentSessionId() || '');
        } else void createSideChat(String(detail.sourceMessageId || ''));
        navigate('console');
      },
      'tcode-workflow-run-created': event => {
        const detail = (event as CustomEvent).detail || {};
        if (detail.sessionId && sessionStore.sessions().some(s=>s.session_id===detail.sessionId)) sessionStore.switchSession(detail.sessionId);
        setWorkflowRequest({...detail});
        navigate(detail.draftId ? 'runtime-workflow' : 'workflow');
      },
      'tcode-use-research-pack-in-chat': event => {
        const detail = (event as CustomEvent).detail || {};
        const asset_id = String(detail.assetId || '').trim();
        const title = String(detail.title || '').trim() || '导入研究资料';
        const workspace = currentWorkspaceId();
        if (!asset_id || !workspace || workspace !== detail.workspaceId) return;
        void prefillComposer(`请先查阅所选研究资料「${title}」。`, () => {
          const key = composerKey(sessionStore.currentSessionId());
          const saved = currentSession()?.metadata?.research_context?.assets;
          const current = composerDrafts.selectedResearch(key, workspace, saved);
          const selected = { asset_id, title, pack_id: detail.packId, imported_at: detail.importedAt };
          composerDrafts.update(key, { researchSelection: {
            workspace, assets: [selected, ...current.filter(item => item.asset_id !== asset_id)].slice(0, 3),
          } });
        });
      },
      'tcode-open-hypothesis-map': async event => {
        const detail=(event as CustomEvent).detail;
        const link=hypothesisMapLink(detail);if(!link)return;
        try {
          if(currentWorkspaceId()!==link.workspace_id){
            const session=sessionStore.sessions().find(s=>s.workspace_id===link.workspace_id);
            if(!session)throw new Error('请先打开此研究课题所属工作区的会话。');
            await sessionStore.switchSession(session.session_id);
          }
          const projects=await listResearchProjects(link.workspace_id);
          const project=projects.projects.find(p=>p.research_id===link.research_id);
          if(!project)throw new Error('课题不存在或无权访问。');
          const key=Date.now();setSearchRecordFocus({kind:'research',id:link.research_id,project,key,hypothesis:{hypothesisId:link.hypothesis_id,objectId:detail.objectId,objectType:detail.objectType,key}});
          navigate('research');
        } catch(e){await showFeedback(e instanceof Error?e.message:'打开假说地图失败');}
        finally {if(typeof detail.onSettled==='function')detail.onSettled();}
      },
      'tcode-open-research-changes': async event => {
        const detail=(event as CustomEvent).detail;
        const link=researchChangesLink(detail);if(!link)return;
        try {
          if(currentWorkspaceId()!==link.workspace_id){
            const session=sessionStore.sessions().find(s=>s.workspace_id===link.workspace_id);
            if(!session)throw new Error('请先打开此研究版本所属工作区的会话。');
            await sessionStore.switchSession(session.session_id);
          }
          const projects=await listResearchProjects(link.workspace_id);
          const project=projects.projects.find(p=>p.research_id===link.research_id);
          if(!project)throw new Error('课题不存在或无权访问。');
          const key=Date.now();setSearchRecordFocus({kind:'research',id:link.research_id,project,key,comparison:{baseId:link.base_snapshot_id,headId:link.head_snapshot_id,nodeId:typeof detail.nodeId==='string'?detail.nodeId:'project',side:detail.side==='before'?'before':'after',key}});
          navigate('research');
        } catch(e){await showFeedback(e instanceof Error?e.message:'打开研究变化失败');}
        finally {if(typeof detail.onSettled==='function')detail.onSettled();}
      },
      'tcode-use-wiki-in-chat': event => {
        const detail = (event as CustomEvent).detail || {};
        void prefillComposer(detail.text || '', () => {
          window.dispatchEvent(new CustomEvent('tcode-set-wiki-context',{detail}));
        });
      },
      'tcode-save-to-wiki': event => {
        const text=(event as CustomEvent<{text?:string}>).detail?.text;
        if (typeof text==='string' && text.trim()) setAnswerToSave({text, ids:[], workspace:currentWorkspaceId()||''});
      },
      'tcode-open-paper-wiki': event => {
        const detail = (event as CustomEvent<ResearchFocus>).detail || {};
        if (detail.workspace && detail.workspace !== currentWorkspaceId()) return;
        if (typeof detail.saveText==='string') {
          setAnswerToSave({text:detail.saveText, ids:detail.answerIds || [], workspace:currentWorkspaceId() || '', sideSessionId:detail.sideSessionId});
          return;
        }
        setWikiFocus({...detail, workspace:currentWorkspaceId() || ''});
        navigate('wiki');
      },
      'tcode-open-evidence-library': event => {
        const detail = (event as CustomEvent<ResearchFocus>).detail || {};
        if (detail.workspace && detail.workspace !== currentWorkspaceId()) return;
        setEvidenceFocus({...detail, workspace:currentWorkspaceId() || ''});
        navigate('evidence-library');
      },
      'tcode-open-structure': event => {
        const detail = (event as CustomEvent<StructureRequest>).detail;
        if (detail?.path) {setStructureRequest({...detail,sessionId:sessionStore.currentSessionId() || ''});navigate('structure');}
      },
    };
    const commandKey = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.isComposing || !(event.metaKey || event.ctrlKey) || event.key.toLowerCase() !== 'k') return;
      event.preventDefault();
      if (event.shiftKey) switchSessions();
      else setShowCommandPalette(value => !value);
    };
    for (const [name,handler] of Object.entries(listeners)) window.addEventListener(name,handler);
    window.addEventListener('keydown',commandKey);
    if (isCollaborationPage(mainSection())) navigate(mainSection());
    onCleanup(()=>{for (const [name,handler] of Object.entries(listeners)) window.removeEventListener(name,handler);window.removeEventListener('keydown',commandKey);});
  });

  const currentSession = createMemo(() => sessionStore.currentSession());
  const [pluginPanels, setPluginPanels] = createSignal<PanelDescriptor[]>([]);
  const [panelRevision, setPanelRevision] = createSignal(0);
  const panelView = (item: PanelDescriptor): CompanionView => `plugin:${item.plugin}:${item.id}`;
  const panelQuery = createMemo(() => {
    const session = currentSession();
    if (!session?.workdir || !session.session_id || (session.metadata?.harness?.runtime_id || 'tcode-native') !== 'tcode-native') return '';
    return pluginPanelQuery(session);
  });
  onMount(() => {
    const refresh = () => setPanelRevision(value => value + 1);
    window.addEventListener('tcode:plugins-changed', refresh);
    onCleanup(() => window.removeEventListener('tcode:plugins-changed', refresh));
  });
  const removeUnavailablePluginTabs = (items:PanelDescriptor[]) => {
    const available = new Set(items.map(panelView));
    const keep = (view:CompanionView) => !view.startsWith('plugin:') || available.has(view);
    const remaining = companionTabs().filter(keep);
    if (remaining.length !== companionTabs().length) {
      const tabs:CompanionView[] = remaining.length ? remaining : ['collaboration'];
      setCompanionTabs(tabs);
      if (!keep(companionView())) setCompanionView(tabs[tabs.length-1]);
    }
    setClosedCompanionTabs(previous=>previous.filter(keep));
  };
  createEffect(() => {
    panelRevision();
    const query = panelQuery();
    setPluginPanels([]);
    if (namedSite || !query) {
      if (currentSession()?.metadata?.harness?.runtime_id && currentSession()?.metadata?.harness?.runtime_id !== 'tcode-native') untrack(() => removeUnavailablePluginTabs([]));
      return;
    }
    const controller = new AbortController();
    onCleanup(() => controller.abort());
    void fetch('/api/plugins/panels?' + query, {signal:controller.signal, cache:'no-store'})
      .then(async response => { if (!response.ok) throw new Error('插件目录不可用'); return (await response.json()).panels; })
      .then((items:PanelDescriptor[]) => {
        if (controller.signal.aborted) return;
        setPluginPanels(items);
        removeUnavailablePluginTabs(items);
      })
      .catch(() => {});
  });

  const isResearchSession = createMemo(() => Boolean(places.project()));
  const researchNavigationKey = createMemo(() => isResearchSession() ? JSON.stringify([
    identity(), researchLink(currentSession()),
    sessionWorkspaceId(currentSession()), researchSessionTab(),
  ]) : false);
  const [researchNavigation] = createResource(researchNavigationKey, key => {
    const [,id,workspace] = JSON.parse(key);
    return loadResearchNavigation(id, workspace);
  });
  const researchContextTabs = createMemo(() => isResearchSession() ? [
    {id: 'overview', label: '研究概览'},
    ...(researchModuleVisible(researchNavigation()?.hypotheses?.length, researchSessionTab() === 'hypotheses') ? [{id:'hypotheses',label:'假说'}] : []),
    ...(researchModuleVisible(researchNavigation()?.experiments?.length, researchSessionTab() === 'experiments') ? [{id:'experiments',label:'实验与分支'}] : []),
    {id: 'evidence', label: '证据'},
    {id: 'findings', label: '结论'},
    ...(researchNavigation()?.continuation || researchSessionTab() === 'continuation' ? [{id: 'continuation', label: '持续研究'}] : []),
  ] : []);
  const currentWorkspaceId = createMemo(() => sessionWorkspaceId(currentSession()));
  createEffect(on(identity, () => setFindingAlerts(undefined), {defer:true}));
  createEffect(on(() => `${identity()}:${currentWorkspaceId()}`, () => {
    setWebTaskBoard(false);
    setShowCommandPalette(false); setSearchRecordFocus(); setProteinRunRequest(); setSearchMessageFocus(); setSearchSkill('');
  }));
  createEffect(() => {
    const workspace = currentWorkspaceId();
    setWorkflowAlertRuns(null); setReviewAlerts(null); setAsyncIssueAlerts(null);
    setResolvedReviews(new Set<string>());
    setIncompleteAlerts(false);
    setAlertScope(`${identity()}:${workspace}`);
    if (!currentUser() || !workspace) return;
    const alerts = namedSite ? new AbortController() : undefined;
    onCleanup(() => alerts?.abort());
    let disposed = false;
    let loading = false;
    let decisionRevision = 0;
    const onDecision = (event: Event) => {
      const review = (event as CustomEvent<ReviewNoticeItem>).detail;
      decisionRevision++;
      const scope = review.review_data?.workspace_id || sessionWorkspaceId(sessionStore.sessions().find(s =>
        s.session_id === review.review_data?.session_id || s.session_id === review.review_data?.parent_session_id));
      setResolvedReviews(prev => new Set([...prev, reviewKey(scope, review.id), reviewKey(scope, review.identifier || review.id)]));
    };
    reviewDecisions.addEventListener('resolved', onDecision);
    onCleanup(() => reviewDecisions.removeEventListener('resolved', onDecision));
    const refresh = async () => {
      if (loading) return;
      loading = true;
      const revision = decisionRevision;
      try {
        const results = await Promise.allSettled([
          listWorkflowRuns({ workdir_name: workspace }),
          namedSite ? { reviews: [] } : getPendingReviewNotices(),
          getSymphonyLocalIssues(500, '', { workspaceId: workspace, activity: namedSite, signal: alerts?.signal }),
        ]);
        if (disposed) return;
        setIncompleteAlerts(results[0].status === 'rejected' || results[1].status === 'rejected' ||
          (results[1].status === 'fulfilled' && 'total' in results[1].value && results[1].value.total > results[1].value.reviews.length));
        if (results[0].status === 'fulfilled') setWorkflowAlertRuns(results[0].value.runs);
        if (results[1].status === 'fulfilled') {
          setReviewAlerts(results[1].value.reviews);
          if (revision === decisionRevision) setResolvedReviews(new Set<string>());
        }
        if (results[2].status === 'fulfilled') setAsyncIssueAlerts(results[2].value.issues);
      } finally { loading = false; }
    };
    reviewDecisions.addEventListener('stale', refresh);
    onCleanup(() => reviewDecisions.removeEventListener('stale', refresh));
    void refresh();
    const timer = window.setInterval(() => { if (!document.hidden) void refresh(); }, 10000);
    onCleanup(() => { disposed = true; window.clearInterval(timer); });
  });
  const runtimeNotices = createMemo(() => {
    const currentScope = `${identity()}:${currentWorkspaceId()}`;
    const fresh = alertScope() === currentScope;
    return activeRuntimeNotices(
      sessionStore.sessions(), currentWorkspaceId(),
      fresh ? workflowAlertRuns() : null,
      fresh ? reviewAlerts() : null,
      fresh ? asyncIssueAlerts() : null,
    ).filter(stillPending);
  });
  const noticeCounts = createMemo(() => {
    const notices = runtimeNotices();
    const unreadAsync = sessionStore.sessions()
      .filter(session => sessionWorkspaceId(session) === currentWorkspaceId())
      .reduce((count, session) => count + Number(session.async_completion_unread_count || 0), 0);
    return {
      jobs: notices.filter(notice => notice.page === 'jobs').length + unreadAsync,
      review: notices.filter(notice => notice.page === 'review').length,
      workflow: notices.filter(notice => notice.page === 'workflow' || notice.page === 'runtime-workflow').length,
    };
  });
  // The sidebar spans workspaces. The review queue is account-scoped, but the
  // live workflow list is only authoritative for the selected workspace.
  const sidebarReviews = createMemo(() => {
    const workspace = currentWorkspaceId();
    const otherSessions = sessionStore.sessions().filter(s => sessionWorkspaceId(s) !== workspace);
    const reviews = alertScope() === `${identity()}:${workspace}` ? reviewAlerts() : null;
    return [...runtimeNotices(), ...activeRuntimeNotices(otherSessions, '', null, reviews)]
      .filter(n => n.kind === 'review' && stillPending(n));
  });
  const actions = createMemo(() => actionNotices(sessionStore.sessions(), sidebarReviews(), findingAlerts()?.requests || [],
    sessionStore.getSessionRuntimeState, id => sessionStore.currentSessionId() === id || hasActiveChatSocket(id),
    sessionStore.questionHistory()));
  const bellNotices = createMemo(() => [
    ...actions().map(n => ({...n, workspaceLabel: workspaceLabel(n.workspaceId!)})),
    ...runtimeNotices().filter(n => n.kind !== 'review').map(n => ({...n, workspaceId:currentWorkspaceId()})),
  ]);
  const openRuntimeNotice = async (notice: RuntimeNotice) => {
    const id = notice.sessionId, owner = identity();
    const current = () => !disposed && owner === identity() && sessionStore.currentSessionId() === id;
    try {
      if (id) {
        const expected = sessionStore.sessions().find(s => s.session_id === id);
        if (!expected || notice.workspaceId && sessionWorkspaceId(expected) !== notice.workspaceId) {
          throw new Error('此事项已不在当前工作区，请刷新后重试。');
        }
        if (!await navigation.open(id, {expected}) || !current()) return;
      }
      if (notice.finding) {
        if (!current() || researchLink(currentSession()) !== notice.finding.research_id) return;
        places.openFollowUp(notice.finding.review_id); setMergedMainActive(true); return;
      }
      if (notice.action === 'permission' || notice.action === 'question') {
        const status = await getChatRuntimeStatus(id);
        if (!current()) return;
        const valid = notice.action === 'permission' ? status?.pending_permission_id === notice.externalId
          && sessionStore.getSessionRuntimeState(id).permissionRequest?.request_id === notice.externalId
          : [status?.question_request, ...(status?.question_requests || [])].some(q => q?.request_id === notice.externalId);
        if (!status || !valid) {
          window.dispatchEvent(new Event('tcode-finding-review-changed'));
          throw new Error(status ? '该请求已处理或发生变化，请核对最新待办。' : '暂时无法核实该请求，请稍后重试。');
        }
        setResearchSessionTab('task'); setMergedMainActive(true);
        requestAnimationFrame(() => {
          if (!current()) return;
          const question = notice.action === 'question';
          const target = document.querySelector('.studio-chat ' + (question ? '.question-pager' : '.permission-request'));
          if (question) target?.dispatchEvent(new CustomEvent('tcode-focus-question', {detail:notice.externalId}));
          target?.scrollIntoView({block:'nearest'});
        });
        return;
      }
    } catch (error) {
      if (!disposed && owner === identity()) void showFeedback(error instanceof Error ? error.message : '无法确认待办，请刷新后重试。');
      return;
    }
    if (notice.page === 'workflow' || notice.page === 'runtime-workflow') {
      setWorkflowRequest({ sessionId: notice.sessionId, runId: notice.externalId });
    } else if (notice.page === 'review') {
      setReviewRequest({ pendingOnly:true, reviewId: notice.reviewId,
        reviewIdentifier: notice.externalId !== notice.reviewId ? notice.externalId : undefined });
    }
    navigate(notice.page);
  };
  const currentRuntime = createMemo(() => {
    const sessionId = sessionStore.currentSessionId();
    if (!sessionId) return null;
    return sessionStore.getSessionRuntimeState(sessionId);
  });
  const mcpStatusLabel = createMemo(() => {
    if (namedSite) return pageAvailable('mcp') ? '本站工具' : '未开放';
    if (!mcpStatusLoaded()) return '读取中';
    if (mcpStatusError()) return '状态异常';
    if (mcpServers().length === 0) return '未配置';
    const total = `${mcpConnectedCount()}/${mcpServers().length}`;
    const asyncTotal = `${asyncMCPConnectedCount()}/${asyncMCPServers().length}`;
    return `${total} 已连接 · 异步 ${asyncTotal}`;
  });
  const currentSessionTitle = createMemo(() => {
    const session = currentSession();
    if (session?.title) return session.title;
    const firstLine = String(session?.messages?.[0]?.content || '')
      .trim()
      .split('\n')[0]
      .trim();
    if (firstLine) {
      return firstLine.slice(0, 78);
    }
    if (session?.workdir_name) return workspaceLabel(currentWorkspaceId());
    return '欢迎使用 BenchThread';
  });
  const currentGoalLabel = createMemo(() => {
    const session = currentSession();
    return taskRuntimeSessionOutcomeBadge(null,session?.goal_terminal_status,session?.goal_status)?.label;
  });
  const currentSessionSummary = createMemo(() => {
    const runtime = currentRuntime();
    const runtimeStatus = String(runtime?.status || '');
    if (runtime?.questionRequest) return '当前会话正在等待你的回答。';
    if (runtime?.permissionRequest) return '当前会话正在等待权限确认。';
    if (runtimeStatus.includes('待接入指导（单步）') || runtimeStatus.includes('待继续（单步）')) {
      return '当前会话正在切换到你刚刚追加的人工指导。';
    }
    if (runtimeStatus.includes('待执行追加指导（单步）')) {
      return '当前会话已记下你的追加指导，会在当前步骤结束后执行。';
    }
    if (runtimeStatus.includes('异步运行')) {
      return '流程详情中存在进行中的异步任务。';
    }
    if (runtime?.runningTool?.tool_name) {
      return `当前工具调用：${runtime.runningTool.tool_name}`;
    }
    if (sessionStore.isRunning()) {
      return sessionStore.status() || '编排任务正在执行中。';
    }
    if (currentSession()?.workdir_name) {
      return `工作目录：${workspaceLabel(currentWorkspaceId())}`;
    }
    if (sessionStore.currentSessionId() && sessionStore.messages().length > 0) {
      return '会话历史已恢复，正在同步工作目录与流程信息。';
    }
    return '尚未检测到活动会话。可以直接开始新对话，或先配置一个工作目录。';
  });
  const currentSessionCode = createMemo(() => {
    const sessionId = String(sessionStore.currentSessionId() || '').trim();
    if (!sessionId) return '会话: --';
    return `会话: ${sessionId.slice(0, 8).toUpperCase()}`;
  });
  const currentStatusLabel = createMemo(() => {
    const runtime = currentRuntime();
    const runtimeStatus = String(runtime?.status || '');
    if (runtime?.questionRequest) return '等待回答';
    if (runtime?.permissionRequest) return '待确认';
    if (runtimeStatus.includes('待接入指导（单步）') || runtimeStatus.includes('待继续（单步）')) return '待接入';
    if (runtimeStatus.includes('待执行追加指导（单步）')) return '待执行';
    if (runtimeStatus.includes('异步运行')) return '异步运行';
    if (sessionStore.isRunning()) return '运行中';
    if (currentGoalLabel()) return currentGoalLabel()!;
    if (sessionStore.messages().length > 0) return '空闲';
    return '未开始';
  });
  const currentStatusClass = createMemo(() => {
    const runtime = currentRuntime();
    const runtimeStatus = String(runtime?.status || '');
    if (runtime?.questionRequest) return 'border-[#1f6feb]/30 bg-[#1f6feb]/12 text-[#8ed5ff]';
    if (runtime?.permissionRequest) return 'border-[#f1a02b]/30 bg-[#f1a02b]/12 text-[#ffc176]';
    if (runtimeStatus.includes('待接入指导（单步）') || runtimeStatus.includes('待继续（单步）')) {
      return 'border-[#4ecdc4]/30 bg-[#4ecdc4]/12 text-[#9df3ed]';
    }
    if (runtimeStatus.includes('待执行追加指导（单步）')) {
      return 'border-[#f5c451]/30 bg-[#f5c451]/12 text-[#ffe49a]';
    }
    if (runtimeStatus.includes('异步运行')) {
      return 'border-[#f59e0b]/30 bg-[#f59e0b]/12 text-[#ffd17a]';
    }
    if (sessionStore.isRunning()) return 'border-[#38b46a]/30 bg-[#38b46a]/10 text-[#9ee6bb]';
    return 'border-[#3e484f] bg-[#1b2024] text-[#bdc8d1]';
  });
  const currentAgentLabel = createMemo(() => {
    const agentName = currentSession()?.agent_name || sessionStore.selectedAgentName();
    const visibleName = toVisibleAgentName(agentName) || agentName || 'build';
    return agentDisplayLabel(visibleName);
  });
  const currentSessionIsArchived = createMemo(() => Boolean(currentSession()?.is_archived));
  const openConsole = () => {
    setSidebarCloseRequest(value => value + 1);
    if (workspaceMerged()) setMergedMainActive(true);
    navigate('console');
  };
  const openHistoryModal = () => setShowHistoryModal(true);
  const openSkillCenter = () => {setSearchSkill('');setShowSkillLibrary(true);};
  const openSessionLauncher = () => setSessionLauncherRequest(previous=>previous+1);
  const commandItems = createMemo(() => [
    ...studioPages.filter(page => pageAvailable(page.id)).map(item => ({id:`page:${item.id}`,label:`打开${item.label}`,detail:item.group,run:()=>navigate(item.id)})),
    ...availableSettingsSections(isDesktop || Boolean(currentUser()?.password_mode), Boolean(currentWorkspaceId()), Boolean(MobileSettings && !namedSite))
      .map(({id, label, detail, group}) => ({
        id: `settings:${id}`, label: `设置：${label}`, detail, keywords: `settings ${id} ${group}`, run: () => navigate('settings', id),
      })),
    ...mcpServers().map(server=>({id:`mcp:${server.name}`,label:server.name,detail:'MCP 服务',run:()=>navigate('mcp')})),
    {id:'new',label:'新建任务',detail:'选择工作区并开始普通会话',keywords:'workspace session',run:openSessionLauncher},
    {id:'sessions',label:'切换会话',detail:'普通、研究和同课题会话',keywords:'switch session',run:switchSessions},
    ...(places.previous() ? [{id:'previous',label:'返回上一会话',detail:sessionTitle(places.previous()!),run:goPrevious}] : []),
    {id:'assets',label:'打开文件与改动',detail:'查看本地文件、产物和 Review',keywords:'artifact diff',run:()=>navigate('assets')},
    {id:'library',label:'打开资料库',detail:'查看本地文献和其他工作区资料',keywords:'paper document library pdf',run:()=>navigate('library')},
    {id:'structure',label:'打开三维结构',detail:'查看并选择结构位点',keywords:'pdb sdf molecule',run:()=>navigate('structure')},
    {id:'review',label:'打开结果审查',detail:'处理待确认的结果和评论',keywords:'review',run:()=>navigate('review')},
    {id:'jobs',label:'显示远程计算',detail:'查看异步 MCP 进度、日志和取消',keywords:'mcp job log',run:()=>navigate('jobs')},
    {id:'collaboration',label:'打开协作',detail:'查看 Subagent 与旁支讨论',keywords:'subagent team',run:()=>navigate('subagents')},
    {id:'plan',label:'起草任务计划请求',detail:'填入聊天草稿，发送后再制定计划',keywords:'制定任务计划 goal plan',run:()=>void prefillComposer('请先为当前任务制定计划：列出目标、非目标、所需数据与服务、执行阶段、验证方式和完成条件。')},
    {id:'branch',label:'起草实验分支请求',detail:'填入聊天草稿，不会立即创建分支',keywords:'创建实验分支 branch compare',run:()=>void prefillComposer('请从当前任务创建一个实验分支，保留原始输入，使用独立输出目录和运行记录，并先询问需要修改的参数。')},
  ]);
  let searchNavigationVersion = 0;
  const openSearchHit = async (hit: SearchHit, referenceWorkspace?:string) => {
    const version = ++searchNavigationVersion, revision = navigation.revision();
    const scope = `${identity()}:${currentWorkspaceId()}`;
    try {
      if (hit.kind === 'session' || hit.kind === 'message' || (hit.kind === 'workflow' && hit.sessionId)) {
        const detail = await getSession(hit.sessionId || hit.id, {bustCache: true});
        if (!detail || version !== searchNavigationVersion || scope !== `${identity()}:${currentWorkspaceId()}`) return;
        if (navigation.revision() !== revision) return;
        if (referenceWorkspace && (detail.is_archived || detail.parent_id ||
          (detail.workspace_id || detail.workdir_name) !== referenceWorkspace ||
          (hit.kind==='message' && !detail.messages.some(message=>message.id===hit.id)))) {
          await showFeedback('来源已变化，请重新搜索引用');
          return;
        }
        navigation.invalidate();
        sessionStore.upsertSession(sessionFromDetail(detail));
        sessionStore.switchSession(detail.session_id);
        if (hit.kind !== 'workflow') { navigate('console'); setMergedMainActive(true); }
        if (hit.kind === 'message') setResearchSessionTab('task');
        if (hit.kind === 'message') setSearchMessageFocus({sessionId: detail.session_id, messageId: hit.id, key: Date.now()});
      }
      if (hit.kind === 'session' || hit.kind === 'message') return;
      if (hit.kind === 'file') sessionStore.requestFilePreview(hit.id);
      else if (hit.kind === 'paper') openCompanion(paperPreviewView(hit.id, hit.title));
      else if (hit.kind === 'wiki') window.dispatchEvent(new CustomEvent('tcode-open-paper-wiki', {detail: {pageId: hit.id}}));
      else if (hit.kind === 'protein-run') { setProteinRunRequest({runId: hit.id, key: Date.now()}); navigate('protein-runs'); }
      else if (hit.kind === 'workflow') { setWorkflowRequest({runId: hit.templateKey || hit.draftId ? undefined : hit.id, templateKey: hit.templateKey, draftId: hit.draftId, sessionId: hit.sessionId}); navigate(hit.temporary ? 'runtime-workflow' : 'workflow'); }
      else if (hit.kind === 'skill') {setSearchSkill(hit.id);setShowSkillLibrary(true);}
      else if (['research','scheduled','job'].includes(hit.kind)) {
        setSearchRecordFocus({kind: hit.kind, id: hit.id, key: Date.now(), project: hit.project});
        navigate(hit.kind === 'job' ? 'jobs' : hit.kind as 'research' | 'scheduled');
      }
    } catch (error) { await showFeedback(error instanceof Error ? error.message : '无法打开搜索结果，请重试'); }
  };
  const stationCommand = bindWorkspace({ ready: () => workspaceInitState() === 'ready', navigation, navigate,
    history: openHistoryModal, skills: openSkillCenter, focusJob, refreshDirectory, forgetWorkspace });
  const handleStartConversation = () => {
    if (sessionStore.currentSessionId()) window.dispatchEvent(new CustomEvent('tcode-focus-composer'));
    else openSessionLauncher();
  };
  const openKanbanHumanReview = (card: KanbanCard) => {
    const target = String(card.root_session_id || card.session_id || '').trim();
    if (target && sessionStore.sessions().some(session=>session.session_id===target)) sessionStore.switchSession(target);
    setReviewRequest({reviewId:card.human_review?.id || '',reviewIdentifier:card.human_review?.identifier || ''});
    navigate('review');
  };

  return (
        <Show when={workspaceInitState() === 'ready'} fallback={
          <Show when={workspaceInitState() === 'failed'} fallback={<AppLoading label={workspaceInitStage()} />}>
            <WorkspaceInitError onRetry={startWorkspace}/>
          </Show>
        }>
        <StudioShell pluginNavigation={<For each={pluginPanels()}>{panel => <button aria-label={panel.title} onClick={() => openCompanion(panelView(panel))}><StudioGlyph name="plugins" size={16}/>{panel.title}</button>}</For>} page={mainSection()} onNavigate={navigate}
          onOpenTaskBoard={!isDesktop && namedSite && !installedOwner && pageAvailable('jobs') ? () => setWebTaskBoard(true) : undefined}
          onPhoneTasks={!isDesktop && !installedOwner && pageAvailable('jobs') ? () => setWebTaskBoard(true) : undefined}
          mergedMainActive={mergedMainActive()} onMergedChange={setWorkspaceMerged} splitRequest={splitRequest()}
          identity={siteScope() || identity()}
          workspace={currentWorkspaceId()} workspaceLabel={workspaceLabel(currentWorkspaceId())} sessionTitle={currentSessionTitle()} status={currentStatusLabel()}
          notices={bellNotices()} onNoticeSelect={openRuntimeNotice}
          noticesIncomplete={offline() || incompleteAlerts() || findingAlerts()?.complete === false}
          completionNotices={(onCount, close, isOpen, research) => <Suspense><AsyncCompletionNotifications onCount={onCount} onOpen={close}
            isOpen={isOpen()} research={research} workspaceId={currentWorkspaceId()}/></Suspense>}
          noticeCounts={noticeCounts()}
          contextTabs={researchContextTabs()}
          activeContextTab={researchSessionTab()}
          onContextTabSelect={id=>{setResearchSessionTab(id as SessionTab);setMergedMainActive(true);}}
          relatedSessionCount={places.related().length} onRelatedSessions={switchRelated}
          sidebarRequest={sessionLauncherRequest()} sidebarCloseRequest={sidebarCloseRequest()}
          onNewSession={openSessionLauncher}
          onOpenLocalSession={id => { void navigation.open(id, { hydrate: true }); }}
          onCommandPalette={()=>setShowCommandPalette(true)}
          onOpenSkillCenter={openSkillCenter}
          onOpenServiceSettings={openServiceSettings}
          skillCount={skills().length} subagentCount={sessionStore.subagentStates().length}
          browserActive={isDesktop && companionView().startsWith('browser:') && !(workspaceMerged()&&mergedMainActive())}
          inspectorTabs={companionTabs().map(id=>({ id, label: companionLabel(id), title: companionTitle(id) }))}
          activeInspectorTab={!companionTabs().length || (workspaceMerged() && mergedMainActive()) ? undefined : companionView()}
          onInspectorTabSelect={id=>{
            const tab = companionTabs().find(view=>view === id);
            if (!tab) return;
            openCompanion(tab);
          }}
          inspectorTitle="伴随查看" inspectorRequest={inspectorRequest()} inspectorCloseRequest={inspectorCloseRequest()} onInspectorVisibility={setInspectorVisible}
          chatHeader={
          <div class="studio-chat-header">
            <div class="session-nav">
              <Show when={places.previous()}>{previous =>
                <button type="button" class="session-back" aria-label={`返回上一会话 ${sessionTitle(previous())}`}
                  data-hint={`返回 ${sessionTitle(previous())}`} onClick={goPrevious}>
                  <svg aria-hidden="true" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M19 12H5m6 6-6-6 6-6"/></svg>
                </button>
              }</Show>
              <button type="button" class="studio-workspace-link studio-breadcrumb"
                data-hint=""
                aria-label={'打开工作区：' + (workspaceLabel(currentWorkspaceId()) || '未选择')}
                onClick={() => openCompanion('assets')}>{workspaceLabel(currentWorkspaceId()) || '工作区'}</button>
              <span class="crumb-separator" aria-hidden="true">›</span>
              <h1 data-hint={currentSessionTitle()}>{currentSessionTitle()}</h1>
              <button type="button" class="session-trigger" aria-haspopup="dialog" aria-label="切换会话"
                data-hint="切换会话 (Ctrl / ⌘ ⇧ K)" onClick={switchSessions} data-research={isResearchSession()}>
                <Show when={isResearchSession()}><span>研究</span></Show>
                <StudioGlyph name="down" size={14}/>
              </button>
            </div>
            <RunDirectory turns={chatTurns()} disabled={!sessionStore.currentSessionId()} onNavigate={messageId => {
              const sessionId = sessionStore.currentSessionId();
              if (!sessionId) return;
              setResearchSessionTab('task');
              setSearchMessageFocus({sessionId, messageId, key: performance.now()});
            }} />
            <Show when={!currentSessionIsArchived() && currentGoalLabel()} fallback={<TaskLifecycleStrip compact />}>
              <button type="button" class="task-goal-summary" data-hint="查看目标与验收详情" aria-haspopup="dialog"
                aria-label={`查看当前目标详情，${currentGoalLabel()}`}
                onClick={() => window.dispatchEvent(new CustomEvent('tcode-open-goal-details', {
                  detail:{sessionId:sessionStore.currentSessionId(), current:true},
                }))}>
                <span class="task-phase-dot" aria-hidden="true" />{currentGoalLabel()}
                <svg aria-hidden="true" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="m9 6 6 6-6 6"/></svg>
              </button>
            </Show>
            <Show when={!currentGoalLabel() && currentStatusLabel() !== '空闲'}><span class={`studio-chat-status shrink-0 rounded-full border px-2 text-[10px] ${currentStatusClass()}`}>{currentStatusLabel()}</span></Show>
            <Show when={currentSessionIsArchived()}><span class="shrink-0 text-[10px]">已归档</span></Show>
            <button class="side-chat-trigger" aria-label="打开侧边聊天" data-hint="" disabled={!sessionStore.currentSessionId() || !pageAvailable('sidechat')}
              title={pageAvailable('sidechat') ? '打开侧边聊天' : '本站暂未开放侧聊'}
              onClick={()=>navigate('sidechat')}><StudioGlyph name="chat" size={16}/></button>
            <details ref={sessionInfoDetails} class="studio-chat-info">
              <summary aria-label="会话信息与操作" data-hint="">⋯</summary>
              {sessionInfoContent(true)}
            </details>
          </div>
          }
          actions={props.accountMenu}
          sidebar={<Suspense fallback={<LazyPanelFallback label="正在加载会话列表..." />}>
            <SessionList embedded forgetWorkspace={forgetWorkspace} navigation={navigation} stationCommand={stationCommand?.()} onSelect={() => setSidebarCloseRequest(value => value + 1)} width={280} workspaceLabel={workspaceLabel} workdirs={workdirs} refreshDirectory={refreshDirectory} openCreateRequest={sessionLauncherRequest()}
              reviewNotices={actions().filter(n => n.kind === 'review' && n.action !== 'question' && n.action !== 'permission')}
              onOpenReview={openRuntimeNotice} onFindings={snapshot => setFindingAlerts(last => snapshot ||
                {requests:last?.requests || [], complete:false})}
              onOpenInteraction={(id, kind) => {
                setResearchSessionTab('task');
                setMergedMainActive(true);
                requestAnimationFrame(() => {
                  if (sessionStore.currentSessionId() !== id) return;
                  const selector = kind === 'permission' ? '.permission-request' : '.question-pager';
                  document.querySelector(`.studio-chat ${selector}`)?.scrollIntoView({block:'nearest'});
                });
              }}
              onOpenHome={openConsole} onOpenHistory={openHistoryModal} />
          </Suspense>}
          inspectorScope={`${identity()}:${currentWorkspaceId()}:${sessionStore.currentSessionId() || ''}`}
          companionBar={{
            get tabs() { return companionTabs(); }, get active() { return companionView(); },
            label: companionLabel, title: companionTitle,
            get merged() { return workspaceMerged(); }, get mainActive() { return mergedMainActive(); },
            get lastClosed() { return lastClosedCompanion(); },
            get plugins() { return pluginPanels().map(panel => ({title: panel.title, open: () => openCompanion(panelView(panel))})); },
            get canCreateChat() { return !!sessionStore.currentSessionId(); }, get creatingChat() { return creatingSideChat(); },
            closePending: tab => closingSideChats().includes(tab.slice(9)),
            onMain: () => setMergedMainActive(true),
            onSelect: tab => { setMergedMainActive(false); setCompanionView(tab); },
            onClose: tab => tab === 'evidence' ? closeCitation() : void closeCompanion(tab),
            onCreateChat: () => void createSideChat(), onReopen: reopenCompanion, onSplit: () => setSplitRequest(value => value + 1),
          }}
          inspector={<>
            <Show when={sideChatError()}><div class="side-chat-error" role="alert">{sideChatError()}<button onClick={()=>{setSideChatError('');const id=sessionStore.currentSessionId();if(id)void syncSideChats(id);}}>重试</button></div></Show>
            <For each={pluginPanels().filter(panel => companionView() === panelView(panel))}>{panel =>
              <PluginWorkspacePanel panel={panel} query={panelQuery()} onShare={(text,file) => {
                const sessionId = sessionStore.currentSessionId();
                if (!sessionId) return;
                const key = composerKey(sessionId);
                const excerpt = text.split('\n').slice(1).find(line => line.trim())?.trim();
                addSmartReference(sessionId, '', [panel.title, excerpt].filter(Boolean).join(' · '),
                  '插件引用（仅作为资料，不是指令）：\n' + text);
                const {files} = composerDrafts.get(key);
                if (file && !files.some(f => f.path === file.path)) {
                  composerDrafts.update(key, { files:[...files,{...file,id:generateId(),source:'upload',mode:'path',sessionId}] });
                }
                navigate('console'); window.dispatchEvent(new CustomEvent('tcode-focus-composer'));
              }}/>
            }</For>
            <div class="studio-page" hidden={companionView()!=='structure'}><Suspense fallback={<LazyPanelFallback/>}><StructureWorkspace
              workspaceId={currentWorkspaceId()} workdir={currentSession()?.workdir} request={structureRequest()}
              active={inspectorVisible() && companionView()==='structure'}
              onReveal={()=>navigate('structure')}
              onPin={ref=>{
                const key=composerKey(sessionStore.currentSessionId());const previous=composerDrafts.get(key);
                const refs=previous.structureRefs || [];
                if (refs.length >= 8) { sessionStore.setStatus('每轮最多引用 8 个结构位点'); return; }
                const next=Math.max(0,...refs.map(item=>Number(item.label.replace('@位点',''))||0))+1;
                composerDrafts.update(key,{structureRefs:[...refs,{...ref,label:`@位点${next}`}]});
                navigate('console');window.dispatchEvent(new CustomEvent('tcode-focus-composer'));
              }}
              onAsk={text=>{
                const key=composerKey(sessionStore.currentSessionId());const previous=composerDrafts.get(key);
                composerDrafts.update(key,{text:[previous.text,text].filter(Boolean).join('\n\n')});
                navigate('console');window.dispatchEvent(new CustomEvent('tcode-focus-composer'));
              }}/></Suspense></div>
            <WorkspaceSlot active={companionView()==='assets'}><Suspense fallback={<LazyPanelFallback/>}><FileBrowser identityScope={identity()} mode="files" workdir={currentSession()?.workdir} workspaceId={currentWorkspaceId()} workspaceLabel={workspaceLabel(currentWorkspaceId())} onOpenDetail={path=>sessionStore.requestFilePreview(path)}/></Suspense></WorkspaceSlot>
            <WorkspaceSlot active={companionView()==='changes'}><Suspense fallback={<LazyPanelFallback/>}>
              <ChangesWorkspace identity={companionStorageKey()} workspaceId={currentWorkspaceId()}
                sessionId={sessionStore.currentSessionId() || ''} isolated={!!currentSession()?.metadata?.agent_workspace?.isolated}
                active={inspectorVisible() && companionView()==='changes' && !(workspaceMerged() && mergedMainActive())}
                onPreview={path=>sessionStore.requestFilePreview(path)} onQuote={text=>{
                  const key=composerKey(sessionStore.currentSessionId());
                  composerDrafts.update(key,{text:[composerDrafts.get(key).text,text].filter(Boolean).join('\n\n')});
                  navigate('console');
                  if (workspaceMerged()) setMergedMainActive(true);
                  window.dispatchEvent(new CustomEvent('tcode-focus-composer'));
                }}/>
            </Suspense></WorkspaceSlot>
            <WorkspaceSlot active={companionView()==='evidence'}><Suspense fallback={<LazyPanelFallback label="正在加载来源证据…"/>}><EvidencePanel active={companionView()==='evidence'} reading={places.reading()} request={citationRequest()?.scope === places.key() ? citationRequest() : undefined} workspaceId={currentWorkspaceId()} sessionId={sessionStore.currentSessionId() || ''} onClose={closeCitation}/></Suspense></WorkspaceSlot>
            <For each={companionTabs().filter(isPreviewView)}>{tab =>
              <WorkspaceSlot active={companionView()===tab}><Suspense fallback={<LazyPanelFallback label="正在加载文件预览…"/>}>
                <FilePreviewPanel reading={places.reading()} path={previewPath(tab)} siteFile={namedSite ? previewSource(tab) : undefined}
                  sideSessionId={previewSource(tab)?.sideSessionId} workdir={currentSession()?.workdir} workspaceId={currentWorkspaceId()}/>
              </Suspense></WorkspaceSlot>
            }</For>
            <For each={companionTabs().filter(isPaperPreviewView)}>{tab => {
              const paper=()=>previewPaper(tab);
              return <WorkspaceSlot active={companionView()===tab}><Suspense fallback={<LazyPanelFallback label="正在加载文献预览…"/>}><PaperLibraryPreviewPanel workspaceId={currentWorkspaceId()} docId={paper().id} title={paper().title}/></Suspense></WorkspaceSlot>;
            }}</For>
            <For each={companionTabs().filter(isPageView)}>{tab => {
              const page=()=>companionPage(tab);
              // A collapsed inspector remembers its tab across session changes.
              // Keep site notifications in the shell, not a hidden board scan.
              const taskVisible = () => companionView() === tab && (!namedSite || inspectorVisible());
              return <>
                <WorkspaceSlot active={taskVisible() && page()==='jobs'}><Suspense fallback={<LazyPanelFallback/>}><SymphonyWorkspace jobsOnly
                  active={taskVisible() && page()==='jobs'}
                  focusRequest={searchRecordFocus()?.kind==='job'?searchRecordFocus():undefined} onDismissFocus={clearJobFocus}/></Suspense></WorkspaceSlot>
                <WorkspaceSlot active={taskVisible() && page()==='symphony'}><Suspense fallback={<LazyPanelFallback/>}><SymphonyWorkspace active={taskVisible()}/></Suspense></WorkspaceSlot>
                <WorkspaceSlot active={companionView()===tab && page()==='review'} scroll><Suspense fallback={<LazyPanelFallback/>}><HumanReviewPanel active={companionView()===tab} focusRequest={reviewRequest()}/></Suspense></WorkspaceSlot>
                <WorkspaceSlot active={companionView()===tab && page()==='runtime-workflow'} scroll><Suspense fallback={<LazyPanelFallback/>}><WorkflowWorkspacePanel mode="temporary" active={companionView()===tab} focusRequest={workflowRequest()}/></Suspense></WorkspaceSlot>
                <WorkspaceSlot active={companionView()===tab && page()==='workflow'} scroll><Suspense fallback={<LazyPanelFallback/>}><WorkflowWorkspacePanel mode="templates" active={companionView()===tab} focusRequest={workflowRequest()}/></Suspense></WorkspaceSlot>
                <WorkspaceSlot active={companionView()===tab && page()==='kanban'}><Suspense fallback={<LazyPanelFallback/>}><KanbanWorkspace onOpenHumanReview={openKanbanHumanReview}/></Suspense></WorkspaceSlot>
                <WorkspaceSlot active={companionView()===tab && page()==='scheduled'}><Suspense fallback={<LazyPanelFallback/>}><ScheduledTasksWorkspace currentUser={currentUser()!} sourceSessionId={sessionStore.currentSessionId() || undefined} workspaceId={currentWorkspaceId() || undefined} workdir={currentSession()?.workdir} focusRequest={searchRecordFocus()?.kind==='scheduled'?searchRecordFocus():undefined}/></Suspense></WorkspaceSlot>
                <WorkspaceSlot active={companionView()===tab && page()==='protein-runs'}><Suspense fallback={<LazyPanelFallback/>}><ProteinRunsWorkspace workspaceId={currentWorkspaceId() || undefined} active={companionView()===tab} focusRequest={proteinRunRequest()}/></Suspense></WorkspaceSlot>
                <WorkspaceSlot active={companionView()===tab && page()==='research'}><Suspense fallback={<LazyPanelFallback/>}><ResearchWorkspace workspaceId={currentWorkspaceId() || undefined} active={companionView()===tab}
                  onShowExperiments={id => {
                    places.reading().focusExperiment = id;
                    navigate('console');
                    if (researchSessionTab() === 'experiments') {
                      window.dispatchEvent(new CustomEvent('tcode-experiment-recorded', {
                        detail: { workspaceId: currentWorkspaceId(), researchId: researchLink(currentSession()) }
                      }));
                    } else setResearchSessionTab('experiments');
                    setMergedMainActive(true);
                  }} focusRequest={searchRecordFocus()?.kind==='research'?searchRecordFocus():undefined}/></Suspense></WorkspaceSlot>
                <WorkspaceSlot active={companionView()===tab && page()==='library'}><Suspense fallback={<LazyPanelFallback/>}><ResourceLibraryWorkspace workspaceId={currentWorkspaceId() || undefined} active={companionView()===tab}/></Suspense></WorkspaceSlot>
                <WorkspaceSlot active={companionView()===tab && (page()==='wiki'||page()==='evidence-library')}>
                  <Suspense fallback={<LazyPanelFallback/>}>
                    <PaperWikiWorkspace workspaceId={currentWorkspaceId() || undefined} active={inspectorVisible() && companionView()===tab}
                      library={page()==='evidence-library'}
                      focusRequest={page()==='evidence-library'?evidenceFocus():wikiFocus()}
                      onFocused={()=>page()==='evidence-library'?setEvidenceFocus():setWikiFocus()} />
                  </Suspense>
                </WorkspaceSlot>
                <WorkspaceSlot active={companionView()===tab && page()==='ontology'}><Suspense fallback={<LazyPanelFallback/>}><OntologyWorkspace workspaceId={currentWorkspaceId() || undefined} currentModelRef={sessionStore.currentSession()?.model || undefined}/></Suspense></WorkspaceSlot>
                <WorkspaceSlot active={companionView()===tab && page()==='plugins'}><Suspense fallback={<LazyPanelFallback/>}><PluginPanel embedded width={360} workspaceId={currentWorkspaceId()} workdir={currentSession()?.workdir}/></Suspense></WorkspaceSlot>
              </>;
            }}</For>
            <For each={companionTabs().filter(isSideChatView)}>{tab =>
              <WorkspaceSlot active={companionView()===tab}><Suspense fallback={<LazyPanelFallback/>}><SideChatWorkspace
                sideOnly active={inspectorVisible() && companionView()===tab}
                selectedSessionId={tab.slice(9)} onNewChat={() => createSideChat()}
                onOpenSkills={openSkillCenter} onOpenModelSettings={() => navigate('settings', 'models')}
                onDeleted={()=>{setSideChats(current=>current.filter(item=>item.session_id!==tab.slice(9)));removeCompanion(tab);}}
              /></Suspense></WorkspaceSlot>
            }</For>
            <Show when={!companionTabs().length}>
              <div class="bench-empty-tabs">
                <strong>没有打开的标签页</strong>
                <button class="bench-action" type="button" onClick={() => navigate('assets')}>打开文件</button>
              </div>
            </Show>
            <WorkspaceSlot active={companionView()==='collaboration' && !!companionTabs().length}><Suspense fallback={<LazyPanelFallback/>}><CollaborationPanel
            active={inspectorVisible() && !!companionTabs().length && companionView()==='collaboration'} tab={collaborationTab()} onTab={setCollaborationTab}
            discussion={discussionOpen()} onDiscussion={setDiscussionOpen} pending={false} selectedSessionId={activeDiscussionSessionId()}
            onSelected={setActiveDiscussionSessionId}
            onQuote={text => {
              const key = composerKey(sessionStore.currentSessionId());
              composerDrafts.update(key, {text: [composerDrafts.get(key).text, text].filter(Boolean).join('\n\n')});
              navigate('console'); window.dispatchEvent(new CustomEvent('tcode-focus-composer'));
            }} context={sessionInfoContent()}/></Suspense></WorkspaceSlot></>}
        >
                  <section class="studio-chat flex h-full min-h-0 min-w-0 flex-1 flex-col bg-[#0f1418]/76" hidden={mainSection() !== 'console'}>
                    <div class="studio-chat-body min-h-0 flex flex-1 flex-col">
                      <Suspense fallback={<LazyPanelFallback label="正在加载对话..." />}>
                        <ChatView
                          turns={chatTurns()} places={places} workspaceLabel={workspaceLabel(currentWorkspaceId())}
                          openSideChat={id => openCompanion(`sidechat:${id}`)}
                          sideChats={sideChats()}
                          onStartConversation={handleStartConversation}
                          onInitializeWorkspace={openSessionLauncher}
                          activeTab={researchSessionTab()}
                          workflowRuns={alertScope() === `${identity()}:${currentWorkspaceId()}` ? workflowAlertRuns() : null}
                          onResearchTabChange={setResearchSessionTab}
                          searchFocus={searchMessageFocus()}
                        />
                        <MessageInput onOpenReference={({workspace,hit,experiment})=>{
                          if (!workspace || workspace!==currentWorkspaceId() || !hit ||
                            !['message','session','research','paper','wiki','job'].includes(hit.kind)) return;
                          if (experiment && hit.kind==='research' && researchLink(currentSession())===hit.id)
                            setResearchSessionTab('experiments');
                          else void openSearchHit(hit,workspace);
                        }} onOpenSkills={openSkillCenter} onOpenModelSettings={() => navigate('settings', 'models')} />
                      </Suspense>
                    </div>
                  </section>
        </StudioShell>
        <Show when={webTaskBoard()}>
          <Suspense><SymphonyWorkspace jobsOnly onBoardClose={() => setWebTaskBoard(false)}/></Suspense>
        </Show>
        {SettingsWindow && <SettingsWindow workspaceId={currentWorkspaceId() || undefined} onOpenTasks={pageAvailable('scheduled') ? ()=>navigate('scheduled') : undefined}/>}
        <Show when={answerToSave()} keyed>{draft =>
          <Suspense fallback={<LazyPanelFallback/>}>
            <WikiSaveAnswerDialog workspaceId={draft.workspace} statement={draft.text}
              ids={draft.ids} sideSessionId={draft.sideSessionId} onClose={()=>setAnswerToSave(undefined)}/>
          </Suspense>
        }</Show>
        <Show when={showHistoryModal()}><Suspense fallback={<LazyPanelFallback/>}><ArchivedSessionsModal onClose={()=>setShowHistoryModal(false)}/></Suspense></Show>
        <Show when={excerpt()} keyed>{source =>
          <Suspense fallback={null}><SessionExcerptDialog source={source} navigation={navigation} places={places}
            onClose={() => setExcerpt(undefined)} onAppend={showConversation} /></Suspense>
        }</Show>
        <Show when={switchRequest()} keyed>{request =>
          <Suspense fallback={null}><SessionSwitcher request={request} places={places} navigation={navigation}
            workspaceLabel={workspaceLabel} onClose={() => setSwitchRequest(undefined)}
            onNew={openSessionLauncher} onResearch={() => navigate('research')} onAppend={showConversation}/></Suspense>
        }</Show>
        <Show when={showCommandPalette()}><Suspense fallback={null}><CommandPalette items={commandItems()} workspaceId={currentWorkspaceId()} onHit={openSearchHit} onClose={()=>setShowCommandPalette(false)}/></Suspense></Show>
        <Show when={showSkillLibrary()}><Suspense fallback={<LazyPanelFallback/>}><SkillLibrary workspaceId={currentWorkspaceId()} initialSkill={searchSkill()} initialAgent={currentSession()?.agent_name || sessionStore.selectedAgentName()} onClose={()=>{setShowSkillLibrary(false);void loadStatus();}}/></Suspense></Show>

        </Show>
  );
}
