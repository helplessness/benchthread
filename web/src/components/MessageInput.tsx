import { MAX_STATION_ATTACHMENTS, mixedAttachmentSelection, sameSiteObject, siteFileLabel } from '../api/computeFiles';
import RunningActions from './composer/RunningActions';
import GuidanceLabel from './GuidanceLabel';
import { StudioGlyph } from './StudioGlyph';
import { usePhoneLayout } from '../mobile/browserLayout';
import { stopReply } from '../api/chat';
import { ContextMeter } from './ContextCompaction';
import { contextUsage } from '../utils/contextCompaction';
import { namedSite, siteUser, externalIdentity, cloudWorkspace } from '../siteSession';
import { switchingSession } from './sessionSources';
import { createSiteDraft } from './composer/SiteDraft';
import LocalDrafts, { DraftBoxButton } from './composer/LocalDrafts';
import { desktopPrincipal, openSessionEditor, type TextReservation } from '../stores/desktopDraft';
import {confirmAction} from './FeedbackDialog';
import { createGuidanceQueue } from './composer/createGuidanceQueue';
import { recordModelSwitch, confirmModelSwitch } from '../utils/modelSwitchNotice';
import { recentSessions } from './composer/contextMentions';
import QueueEditor from './composer/QueueEditor';
import { researchLink } from '../utils/sessionPlaces';
import { selectedPackLabel } from '../utils/researchPackUi';
import { checkFeedback, feedbackHint, isFindingFeedback } from './composer/findingFeedback';
import { desktopDraftText } from './composer/findingDraft';
import { createFileMentions } from './composer/createFileMentions';
import {
  buildFileRefs as buildMessageFileRefs,
  buildFinalMessage as buildMessagePayload,
  isImageAttachment,
} from './composer/messagePayload';
import { createSiteModels, SitePanel, managedModel, sideApproval, siteAttachmentError } from './composer/SiteInference';
import ExecutionSettings from './composer/ExecutionSettings';
import type { SubmitGoal } from '../api/goalMode';
import GoalModePanel from './GoalModePanel';
import HarnessSwitchNotice from './HarnessSwitchNotice';
import { createComposerLayout } from './composer/createComposerLayout';
import { createComposerPrediction, latestAssistantReply, useComposerPredictionsEnabled } from './composer/createComposerPrediction';
import { ComposerAttachmentButton, ComposerInputCard, ComposerSendButton, ComposerTextArea } from './composer/ComposerInput';
import InteractionPanel from './composer/InteractionPanel';
import { isBoundModel, modelDisplayLabel, nativeModelTurnBlock, resolveActiveModel } from './composer/modelSelection';
import type { ModelOption } from '../api/catalog';
import { navigateInputHistory, type InputHistoryState } from './composer/inputHistory';
import SlashCommandMenu from './composer/SlashCommandMenu';
import { builtinCommands, filterCommands, findCommandTrigger, parseBuiltinCommand, skillCommandItems, type CommandItem } from './composer/slashCommands';
import { compactSession, getSkillCatalog, type SkillCatalogItem } from '../api/client';
import { createSignal, createUniqueId, Show, For, Index, onMount, createEffect, onCleanup, createMemo, on, untrack } from 'solid-js';
import LocalJobBar from './composer/LocalJobBar';
import { sendMessage, hasActiveChatSocket, isDesktopPermissionPending, cancelMessage, getAgents, getModels, getChatRuntimes, selectModel, getPluginCommands, pluginPanelQuery, bootstrapSession, guideRunningSession, askSideQuestion, chatWithSubagent, getTeamCatalog, type ChatRuntimeOption, type PluginCommand } from '../api/client';
import { sessionWorkspaceId } from '../utils/sessionRuntimeNotices';
import { getHarnessState, HarnessSwitchApiError, switchHarness, type HarnessStateProjection } from '../api/harness';
import { sessionStore } from '../stores/session';
import { composerDrafts, composerKey, composerIdentity, type AttachedFile, type ComposerDraft, type StagedGuidance, type StructureRef } from '../stores/composer';
import FileUpload, { uploadChatFile, type UploadedFile } from './FileUpload';
import SketchPanel from './SketchPanel';
import ChatImages, { hasThumbnail } from './ChatImages';
import { generateId } from '../utils/id';
import { verifyExcerpt } from '../api/sessionExcerpt';
import { findFileMentionTrigger, removeFileMentionTrigger } from '../utils/fileMentions';
import {
  hydrateTeamCatalog,
  isFixedTeamBootstrapAgent,
  usesFixedScheduler,
} from '../utils/teamRegistry';
import { useClientPlatform } from '../clientPlatform';
import { boundPause } from '../desktop-app/subscriptionSnapshot';
import SubscriptionUsage from '../desktop-app/SubscriptionUsage';
import type { DesktopPermissionMode } from '../desktop-app/bridge';

const permissionDescriptions: Record<DesktopPermissionMode, string> = {
  ask: '在工作区内工作，需要更广访问时请你批准。',
  review: '在工作区内工作，需要更广访问时交给独立审查。',
  full: '允许访问本机文件和网络，执行本机命令无需逐次批准。',
};
const permissionLabels: Record<DesktopPermissionMode, string> = {
  ask: '请求批准', review: '代我审批', full: '完全访问',
};

type WikiChatPage = {
  page_id: string;
  source_id?: string;
  title: string;
  page_type?: string;
  status?: string;
  revision?: number;
  access?: 'owner' | 'shared_read_only' | string;
};

// A side pane keeps the same editor, menus, command parser, permission and
// attachment controls. Only session ownership and dispatch differ. A missing
// child id is never resolved against the current main conversation.
export type SideComposer = {
  id: () => string;
  active: () => boolean;
  workspace: () => string | undefined;
  draftKey: () => string;
  agentName: () => string;
  running: () => boolean;
  messages: typeof sessionStore.messages;
  currentModel: () => string;
  availableModels: () => ModelOption[];
  siteModels: ReturnType<typeof createSiteModels>;
  editor: () => ReturnType<typeof openSessionEditor> | undefined;
  pending: () => string[];
  bindPrediction: (controller?: ReturnType<typeof createComposerPrediction>) => void;
  waiting: () => boolean;
  onUploading: (value: boolean) => void;
  newChat?: () => Promise<void>;
  effort: typeof sessionStore.selectedReasoningEffort;
  changeEffort: (value: 'minimal' | 'low' | 'medium' | 'high') => void;
  changeModel: (value: string) => Promise<void>;
  attachmentProblem: () => string | undefined;
  blocked: () => boolean;
  stopping: () => boolean;
  sending: () => boolean;
  send: () => Promise<void>;
  stop: () => Promise<void>;
};

export default function MessageInput(props: { onOpenReference?:(target:NonNullable<AttachedFile['referenceTarget']>)=>void; side?: SideComposer; onOpenSkills?: () => void; onOpenModelSettings?: () => void } = {}) {
  const side = props.side;
  const sessionIdForInput = side?.id ?? sessionStore.currentSessionId;
  const sessionForInput = () => side ? undefined : sessionStore.currentSession();
  const agentNameForInput = side?.agentName ?? sessionStore.selectedAgentName;
  const messagesForInput = side?.messages ?? sessionStore.messages;
  const running = side?.running ?? sessionStore.isRunning;
  const platform = useClientPlatform();
  const desktop = platform.surface === 'desktop';
  const { phone: isPhoneWeb, offline: phoneOffline } = usePhoneLayout();
  const turnReason = () => phoneOffline() ? '网络恢复后，请手动发送' :
    namedSite && !activeTurn() ? '等待当前回合就绪' : undefined;
  const canManageModels = () => !namedSite || !!siteUser()?.site_admin;
  const [goalMode, setGoalMode] = createSignal(false);
  const [guidingExistingGoal, setGuidingExistingGoal] = createSignal(false);
  const [goalStatus, setGoalStatus] = createSignal('');
  let submitGoalMessage: SubmitGoal | undefined;
  const [goalControlMount, setGoalControlMount] = createSignal<HTMLDivElement>();
  const [desktopPermissionMode, setDesktopPermissionMode] = createSignal<DesktopPermissionMode>();
  const [permissionModeLoading, setPermissionModeLoading] = createSignal(false);
  const [permissionModeError, setPermissionModeError] = createSignal('');
  const [permissionRefresh, setPermissionRefresh] = createSignal(0);
  const permissionBridge = desktop ? window.tcodeDesktop?.chatPermissions : undefined;
  const pendingPermissionWrites = new Set<string>();
  const permissionPending = () => isDesktopPermissionPending(sessionIdForInput() || '', currentHarnessState().runtime_id);
  const activeDesktopPermissionMode = () => running()
    ? sessionStore.getSessionRuntimeState(sessionIdForInput() || '').activeDesktopPermissionMode
    : null;
  const applyPermissionMode = (sessionId: string, result: {mode: DesktopPermissionMode; active_mode: DesktopPermissionMode | null}) => {
    setDesktopPermissionMode(result.mode);
    const state = untrack(() => sessionStore.getSessionRuntimeState(sessionId));
    sessionStore.setSessionDesktopApprovalStatus(sessionId, state.permissionReview ?? null, result.active_mode);
    sessionStore.setDesktopPermissionReady(sessionId, true);
  };
  createEffect(() => {
    const sessionId = sessionIdForInput();
    composerIdentity();
    permissionRefresh();
    setDesktopPermissionMode(undefined);
    setPermissionModeError('');
    setPermissionModeLoading(false);
    if (!permissionBridge || !sessionId) return;
    sessionStore.setDesktopPermissionReady(sessionId, false);
    if (pendingPermissionWrites.has(composerKey(sessionId))) return;
    setPermissionModeLoading(true);
    let active = true;
    onCleanup(() => { active = false; });
    void permissionBridge(sessionId).then(result => {
      if (active) applyPermissionMode(sessionId, result);
    }).catch(() => {
      if (active) setPermissionModeError('读取权限失败');
    }).finally(() => {
      if (active) setPermissionModeLoading(false);
    });
  });
  const updateDesktopPermissionMode = async (mode: DesktopPermissionMode) => {
    const sessionId = sessionIdForInput();
    const identity = composerIdentity();
    if (!permissionBridge || !sessionId) return;
    const key = composerKey(sessionId);
    if (pendingPermissionWrites.has(key)) return;
    pendingPermissionWrites.add(key);
    sessionStore.setDesktopPermissionReady(sessionId, false);
    setPermissionModeError('');
    try {
      const result = await permissionBridge(sessionId, mode);
      if (composerIdentity() === identity && sessionIdForInput() === sessionId) applyPermissionMode(sessionId, result);
    } catch (error) {
      if (composerIdentity() === identity && sessionIdForInput() === sessionId) {
        setDesktopPermissionMode(undefined);
        setPermissionModeError('权限更新未获确认，请重新读取');
      }
    } finally {
      pendingPermissionWrites.delete(key);
    }
  };
  const draftKey = side?.draftKey ?? (() => composerKey(sessionIdForInput()));
  const input = () => composerDrafts.get(draftKey()).text;
  const setInput = (next: string | ((previous: string) => string)) => {
    const text = typeof next === 'function' ? next(input()) : next;
    composerDrafts.update(draftKey(), { text });
    return text;
  };
  const [activeWikiPage, setActiveWikiPage] = createSignal<WikiChatPage | null>(null);
  const [pluginCommands, setPluginCommands] = createSignal<PluginCommand[]>([]);
  const [highlightedCommandIndex, setHighlightedCommandIndex] = createSignal(0);
  const [isCommandMenuOpen, setIsCommandMenuOpen] = createSignal(false);
  const [commandView, setCommandView] = createSignal<'commands' | 'models' | 'skills' | 'help'>('commands');
  const [commandQuery, setCommandQuery] = createSignal('');
  const [commandFeedback, setCommandFeedback] = createSignal('');
  const pendingReplyHint = '上一条回复还没结束，输入内容已保留。';
  createEffect(on(running, busy => {
    if (!busy && commandFeedback() === pendingReplyHint) setCommandFeedback('');
  }));
  const [commandBusy, setCommandBusy] = createSignal(false);
  const contextRuntime = () => sessionStore.getSessionRuntimeState(sessionIdForInput() || '');
  const usage = () => contextUsage(sessionForInput()?.metadata?.context_usage);
  const compactPending = () => (contextRuntime().contextPhase || usage()?.phase) === 'manual';
  const compressionBlock = () => {
    if (side) return '旁支会话暂不支持手动压缩';
    if (!sessionIdForInput()) return '请先创建会话';
    if (selectedRuntimeId() !== 'tcode-native') return '当前运行环境不支持手动压缩';
    if (sessionForInput()?.metadata?.scheduled_task_session) return '定时任务每次检查使用独立上下文';
    if (siteModels.selected() || siteModels.blocked()) return '请先切回「我的模型」';
    if (compactPending()) return '正在压缩上下文';
    if (running() || contextRuntime().contextPhase) return '任务结束后可手动压缩';
    if (modelChangePending() || agentChangePending() || runtimeChangePending() || switchingSession()) return '请等待切换完成';
    if (modelTurnBlock() === 'subscription') return boundPause(activeModel()) + '，请核对订阅。';
    if (modelTurnBlock()) return modelsLoading() ? '正在确认可用模型…' : '请先选择可用的模型';
    if (!messagesForInput().length) return '有对话内容后可手动压缩';
  };
  const compactCurrent = async () => {
    const id = sessionIdForInput();
    const reason = compressionBlock();
    if (!id || reason) { setCommandFeedback(reason || '请先创建会话'); return; }
    const identity = composerIdentity();
    sessionStore.setContextNotice(id);
    sessionStore.setContextPhase(id, 'manual');
    setCommandFeedback('');
    closeCommandMenu();
    try {
      const result = await compactSession(id);
      if (composerIdentity() !== identity) return;
      sessionStore.updateContext(id, result);
      if (result.status === 'skipped') sessionStore.setContextNotice(id, {
        kind: 'skip', text: '当前没有可进一步压缩的内容，聊天记录未改动。',
      });
    } catch (error) {
      if (composerIdentity() === identity) sessionStore.setContextNotice(id, {
        kind: 'failure', text: error instanceof Error ? error.message : '压缩失败，原对话已保留。',
      });
    } finally {
      if (composerIdentity() === identity) sessionStore.setContextPhase(id);
    }
  };
  const [skillCatalog, setSkillCatalog] = createSignal<SkillCatalogItem[]>([]);
  const [skillsLoading, setSkillsLoading] = createSignal(false);
  const [skillsError, setSkillsError] = createSignal('');
  const roundRef = () => composerDrafts.get(draftKey()).roundRef;
  const roundSendHint = '已关联实验运行，请在原生会话中发送目标或等待当前对话结束，或先移除运行引用。';
  const selectedSkills = () => composerDrafts.get(draftKey()).selectedSkills || [];
  const setSelectedSkills = (names: string[]) => composerDrafts.update(draftKey(), { selectedSkills: names });
  const attachedFiles = () => composerDrafts.get(draftKey()).files;
  const visibleFiles = createMemo(() => attachedFiles().filter(file => file.source !== 'smart' && !file.siteRef));
  const thumbnails = createMemo(() => visibleFiles().filter(hasThumbnail));
  const otherFiles = createMemo(() => visibleFiles().filter(file => !hasThumbnail(file)));
  const mixedSelection = createMemo(() => namedSite ? mixedAttachmentSelection(draftKey(), attachedFiles()) : undefined);
  const [reviewedSelection, setReviewedSelection] = createSignal('');
  createEffect(on(() => mixedSelection()?.key, () => setReviewedSelection('')));
  const needsFileReview = () => !!mixedSelection() && mixedSelection()?.key !== reviewedSelection();
  const structureRefs = () => composerDrafts.get(draftKey()).structureRefs || [];
  const setStructureRefs = (refs: StructureRef[]) => composerDrafts.update(draftKey(), { structureRefs: refs });
  const setAttachedFiles = (next: AttachedFile[] | ((previous: AttachedFile[]) => AttachedFile[])) => {
    const files = (typeof next === 'function' ? next(attachedFiles()) : next)
      .map(file => ({ ...file, sessionId: file.sessionId || sessionIdForInput() || undefined }));
    composerDrafts.update(draftKey(), { files });
    return files;
  };
  const pendingSubmissions = new Set<string>();
  const [guidanceSubmittingId, setGuidanceSubmittingId] = createSignal('');
  const [showUpload, setShowUpload] = createSignal(false);
  const [phoneOptions, setPhoneOptions] = createSignal(false);
  const [reviewingFiles, setReviewingFiles] = createSignal(false);
  const uploadPanelId = createUniqueId();
  const [sketchSessionId, setSketchSessionId] = createSignal('');
  const attachSketch = async (file: File) => {
    const sessionId = sketchSessionId();
    const key = composerKey(sessionId);
    const identity = composerIdentity();
    if (!sessionId) throw new Error('请先选择会话');
    const {path, uploadSha256} = await uploadChatFile(file, sessionId);
    if (identity !== composerIdentity() || key !== draftKey() || side && !side.active())
      throw Error('会话已切换，请在原会话重新添加草图。');
    const draft = composerDrafts.get(key);
    composerDrafts.update(key, { files: [...draft.files, { id: generateId(), name: file.name, path, file, uploadSha256, mode: 'path', source: 'upload', sessionId }] });
  };
  let inputHistoryState: InputHistoryState = { index: -1, draft: '' };
  const [askingSideQuestion, setAskingSideQuestion] = createSignal(false);
  const [cancelling, setCancelling] = createSignal(false);
  const [lastSideQuestionResult, setLastSideQuestionResult] = createSignal<{
    sessionId: string;
    displayName: string;
    prompt: string;
    response: string;
  } | null>(null);
  const [agents, setAgents] = createSignal<
    Array<{ name: string; description: string; mode: string }>
  >([]);
  const [localModels, setModels] = createSignal<ModelOption[]>([]);
  const models = side?.availableModels ?? localModels;
  const [modelLoadError, setModelLoadError] = createSignal('');
  const [modelsLoading, setModelsLoading] = createSignal(false);
  const [nativeModelCatalogSession, setNativeModelCatalogSession] = createSignal<string>();
  const [modelChangePending, setModelChangePending] = createSignal(false);
  const [agentChangePending, setAgentChangePending] = createSignal(false);
  const [runtimeOptions, setRuntimeOptions] = createSignal<ChatRuntimeOption[]>([
    {
      runtime_id: 'tcode-native',
      display_name: 'BenchThread',
      available: true,
      enabled: true,
      release: 'stable',
      models: [],
      capabilities: { text: true, images: true, tools: true, resume: true, cancel: true },
      source_type: 'builtin',
      source_name: 'tcode-agent',
      trust_state: 'builtin',
      compatibility_state: 'compatible',
    },
  ]);
  const [selectedRuntimeId, setSelectedRuntimeId] = createSignal('tcode-native');
  const [runtimeLoadError, setRuntimeLoadError] = createSignal('');
  const [runtimeChangePending, setRuntimeChangePending] = createSignal(false);
  const [dismissedHandoffNoticeId, setDismissedHandoffNoticeId] = createSignal('');
  let modelLoadGeneration = 0;
  let agentCatalogLoadGeneration = 0;
  // In a slow station an obsolete catalogue can hold a connection for
  // an entire timeout. Scope cancellation to this composer, never to a
  // model change, file upload, send or another instance of the settings UI.
  let modelRead: AbortController | undefined;
  let skillRead: AbortController | undefined;
  onCleanup(() => {
    modelLoadGeneration++;
    agentCatalogLoadGeneration++;
    modelRead?.abort();
    skillRead?.abort();
  });


  const updateLocalWikiContext = (page: WikiChatPage | null) => {
    setActiveWikiPage(page);
    const sessionId = String(sessionIdForInput() || '').trim();
    if (!sessionId) return;
    sessionStore.setSessions((current) => current.map((session) => (
      session.session_id === sessionId
        ? {
            ...session,
            metadata: {
              ...(session.metadata || {}),
              wiki_context: {
                schema: 'tcode.wiki-chat-context.v1',
                mode: 'sticky',
                page,
              },
            },
          }
        : session
    )));
  };

  const openSideChatWorkspace = (detail: {
    parentSessionId?: string;
    sessionId?: string;
    pending?: boolean;
  }) => {
    if (typeof window === 'undefined') return;
    window.dispatchEvent(new CustomEvent('tcode-open-side-chat', {
      detail,
    }));
  };
  const [selectedModel, setSelectedModel] = createSignal('');
  const currentHarnessState = createMemo<HarnessStateProjection>(() => {
    const harness = sessionForInput()?.metadata?.harness || {};
    return {
      runtime_id: String(harness.runtime_id || 'tcode-native').trim() || 'tcode-native',
      model_id: String(harness.model_id || sessionForInput()?.model || '').trim(),
      models: harness.models && typeof harness.models === 'object' ? harness.models : {},
      switch_version: Number(harness.switch_version || 0),
      pending_handoff_id: String(harness.pending_handoff_id || '').trim(),
      handoff_notice_pending: Boolean(harness.handoff_notice_pending),
      summary_status: String(harness.summary_status || '') as HarnessStateProjection['summary_status'],
      truncated: Boolean(harness.truncated),
      warning_code: String(harness.warning_code || ''),
      previous_runtime_id: String(harness.previous_runtime_id || ''),
    };
  });
  const visibleHarnessNotice = createMemo(() => {
    const state = currentHarnessState();
    return Boolean(
      state.handoff_notice_pending
      && state.pending_handoff_id
      && state.pending_handoff_id !== dismissedHandoffNoticeId()
    );
  });
  // Hide only the live handoff. If it ends without a receipt, the stored
  // draft immediately becomes available for reconciliation again.
  const [sendingChatDrafts, setSendingChatDrafts] = createSignal<string[]>([]);
  const siteModels = side?.siteModels ?? createSiteModels(() => {
    const session = sessionForInput();
    const workspace_id = String(session?.workspace_id || session?.workdir_name || '');
    const webModels = namedSite && externalIdentity()?.external_session && externalIdentity()?.resources;
    if ((desktopPrincipal() || webModels) && workspace_id && session?.session_id && selectedRuntimeId() === 'tcode-native') {
      return { session_id: session.session_id, workspace_id };
    }
  }, () => !namedSite && desktopPermissionMode() === 'full' && !permissionPending());
  let openModelMenu: (() => void) | undefined;
  let openSubscriptionUsage: (() => boolean) | undefined;
  const allModels = createMemo(() => [...models(), ...siteModels.options()]);
  const nativeModelCatalog = () => nativeModelCatalogSession() === (sessionIdForInput() || '')
    ? models() : undefined;
  const activeModel = createMemo(() => {
    if (side) return side.currentModel();
    if (siteModels.selected()) return siteModels.selected()!.ref;
    if (selectedRuntimeId() === 'tcode-native' && nativeModelCatalog()?.length === 0) return '';
    const harnessModel = String(currentHarnessState().model_id || '').trim();
    const sessionModel = String(sessionForInput()?.model || '').trim();
    // selectedModel is updated only after the switch endpoint confirms.  A
    // background session refresh can still carry the prior harness projection,
    // so that stale projection must not roll the confirmed selection back.
    return resolveActiveModel(selectedModel(), harnessModel, sessionModel);
  });
  const modelTurnBlock = () => selectedRuntimeId() === 'tcode-native'
    ? desktop && isBoundModel(activeModel()) && boundPause(activeModel()) ? 'subscription'
      : siteModels.blocked() ? 'site' : side || siteModels.selected() ? ''
      : nativeModelTurnBlock(guidingExistingGoal(), nativeModelCatalog(), activeModel())
    : '';
  // A cloud workspace can have an empty local list while its authorized
  // catalog is still arriving. Keep send gating independent of this message.
  const checkingCatalog = () => modelTurnBlock() === 'empty' && !modelLoadError() &&
    (siteModels.scope() ? !siteModels.loaded() : cloudWorkspace());
  const catalogFailed = () => !!siteModels.scope() && siteModels.catalogState() === 'failed';
  createEffect(() => {
    const raw = sessionForInput()?.metadata?.wiki_context?.page;
    if (!raw || typeof raw !== 'object' || !String(raw.page_id || '').trim()) {
      setActiveWikiPage(null);
      return;
    }
    setActiveWikiPage({
      page_id: String(raw.page_id || '').trim(),
      source_id: String(raw.source_id || '').trim() || undefined,
      title: String(raw.title || 'Wiki 页面').trim(),
      page_type: String(raw.page_type || '').trim() || undefined,
      status: String(raw.status || '').trim() || undefined,
      revision: Number(raw.revision || 0),
      access: String(raw.access || 'owner'),
    });
  });
  const visibleModelOptions = createMemo(() => {
    const availableModels = allModels();
    const currentModel = activeModel();
    if (!currentModel || availableModels.some((item) => item.id === currentModel)) {
      return availableModels;
    }
    return [
      {
        id: currentModel,
        provider_id: '',
        model_id: currentModel,
        name: siteModels.selected() ? siteModels.selected()!.name + ' · ' + siteModels.selected()!.label : currentModel,
      },
      ...availableModels,
    ];
  });
  const [queueSession,setQueueSession] = createSignal('');
  createEffect(()=>{ if (sessionIdForInput() !== queueSession()) setQueueSession(''); });
  const {
    activeGuidanceItems,
    pendingGuidanceGroups,
    latestUnappliedGuidance,
    dismissUnappliedGuidance,
    guidanceStatusLabel,
    guidanceCancellable,
    refreshGuidanceQueue,
    activeTurn,
    replyId,
    handleDeleteGuidance,
    deletingGuidanceIds
  } = createGuidanceQueue(isPhoneWeb, !side, () => !!queueSession());
  let textareaRef: HTMLTextAreaElement | undefined;
  let fileMentionMenu: HTMLDivElement | undefined;
  const {
    composerCollapsed,
    isMinimalComposer,
    isTextareaResizing,
    manualTextareaHeight,
    autoSizeTextarea,
    resetManualTextareaHeight,
    startTextareaResize,
    resizeTextareaBy,
    getTextareaMinHeight,
    getTextareaMaxHeight,
  } = createComposerLayout({
    textarea: () => textareaRef,
  });

  const loadPluginCommandsForSession = async (workdir?: string | null) => {
    const commandData = await getPluginCommands(String(workdir || '').trim() || undefined);
    setPluginCommands(commandData);
    if (commandView() === 'commands') setHighlightedCommandIndex(prev => (commandData.length > 0 ? Math.min(prev, commandData.length - 1) : 0));
  };

  const loadAgentCatalogForSession = async (
    sessionId?: string | null,
    workdirName?: string | null,
    signal?: AbortSignal,
  ) => {
    const generation = ++agentCatalogLoadGeneration;
    const [agentData, teamCatalog] = await Promise.all([
      getAgents(
        String(sessionId || '').trim() || undefined,
        String(workdirName || '').trim() || undefined,
        signal,
      ),
      getTeamCatalog(
        String(sessionId || '').trim() || undefined,
        String(workdirName || '').trim() || undefined,
      ),
    ]);
    if (generation !== agentCatalogLoadGeneration || signal?.aborted) return;
    hydrateTeamCatalog(teamCatalog);

    // /api/agents applies Agent.hidden and already includes visible team aliases.
    // The team catalog also contains hidden teams for history and execution;
    // adding its entries here would bring hidden agents back into the selector.
    const selectableAgents = new Map<string, { name: string; description: string; mode: string }>();
    for (const agent of agentData) {
      const name = String(agent?.name || '').trim();
      if (!name) continue;
      selectableAgents.set(name, {
        name,
        description: String(agent?.description || ''),
        mode: String(agent?.mode || 'primary'),
      });
    }
    setAgents(Array.from(selectableAgents.values()));
  };

  const currentWorkspaceId = () => side ? side.workspace() || '' : String(
    sessionForInput()?.workspace_id ||
    sessionForInput()?.workdir_name ||
    '',
  ).trim();

  const savedResearchAssets = () => sessionForInput()?.metadata?.research_context?.assets;
  const activeResearchAssets = createMemo(() => side ? [] :
    composerDrafts.selectedResearch(draftKey(), currentWorkspaceId(), savedResearchAssets()));
  createEffect(() => {
    if (!side) composerDrafts.syncResearch(draftKey(), currentWorkspaceId(), savedResearchAssets());
  });

  const siteDraft = createSiteDraft(() => ({
    session_id: sessionIdForInput() || '', workspace_id: currentWorkspaceId(),
    generation: sessionForInput()?.metadata?.workspace_generation,
  }), input, setInput);
  const editor = side?.editor ?? createMemo(() => {
    const sid = sessionIdForInput(), workspace = currentWorkspaceId(), key = draftKey();
    if (!desktopPrincipal() || !sid || !workspace) return;
    return untrack(() => {
      const draft = composerDrafts.get(key);
      return openSessionEditor(key, workspace, sid, text => composerDrafts.restoreText(key, text),
        desktopDraftText(draft.text, draft.files.find(isFindingFeedback), workspace, sid));
    });
  });
  const [draftBoxOpen, setDraftBoxOpen] = createSignal(false);
  const [draftCount, setDraftCount] = createSignal(0);
  const draftBoxId = createUniqueId();
  createEffect(on(editor, () => { setDraftBoxOpen(false); setDraftCount(0); }));
  const stagedTickets = new Map<string, TextReservation>();
  const reserve = async (kind: TextReservation['kind'], message: string, requestId: string) => {
    const local = editor(), key = draftKey();
    if (!local) throw Error('尚未确认本机工作区');
    return local.prepare(kind, message, requestId, () =>
      key === draftKey() && local === editor() && buildFinalMessage() === message);
  };

  const {
    category, selectCategory, categories, hasContext,
    fileMentionItems,
    highlightedFileMentionIndex,
    setHighlightedFileMentionIndex,
    isFileMentionMenuOpen,
    fileMentionLoading,
    fileMentionError,
    closeFileMentionMenu,
    refreshFileMentionMenu,
    applyFileMention,
    setFileMentionListRef,
  } = createFileMentions({
    context: () => {
      const target = sessionIdForInput();
      return side || !target || isPhoneWeb() || namedSite ? undefined : {target,research:researchLink(sessionForInput()),
        recent:(query:string) => recentSessions(sessionStore.sessions(), currentWorkspaceId(), target, query)};
    },
    workspaceId: currentWorkspaceId, input, setInput, attachedFiles, setAttachedFiles,
    feedback: setCommandFeedback,
    stageMention: side ? async file => {
      const key = draftKey(), sessionId = side.id();
      if (!sessionId || !file.path || !side.active() || side.blocked()) return;
      // @ explicitly selects one workspace file. A child can never read a
      // project path by falling back from a missing or changed local upload.
      side.onUploading(true);
      try {
        const params = new URLSearchParams({workspace_id:currentWorkspaceId(), path:file.path});
        const response = await fetch('/api/files/download?' + params);
        if (!response.ok || Number(response.headers.get('Content-Length')) > 100 * 1024 * 1024)
          throw Error('文件不可用或过大，请重新选择。');
        const blob = await response.blob();
        if (!side.active() || key !== draftKey()) return;
        const copied = await uploadChatFile(new File([blob], file.name, {type:blob.type}), sessionId);
        if (!side.active() || key !== draftKey()) return;
        return {...file, path:copied.path, file:copied.file, sessionId, uploadSha256:copied.uploadSha256,
          displayPath:file.displayPath || file.path};
      } finally { side.onUploading(false); }
    } : undefined,
    textarea: () => textareaRef, autoSizeTextarea,
    closeCommandMenu: () => setIsCommandMenuOpen(false),
  });

  const buildFileRefs = () => buildMessageFileRefs(attachedFiles());
  const buildFinalMessage = () => buildMessagePayload(
    side && !input().trim() && attachedFiles().length && siteModels.selected() ? '请查看附件。' : input(),
    attachedFiles(), structureRefs());
  createEffect(() => {
    const pending = siteModels.pending();
    if (pending && (buildFinalMessage() !== pending.message || running() ||
        (!side && (!namedSite || cloudWorkspace()) && agentNameForInput() === 'build') !== pending.allowReports)) siteModels.settle();
  });

  const hasExcerpts = () => attachedFiles().some(file => file.excerpt);
  const excerptHint = '跨会话材料只会发给选定的会话。请等待任务结束后在此发送，或先移除引用。';
  const verifyExcerpts = async () => {
    const id = sessionIdForInput(), key = draftKey(), workspace = currentWorkspaceId();
    if (!id || pendingSubmissions.has(key)) return false;
    const message = buildFinalMessage();
    const files = attachedFiles();
    pendingSubmissions.add(key);
    try {
      for (const file of files) {
        if (!file.excerpt) continue;
        const { locator, display_path, start_line, end_line } = file.excerpt;
        if (file.sessionId !== id || locator.workspace_id !== workspace) throw new Error('材料不属于当前会话或工作区，请重新选择。');
        const result = await verifyExcerpt(id, locator, file.content || '');
        if (result.display_path !== display_path || result.start_line !== start_line || result.end_line !== end_line) {
          throw new Error('片段位置已变化，请重新选择。');
        }
      }
      if (key !== draftKey() || workspace !== currentWorkspaceId()) return false;
      if (buildFinalMessage() !== message) throw new Error('草稿在核对期间发生变化，请再次确认发送。');
      setCommandFeedback('');
      return true;
    } catch (error) {
      if (key === draftKey()) setCommandFeedback(error instanceof Error ? error.message : '核对片段失败，请重试。');
      return false;
    } finally {
      pendingSubmissions.delete(key);
    }
  };

  const resetComposer = (reserved = false) => {
    closeFileMentionMenu();
    composerDrafts.update(draftKey(), {roundRef:undefined});
    if (!reserved) setInput('');
    setAttachedFiles([]);
    setStructureRefs([]);
    setShowUpload(false);
    if (textareaRef) {
      textareaRef.style.height = 'auto';
    }
  };

  const stagedGuidanceItems = () => composerDrafts.get(draftKey()).stagedGuidance || [];
  const [composing, setComposing] = createSignal(false);
  const predictionsEnabled = useComposerPredictionsEnabled();
  const latestReply = createMemo(() => latestAssistantReply(messagesForInput()));
  const canShowPrediction = () =>
    Boolean(sessionIdForInput()) && !running()
    && !goalMode() && currentHarnessState().runtime_id === 'tcode-native'
    && !switchingSession() && !runtimeChangePending() && !modelChangePending() && !siteModels.selected()
    && (!desktopPrincipal() || Boolean(editor()?.snapshot()))
    && (side ? side.active() && !side.blocked() && !side.waiting() && !side.currentModel().startsWith('site:')
             : !sessionStore.questionRequest() && !sessionStore.permissionRequest())
    && !input() && !attachedFiles().length && !structureRefs().length && !roundRef()
    && !selectedSkills().length && !stagedGuidanceItems().length
    && !isFileMentionMenuOpen() && !isCommandMenuOpen() && !showUpload() && !composing();
  const prediction = createComposerPrediction(
    draftKey, predictionsEnabled, () => canShowPrediction() ? latestReply()?.id : undefined,
    () => latestReply()?.metadata,
  );
  if (side) {
    side.bindPrediction(prediction);
    onCleanup(() => side.bindPrediction());
  }
  createEffect(() => {
    const sessionId = sessionIdForInput();
    if (!sessionId || running() || (side ? !side.active() || side.sending() : hasActiveChatSocket(sessionId))) return;
    // Reconcile a locally submitted turn completed while the renderer was reloading.
    const reply = latestReply();
    const requestId = reply?.metadata?.native_chat_request_id;
    if (reply && typeof requestId === 'string') {
      untrack(() => prediction.offer(sessionId, reply.id, requestId));
    }
  });

  const handleGuideSubmit = async (
    mode: 'steer' | 'queue' = 'steer',
    staged?: StagedGuidance,
  ) => {
    if (phoneOffline()) return;
    if (mode === 'queue' && permissionPending()) return;
    if ((staged?.files || attachedFiles()).some(isFindingFeedback)) { setCommandFeedback(feedbackHint); return; }
    if (staged ? staged.files.some(file => file.excerpt) : hasExcerpts()) { setCommandFeedback(excerptHint); return; }
    if (!staged && roundRef()) { setCommandFeedback(roundSendHint); return; }
    if (selectedSkills().length) { setCommandFeedback('请等待当前任务完成后发送带 Skill 的任务'); return; }
    const sessionId = sessionIdForInput();
    const key = draftKey();
    const identity = composerIdentity();
    const snapshot: ComposerDraft = staged
      ? { text: staged.text, files: staged.files, structureRefs: staged.structureRefs || [] }
      : { text: input(), files: attachedFiles(), structureRefs: structureRefs() };
    if (snapshot.files.some(file => file.siteRef) || reviewingFiles()) {
      setCommandFeedback('请在当前回复结束后发送本站附件。'); return;
    }
    const finalMessage = buildMessagePayload(snapshot.text, snapshot.files, snapshot.structureRefs || []);
    if (!sessionId || !finalMessage || pendingSubmissions.has(key)) return;
    const targetTurn = namedSite ? staged ? staged.targetTurn : activeTurn() : undefined;
    if (namedSite && (!targetTurn || targetTurn !== activeTurn())) {
      setCommandFeedback('当前回合已变化，请核对后再追加。'); return;
    }
    const local = editor();
    const requestId = local ? staged?.id || generateId() : composerDrafts.guidanceRequest(key, snapshot, mode, generateId());
    let ticket: TextReservation | undefined;
    const fileRefs = buildMessageFileRefs(snapshot.files);
    pendingSubmissions.add(key);
    setGuidanceSubmittingId(staged?.id || requestId);

    try {
      if (desktopPrincipal()) {
        ticket = staged ? stagedTickets.get(requestId) : await reserve('guidance', finalMessage, requestId);
        if (!ticket || !local) throw Error('本机追加指导尚未确认');
        if (!staged) resetComposer(true);
      }
      const resp = await guideRunningSession(finalMessage, {
        target_turn_id: targetTurn,
        ...(ticket ? { draftHeaders: ticket.headers } : {}),
        session_id: sessionId,
        client_request_id: requestId,
        mode,
        interrupt: false,
        cancel_descendants: false,
        descendant_policy: 'preserve',
        file_refs: fileRefs,
      });
      if (ticket && local) {
        await local.settle(ticket);
        stagedTickets.delete(ticket.request_id);
      }
      composerDrafts.guidanceAccepted(key, requestId);
      if (staged) composerDrafts.removeStagedGuidance(key, staged.id);
      else composerDrafts.accepted(key, snapshot);
      if (composerIdentity() !== identity) return;
      const acceptedMode = resp.accepted_mode || mode;
      sessionStore.addMessageForSession(sessionId, {
        id: generateId(),
        role: 'user',
        content: finalMessage,
        metadata: {
          guidance: {
            id: resp.guidance_id,
            ...(acceptedMode === 'queue' && !namedSite ? { optimistic_queue: true } : {}),
            sequence: resp.sequence,
            mode: acceptedMode,
            target_turn_id: resp.target_turn_id,
          },
        },
      });
      sessionStore.setSessionStatus(sessionId,
        acceptedMode === 'queue' ? '已排队，当前轮结束后处理'
          : resp.guidance_status === 'classifying' ? '正在理解追加指导'
          : '已收到指导，等待当前任务接入'
      );
      if (sessionIdForInput() === sessionId) void refreshGuidanceQueue(false);
    } catch (e) {
      console.error('Failed to guide running session:', e);
      const error = `${mode === 'queue' ? '排队' : '追加指导'}失败${e instanceof Error ? '，' + e.message : ''}`;
      if (ticket && !staged) await local?.settle(ticket, 'unsent');
      if (!staged && !desktopPrincipal()) composerDrafts.update(key, { failed: { ...snapshot, id: requestId, error } });
      if (composerIdentity() === identity) sessionStore.setSessionStatus(sessionId, error);
    } finally {
      pendingSubmissions.delete(key);
      setGuidanceSubmittingId(current => current === (staged?.id || requestId) ? '' : current);
    }
  };

  const stageRunningGuidance = async () => {
    if (attachedFiles().some(file => file.siteRef) || reviewingFiles()) {
      setCommandFeedback('请在当前回复结束后发送本站附件。'); return;
    }
    if (attachedFiles().some(isFindingFeedback)) { setCommandFeedback(feedbackHint); return; }
    if (hasExcerpts()) { setCommandFeedback(excerptHint); return; }
    if (roundRef()) { setCommandFeedback(roundSendHint); return; }
    const finalMessage = buildFinalMessage();
    if (!finalMessage) return;
    if (attachedFiles().some(isImageAttachment)) {
      sessionStore.setStatus('运行中的追加指导暂不接收图片；请等待当前轮结束后再发送。');
      return;
    }
    const key = draftKey();
    const snapshot = { text: input(), files: attachedFiles(), structureRefs: structureRefs() };
    const id = generateId();
    if (desktopPrincipal()) {
      try { stagedTickets.set(id, await reserve('guidance', finalMessage, id)); }
      catch (err) { setCommandFeedback(String(err)); return; }
    }
    if (namedSite && !activeTurn()) { setCommandFeedback('当前回合尚未就绪，文字已保留。'); return; }
    composerDrafts.stageGuidance(key, snapshot, 'steer', id, namedSite ? activeTurn() : undefined);
    closeFileMentionMenu();
    setShowUpload(false);
    if (textareaRef) textareaRef.style.height = 'auto';
    sessionStore.setStatus('指导已暂存，尚未发送。点击“追加”才会交给当前任务。');
  };

  const resolveSideQuestionAgentName = () => {
    const currentAgentName = sessionForInput()?.agent_name || agentNameForInput();
    if (
      currentAgentName &&
      currentAgentName !== 'manager' &&
      !isFixedTeamBootstrapAgent(currentAgentName)
    ) {
      return currentAgentName;
    }
    return 'general';
  };

  const handleSideQuestionSubmit = async () => {
    if (phoneOffline()) return;
    if (namedSite) { setCommandFeedback("本站暂未开放侧聊。"); return; }
    if (attachedFiles().some(isFindingFeedback)) { setCommandFeedback(feedbackHint); return; }
    if (hasExcerpts()) { setCommandFeedback(excerptHint); return; }
    if (roundRef()) { setCommandFeedback(roundSendHint); return; }
    if (selectedSkills().length) { setCommandFeedback('已选 Skill 的任务请使用当前会话的发送按钮'); return; }
    const parentSessionId = sessionIdForInput();
    const finalMessage = buildFinalMessage();
    if (!parentSessionId || !finalMessage || askingSideQuestion()) return;
    const fileRefs = buildFileRefs();

    const sideAgentName = resolveSideQuestionAgentName();
    const expected = siteModels.selected()?.ref || '';
    const workspace = siteModels.scope()?.workspace_id;
    if (expected && (!managedModel(siteModels.selected()) || attachedFiles().length || structureRefs().length)) {
      setCommandFeedback(managedModel(siteModels.selected())
        ? '主会话的附件会留在这里，请在旁支输入框中添加需要的文件或图片。'
        : '当前站点不支持独立旁支。');
      return;
    }
    const key = draftKey();
    const identity = composerIdentity();
    const snapshot = { text: input(), files: attachedFiles(), structureRefs: structureRefs() };
    const local = editor();
    let ticket: TextReservation | undefined;
    setAskingSideQuestion(true);
    openSideChatWorkspace({
      parentSessionId,
      pending: true,
    });

    try {
      if (desktopPrincipal()) {
        ticket = await reserve('side', finalMessage, generateId());
        resetComposer(true);
      }
      const resp = await askSideQuestion(parentSessionId, finalMessage, sideAgentName, {
        file_refs: fileRefs,
        createOnly: true,
      });
      if (!resp) {
        throw new Error('旁路问题没有返回结果');
      }
      if (composerIdentity() !== identity) return;
      if (sessionIdForInput() === parentSessionId) openSideChatWorkspace({parentSessionId,sessionId:resp.session_id});
      const approval = ticket && workspace ? await sideApproval(
        { workspace_id: workspace, session_id: resp.session_id }, finalMessage, ticket.request_id, expected) : undefined;
      await chatWithSubagent(parentSessionId,resp.session_id,finalMessage,{integrateToParent:false,background:true,...approval,
        ...(ticket ? { requestId:ticket.request_id, draftHeaders:ticket.headers } : {})});
      if (ticket && local) void local.confirmSide(ticket);
      composerDrafts.accepted(key, snapshot);
      if (composerIdentity() !== identity) return;

      sessionStore.refreshSubagents();
      if (sessionIdForInput() === parentSessionId) setCommandFeedback('已发送到侧边聊天，不改变主任务');
      if (sessionIdForInput() === parentSessionId) openSideChatWorkspace({
        parentSessionId,
        sessionId: resp.session_id,
      });
    } catch (e) {
      console.error('Failed to ask side question:', e);
      const error = e instanceof Error ? `旁路提问失败: ${e.message}` : '旁路提问失败';
      if (ticket) await local?.settle(ticket, 'unsent');
      if (!desktopPrincipal()) composerDrafts.update(key, { failed: { ...snapshot, id: generateId(), error } });
      else if (key === draftKey()) setCommandFeedback(error);
    } finally {
      setAskingSideQuestion(false);
    }
  };

  const getCommandFullName = (command: PluginCommand): string =>
    command.name.includes(':') ? command.name : `${command.plugin}:${command.name}`;

  const getSlashCommandQuery = (value: string, caretPosition?: number): string | null => {
    return findCommandTrigger(value, caretPosition)?.query ?? null;
  };
  const availableSkillItems = (): CommandItem[] => skillCommandItems(skillCatalog(), agentNameForInput(), selectedRuntimeId());
  const filteredPluginCommands = () => {
    const view = commandView();
    if (view === 'models') {
      const options = selectedRuntimeId() === 'tcode-native' ? visibleModelOptions()
        : (runtimeOptions().find(runtime => runtime.runtime_id === selectedRuntimeId())?.models || [])
          .map(id => ({ id, name: id }));
      return filterCommands(options.map(model => ({ id: model.id, label: modelDisplayLabel(model), value: model.id,
        description: '', kind: 'model', current: model.id === activeModel(),
        disabled: running() || modelChangePending() || runtimeChangePending() ? '请等待当前任务或切换完成' : undefined })), commandQuery());
    }
    if (view === 'skills') return filterCommands(availableSkillItems(), commandQuery());
    const trigger = findCommandTrigger(input(), textareaRef?.selectionStart);
    const query = view === 'help' ? commandQuery() : trigger?.query || '';
    if (trigger?.prefix === '$' && view === 'commands') return filterCommands(availableSkillItems(), query);
    const commands: CommandItem[] = builtinCommands.map(item => ({ ...item,
      disabled: item.id === 'compact' ? compressionBlock() : undefined }));
    return filterCommands([...commands, ...pluginCommands().map(command => ({
      id: getCommandFullName(command), label: `/${getCommandFullName(command)}`,
      description: command.description, kind: 'plugin' as const,
    })), ...(view === 'help' ? [] : availableSkillItems())], query);
  };
  const showCommandMenu = () => isCommandMenuOpen();
  const closeCommandMenu = (focus: 'restore' | 'if-idle' = 'restore') => {
    setIsCommandMenuOpen(false); setCommandView('commands'); setCommandQuery('');
    queueMicrotask(() => {
      // Catalog initialization may finish after the user has opened a menu or dialog.
      if (focus === 'restore' || document.activeElement === document.body) textareaRef?.focus();
    });
  };
  const replaceCommandTrigger = (replacement = '') => {
    const current = input();
    const cursor = textareaRef?.selectionStart ?? current.length;
    const trigger = findCommandTrigger(current, cursor);
    const nextValue = trigger ? current.slice(0, trigger.start) + replacement + current.slice(trigger.end) : current;
    setInput(nextValue);
    queueMicrotask(() => {
      if (!textareaRef) return;
      textareaRef.value = nextValue;
      textareaRef.setSelectionRange((trigger?.start ?? cursor) + replacement.length, (trigger?.start ?? cursor) + replacement.length);
    });
  };
  const openCommandView = (view: 'models' | 'skills' | 'help') => {
    setCommandView(view); setCommandQuery('');
    setHighlightedCommandIndex(view === 'models' ? Math.max(0, filteredPluginCommands().findIndex(item => item.current)) : 0);
    setIsCommandMenuOpen(true);
  };
  const loadComposerSkills = async () => {
    skillRead?.abort();
    const signal = namedSite ? (skillRead = new AbortController()).signal : undefined;
    setSkillsLoading(true); setSkillsError('');
    const identity = composerIdentity(); const key = catalogSessionKey();
    const current = () => !signal?.aborted && identity === composerIdentity() && key === catalogSessionKey();
    try {
      const workspace = sessionForInput()?.workspace_id || sessionForInput()?.workdir_name || '';
      const catalog = await getSkillCatalog(workspace, signal);
      if (current()) setSkillCatalog(catalog.skills);
    } catch (error) {
      if (current()) { setSkillCatalog([]); setSkillsError(error instanceof Error ? error.message : '技能加载失败'); }
    } finally { if (current()) setSkillsLoading(false); }
  };
  const executeBuiltin = async (name: string, args = '') => {
    if (name === 'compact') return compactCurrent();
    if (name === 'help') { openCommandView('help'); return; }
    if (name === 'skills' || name === 'skill') { openCommandView('skills'); void loadComposerSkills(); return; }
    if (name === 'model' && desktop && props.onOpenModelSettings && selectedRuntimeId()==='tcode-native') {
      if (!namedSite && openModelMenu && (!args || isBoundModel(activeModel()))) {
        closeCommandMenu();
        setCommandFeedback('');
        openModelMenu();
        return;
      }
      if (!activeModel() && !siteModels.options().length) {
        closeCommandMenu();
        props.onOpenModelSettings();
        return;
      }
    }
    if (name === 'model' && !args) { openCommandView('models'); return; }
    if (commandBusy()) return;
    const session = sessionForInput();
    const identity = composerIdentity();
    setCommandBusy(true); setCommandFeedback(''); closeCommandMenu();
    try {
      if (name === 'new') {
        if (side) return await side.newChat?.();
        const workspace = session?.workspace_id || session?.workdir_name;
        if (!workspace) throw new Error('请先选择工作空间');
        const created = await bootstrapSession(agentNameForInput(), undefined, workspace);
        if (identity !== composerIdentity()) return;
        sessionStore.upsertSession({ session_id: created.session_id, agent_name: created.agent_name,
          workspace_id: workspace, workdir_name: created.workdir_name || workspace, workdir: created.workdir,
          messages: [], created_at: Date.now(), updated_at: Date.now() });
        sessionStore.switchSession(created.session_id);
        setCommandFeedback('已在当前工作空间创建新会话');
      } else if (name === 'model') {
        if (running()) throw new Error('请等待当前任务完成后切换模型');
        await handleModelChange(args);
        setCommandFeedback(modelLoadError() || (visibleModelOptions().find(m=>m.id===activeModel())?.name ?? '已选择模型'));
      }
    } catch (error) { setCommandFeedback(error instanceof Error ? error.message : '命令执行失败'); }
    finally { setCommandBusy(false); }
  };
  const applyPluginCommand = (item: CommandItem) => {
    // The menu already shows the live reason while the catalog loads. Keep
    // the command editable without leaving a stale warning above the draft.
    if (item.kind === 'builtin' && item.id === 'compact' && item.disabled && modelsLoading()) return;
    if (item.disabled) { setCommandFeedback(item.disabled); return; }
    if (item.kind === 'model') { void executeBuiltin('model', item.value); return; }
    if (item.kind === 'skill') {
      if (selectedSkills().length >= 8 && !selectedSkills().includes(item.value!)) { setCommandFeedback('每次最多选择 8 个技能'); return; }
      setSelectedSkills([...new Set([...selectedSkills(), item.value!])]);
      if (commandView() === 'commands') replaceCommandTrigger();
      closeCommandMenu(); return;
    }
    if (item.kind === 'builtin') { replaceCommandTrigger(); void executeBuiltin(item.id); return; }
    replaceCommandTrigger(`${item.label} `); closeCommandMenu();
  };
  const handleCommandKeys = (event: KeyboardEvent) => {
    if (event.isComposing) return;
    const items = filteredPluginCommands();
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      if (items.length) setHighlightedCommandIndex(index => (index + (event.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length);
    } else if (event.key === 'Enter' || event.key === 'Tab') {
      event.preventDefault(); const item = items[highlightedCommandIndex()];
      if (item) {
        if (event.key === 'Tab' && item.kind === 'builtin' && commandView() === 'commands') { replaceCommandTrigger(`${item.label} `); closeCommandMenu(); }
        else applyPluginCommand(item);
      }
    } else if (event.key === 'Escape') {
      event.preventDefault();
      if (commandView() !== 'commands') { setCommandView('commands'); setCommandQuery(''); setHighlightedCommandIndex(0); textareaRef?.focus(); }
      else closeCommandMenu();
    }
  };

  const formatMentionFileSize = (size: number) => {
    if (!Number.isFinite(size) || size < 0) return '';
    if (size < 1024) return `${size} B`;
    if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
    return `${(size / (1024 * 1024)).toFixed(1)} MB`;
  };

  const openAttachmentPreview = (file: AttachedFile) => {
    if (file.path) {
      sessionStore.requestFilePreview(file.path, undefined, side?.id());
      if (!side) sessionStore.setStatus(`正在预览：${file.name}`);
      return;
    }
    setCommandFeedback('该附件无可预览路径');
  };

  const loadAvailableModels = async (sessionId?: string | null, refreshOnly = false) => {
    if (side) return;
    if (refreshOnly && selectedRuntimeId() !== 'tcode-native') return;
    const generation = ++modelLoadGeneration;
    modelRead?.abort();
    const signal = namedSite ? (modelRead = new AbortController()).signal : undefined;
    setModelsLoading(true);
    const session = untrack(() => (
      sessionId
        ? sessionStore.sessions().find((item) => item.session_id === sessionId)
        : sessionForInput()
    ));
    const workspaceId = sessionWorkspaceId(session) || undefined;
    try {
      const runtimeData = await getChatRuntimes(sessionId || undefined, workspaceId, signal);
      if (generation !== modelLoadGeneration) return;
      const availableRuntimes = runtimeData.runtimes || [];
      setRuntimeOptions(availableRuntimes);
      setRuntimeLoadError('');
      if (selectedRuntimeId() !== 'tcode-native') {
        setNativeModelCatalogSession(undefined);
        const runtime = availableRuntimes.find(
          item => item.runtime_id === selectedRuntimeId(),
        );
        if (!runtime?.available || !runtime.enabled) {
          throw new Error(runtime?.diagnostics?.[0] || '所选 Harness 未安装或未启用');
        }
        const runtimeModels = runtime.models.map(id => ({
          id,
          provider_id: id.includes('/') ? id.split('/', 1)[0] : '',
          model_id: id.includes('/') ? id.slice(id.indexOf('/') + 1) : id,
          name: id,
        }));
        setModels(runtimeModels);
        const storedModel = String(session?.metadata?.harness?.model_id || session?.model || '').trim();
        const preferred = String(runtime.capabilities?.defaultModel || '');
        const currentModel = (
          storedModel && runtime.models.includes(storedModel)
            ? storedModel
            : runtime.models.includes(preferred)
              ? preferred
              : runtime.models[0] || ''
        );
        setSelectedModel(currentModel);
        setModelLoadError('');
        setRuntimeLoadError('');
        return;
      }
      const modelData = await getModels(sessionId || undefined, workspaceId, signal);
      if (generation !== modelLoadGeneration) return;
      if (sessionId && sessionIdForInput() !== sessionId) return;

      setModelLoadError('');
      const availableModels = modelData.models || [];
      setModels(availableModels);
      setNativeModelCatalogSession(sessionId || '');
      if (!availableModels.length) {
        setSelectedModel('');
        return;
      }
      // A refresh keeps the active selection only if it is still available.
      if (refreshOnly && availableModels.some(item => item.id === activeModel())) return;
      const storedModel = String(
        untrack(() => sessionStore.sessions().find(
          (item) => item.session_id === sessionId,
        )?.model || ''),
      ).trim();
      const storedModelIsAvailable = Boolean(
        storedModel && availableModels.some((item) => item.id === storedModel)
      );
      const currentModel = (
        storedModelIsAvailable ? storedModel : modelData.current_model
      ) || (availableModels[0]?.id ?? '');
      setSelectedModel(currentModel);
      if (sessionId && currentModel && storedModel !== currentModel) {
        sessionStore.updateSessionModel(sessionId, currentModel);
      }
    } catch (error) {
      if (generation !== modelLoadGeneration) return;
      if (sessionId && sessionIdForInput() !== sessionId) return;
      const detail = error instanceof Error ? error.message : String(error || '未知错误');
      setModelLoadError(`模型列表加载失败：${detail}`);
      if (selectedRuntimeId() !== 'tcode-native') {
        setRuntimeLoadError(`Harness 加载失败：${detail}`);
      }
      console.error('Models error:', error);
    } finally {
      if (generation === modelLoadGeneration) setModelsLoading(false);
    }
  };

  onMount(() => {
    const dismissSuggestions = (event: PointerEvent) => {
      const target = event.target;
      if (!(target instanceof Element) || target === textareaRef) return;
      if (isFileMentionMenuOpen() && !fileMentionMenu?.contains(target)) closeFileMentionMenu();
      if (showCommandMenu() && !target.closest('[data-testid="slash-command-menu"]')) {
        setIsCommandMenuOpen(false); setCommandView('commands'); setCommandQuery('');
      }
    };
    const focusComposer = () => {
      if (!textareaRef) return;
      autoSizeTextarea(textareaRef);
      textareaRef.focus();
      const cursor = textareaRef.value.length;
      textareaRef.setSelectionRange(cursor, cursor);
      textareaRef.scrollIntoView({ block: 'nearest' });
    };
    const setWikiContext = (event: Event) => {
      const detail = (event as CustomEvent<Partial<WikiChatPage>>).detail || {};
      const pageId = String(detail.page_id || '').trim();
      if (!pageId) {
        updateLocalWikiContext(null);
        return;
      }
      updateLocalWikiContext({
        page_id: pageId,
        source_id: String(detail.source_id || '').trim() || undefined,
        title: String(detail.title || 'Wiki 页面').trim(),
        page_type: String(detail.page_type || '').trim() || undefined,
        status: String(detail.status || '').trim() || undefined,
        revision: Math.max(0, Number(detail.revision || 0)),
        access: String(detail.access || 'owner'),
      });
    };
    const reloadAfterModelSetup = () => {
      if (selectedRuntimeId() === 'tcode-native'
        && !nativeModelCatalog()?.some(item => item.id === activeModel())) {
        void loadAvailableModels(sessionIdForInput(), true);
      }
    };
    const refreshSource = () => {
      if (selectedRuntimeId() !== 'tcode-native') return;
      siteModels.invalidateSource();
      void loadAvailableModels(sessionIdForInput(), true);
      void siteModels.refresh();
    };
    window.addEventListener('tcode:model-source-changed', refreshSource);
    onCleanup(() => window.removeEventListener('tcode:model-source-changed', refreshSource));
    if (side) {
      document.addEventListener('pointerdown', dismissSuggestions);
      onCleanup(() => document.removeEventListener('pointerdown', dismissSuggestions));
      return;
    }
    window.addEventListener('tcode:settings-changed', reloadAfterModelSetup);
    // An extended outage briefly conceals the Web frame. Restore the user's
    // caret only if neither the frame nor the shell has taken another focus.
    let editing = false;
    const trackFocus = (event: FocusEvent) => { editing = event.target === textareaRef; };
    const restoreInput = () => {
      if (editing && document.activeElement === document.body) textareaRef?.focus({ preventScroll: true });
    };
    const recover = (event: Event) => {
      reloadAfterModelSetup();
      if ((event as CustomEvent).detail) restoreInput();
    };
    if (namedSite) {
      document.addEventListener('focusin', trackFocus);
      window.addEventListener('tcode:workspace-reconnected', recover);
      window.addEventListener('tcode:restore-input', restoreInput);
    }
    window.addEventListener('tcode-focus-composer', focusComposer as EventListener);
    document.addEventListener('pointerdown', dismissSuggestions);
    window.addEventListener('tcode-set-wiki-context', setWikiContext as EventListener);
    onCleanup(() => {
      window.removeEventListener('tcode:settings-changed', reloadAfterModelSetup);
      document.removeEventListener('focusin', trackFocus);
      window.removeEventListener('tcode:workspace-reconnected', recover);
      window.removeEventListener('tcode:restore-input', restoreInput);
      window.removeEventListener('tcode-focus-composer', focusComposer as EventListener);
      document.removeEventListener('pointerdown', dismissSuggestions);
      window.removeEventListener('tcode-set-wiki-context', setWikiContext as EventListener);
    });

  });

  createEffect(on(
    () => sessionIdForInput(),
    (activeSessionId) => {
      setNativeModelCatalogSession(undefined);
      setModels([]);
      setSelectedModel('');
      setModelLoadError('');
      setRuntimeOptions([]);
      setRuntimeLoadError('');
      inputHistoryState = { index: -1, draft: '' };
      setShowUpload(false);
      setLastSideQuestionResult(null);
      setPhoneOptions(false);
      setDismissedHandoffNoticeId('');
      closeFileMentionMenu();
      if (side) {
        closeCommandMenu();
        setCommandFeedback('');
        setSketchSessionId('');
        return;
      }
      const session = untrack(() => sessionStore.sessions().find(
        item => item.session_id === activeSessionId,
      ));
      const storedRuntime = String(session?.metadata?.harness?.runtime_id || 'tcode-native').trim();
      setSelectedRuntimeId(storedRuntime || 'tcode-native');
      void loadAvailableModels(activeSessionId || undefined).catch((e) => {
        console.error('Failed to refresh models:', e);
      });
    },
  ));

  createEffect(() => {
    const serverRuntime = currentHarnessState().runtime_id;
    if (!runtimeChangePending() && selectedRuntimeId() !== serverRuntime) {
      setSelectedRuntimeId(serverRuntime);
    }
  });

  createEffect(() => {
    const currentModel = activeModel();
    if (!siteModels.selected() && currentModel && selectedModel() !== currentModel) {
      setSelectedModel(currentModel);
    }
  });

  const [pluginCatalogRevision, setPluginCatalogRevision] = createSignal(0);
  onMount(() => {
    const refresh = () => setPluginCatalogRevision(value => value + 1);
    window.addEventListener('tcode:plugins-changed', refresh);
    onCleanup(() => window.removeEventListener('tcode:plugins-changed', refresh));
  });
  const catalogSessionKey = createMemo(() => {
    const session = sessionForInput();
    return JSON.stringify([sessionIdForInput(), session?.workdir, currentWorkspaceId(), session?.metadata?.harness?.runtime_id, pluginCatalogRevision()]);
  });
  createEffect(on(catalogSessionKey, (key) => {
    const [sessionId, workdir, workdirName] = JSON.parse(key);
    void loadPluginCommandsForSession(workdir || undefined);
    const agents = namedSite ? new AbortController() : undefined;
    onCleanup(() => agents?.abort());
    if (!side) void loadAgentCatalogForSession(sessionId, workdirName, agents?.signal);
    setSkillCatalog([]);
    closeCommandMenu('if-idle');
    setCommandFeedback('');
    void loadComposerSkills();
  }));

  const handleAgentChange = async (agentName: string) => {
    if (side) return;
    if (compactPending()) return;
    if (agentChangePending() || runtimeChangePending() || modelChangePending() || running() || selectedRuntimeId() !== 'tcode-native') return;
    const sessionId = sessionIdForInput();
    const fixedTeam = isFixedTeamBootstrapAgent(agentName);
    if (!sessionId) {
      sessionStore.setSelectedAgentName(agentName);
      if (fixedTeam) sessionStore.setStatus('请先创建并选择一个工作目录会话');
      return;
    }
    setAgentChangePending(true);
    try {
      // Bootstrap commits the switch and retires only the outgoing team's workers.
      const resp = await bootstrapSession(agentName, sessionId);
      sessionStore.updateSessionAgent(sessionId, resp.agent_name || agentName);
      if (sessionId !== sessionIdForInput()) return;
      sessionStore.setSelectedAgentName(agentName);
      if (usesFixedScheduler(agentName)) sessionStore.updateSessionSchedulerMode(sessionId, 'supervisor');
      sessionStore.refreshSubagents();
      if (fixedTeam) window.dispatchEvent(new CustomEvent('tcode-open-team-workspace'));
    } catch (e) {
      console.error('Failed to switch agent:', e);
      sessionStore.setSessionStatus(sessionId, fixedTeam ? '固定团队初始化失败' : '模式切换同步失败');
    } finally {
      setAgentChangePending(false);
    }
  };

  const handleReasoningEffortChange = (value: 'minimal' | 'low' | 'medium' | 'high') => {
    if (side) return side.changeEffort(value);
    sessionStore.setSelectedReasoningEffort(value);
    const currentSessionId = sessionIdForInput();
    if (currentSessionId) {
      sessionStore.updateSessionReasoningEffort(currentSessionId, value);
    }
  };

  createEffect(() => {
    const commands = filteredPluginCommands();
    if (commands.length === 0) {
      setHighlightedCommandIndex(0);
      if (commandView() === 'commands' && getSlashCommandQuery(input(), textareaRef?.selectionStart) === null) {
        setIsCommandMenuOpen(false);
      }
      return;
    }
    setHighlightedCommandIndex(prev => Math.min(prev, commands.length - 1));
  });

  const handleRuntimeChange = async (runtimeId: string) => {
    if (side) return;
    if (compactPending()) return;
    if (runtimeChangePending() || agentChangePending() || modelChangePending() || running()) return;
    const target = runtimeOptions().find(item => item.runtime_id === runtimeId);
    if (!target?.available || !target.enabled) {
      setRuntimeLoadError(target?.diagnostics?.[0] || '该 Harness 未安装或未启用');
      return;
    }
    const previousRuntime = selectedRuntimeId();
    const previousModel = activeModel();
    const sessionId = sessionIdForInput();
    if (!sessionId) {
      setRuntimeLoadError('请先创建会话再切换 Harness');
      return;
    }
    if (siteModels.selected()) { setRuntimeLoadError('切换 Harness 前请先选择「我的模型」。'); return; }
    if (previousRuntime === 'tcode-native' && runtimeId !== 'tcode-native') {
      const session = sessionForInput();
      if (!session || session.session_id !== sessionId) return;
      const panels = await fetch('/api/plugins/panels?' + pluginPanelQuery(session), {cache:'no-store'}).then(r=>r.ok ? r.json() : null).catch(()=>null);
      const count = panels?.panels.reduce((n:number,p:{running:number}) => n+p.running, 0);
      const notice = typeof count === 'number' ? `当前有 ${count} 项插件任务运行中。` : '';
      if (!await confirmAction('切换后，此会话的 BenchThread 插件和 Agent 团队入口将停用。'+notice+'已提交的任务继续运行，切回 BenchThread 可查看结果。', {title:'切换 Harness',confirmLabel:'继续切换'})) return;
      if (sessionId !== sessionIdForInput()) return;
    }
    sessionStore.setHarnessSwitchPending(sessionId, true);
    setRuntimeChangePending(true);
    setRuntimeLoadError('');
    sessionStore.setStatus('正在准备 Harness 交接上下文');
    try {
      const state = await getHarnessState(sessionId);
      if (sessionId !== sessionIdForInput()) return;
      const rememberedModel = String(state.models?.[runtimeId] || '').trim();
      // Empty delegates to the selected runtime's configured, permitted default.
      const targetModel = target.models.includes(rememberedModel) ? rememberedModel : '';
      const response = await switchHarness(
        sessionId,
        {
          target_runtime_id: runtimeId,
          model_id: targetModel,
          expected_current_runtime_id: state.runtime_id,
          expected_switch_version: state.switch_version,
        },
        `switch-${generateId()}`,
      );
      sessionStore.applyServerHarnessState(sessionId, response);
      setSelectedRuntimeId(response.current_runtime_id);
      setDismissedHandoffNoticeId('');
      setSelectedModel(response.model_id || targetModel);
      await loadAvailableModels(sessionId);
      sessionStore.setStatus(
        response.handoff?.summary_status === 'fallback'
          ? `Harness 已切换：${target.display_name}，已使用基础上下文`
          : `Harness 已切换：${target.display_name}${targetModel ? ` · ${targetModel}` : ''}`,
      );
    } catch (error) {
      if (error instanceof HarnessSwitchApiError && error.currentState) {
        sessionStore.applyServerHarnessState(sessionId, error.currentState);
        setSelectedRuntimeId(error.currentState.runtime_id);
        setSelectedModel(error.currentState.model_id || previousModel);
      } else {
        setSelectedRuntimeId(previousRuntime);
        setSelectedModel(previousModel);
      }
      const detail = error instanceof Error ? error.message : String(error || '未知错误');
      setRuntimeLoadError(`Harness 切换失败：${detail}`);
      sessionStore.setStatus(`Harness 切换失败：${detail}`);
    } finally {
      sessionStore.setHarnessSwitchPending(sessionId, false);
      setRuntimeChangePending(false);
    }
  };

  const handleModelChange = async (model: string) => {
    if (side) return side.changeModel(model);
    if (compactPending()) return;
    if (running()) { sessionStore.setStatus('任务运行中不能切换模型，请等待结束或先停止任务'); return; }
    if (modelChangePending() || runtimeChangePending() || agentChangePending() || model === activeModel()) return;
    setModelChangePending(true);
    // Invalidate a model-list response that started before this selection.
    modelLoadGeneration += 1;
    modelRead?.abort();
    const prev = activeModel();
    const sessionId = sessionIdForInput() || undefined;
    const workspaceId = sessionWorkspaceId(sessionForInput()) || undefined;
    try {
      if (!sessionId) throw new Error('请先创建会话再切换模型');
      if (selectedRuntimeId() !== 'tcode-native') {
        const runtime = runtimeOptions().find(
          item => item.runtime_id === selectedRuntimeId(),
        );
        if (!runtime?.models.includes(model)) {
          throw new Error(`模型不属于 ${selectedRuntimeId()}：${model}`);
        }
        const response = await switchHarness(
          sessionId,
          {
            target_runtime_id: selectedRuntimeId(),
            model_id: model,
            expected_current_runtime_id: currentHarnessState().runtime_id,
            expected_switch_version: currentHarnessState().switch_version,
          },
          `model-${generateId()}`,
        );
        sessionStore.applyServerHarnessState(sessionId, response);
        setSelectedModel(response.model_id || model);
        recordModelSwitch(sessionId, prev, response.model_id || model);
        setModelLoadError('');
        sessionStore.setStatus(`模型已切换：${model}`);
        return;
      }
      if (model.startsWith('site:')) {
        if (await siteModels.select(model)) {
          setModelLoadError('');
          sessionStore.setStatus(namedSite ? '已切换当前会话的模型，资料仍保存在本站。' : '已切换当前会话的模型，资料仍保存在本机。');
        }
        return;
      }
      const previous = siteModels.selected();
      if (previous && model === selectedModel() && models().some(v => v.id === model)) {
        if (!await siteModels.select('')) return;
        recordModelSwitch(sessionId, prev, model, { from: previous.label + ' · ' + previous.name,
          to: '我的模型 · ' + (models().find(item => item.id === model)?.name || model) });
        setModelLoadError('');
        sessionStore.setStatus('已切回我的模型。');
        return;
      }
      const result = await selectModel(model, sessionId, workspaceId);
      const confirmedModel = result.model || model;
      const response = await switchHarness(
        sessionId,
        {
          target_runtime_id: 'tcode-native',
          model_id: confirmedModel,
          expected_current_runtime_id: currentHarnessState().runtime_id,
          expected_switch_version: currentHarnessState().switch_version,
        },
        `model-${generateId()}`,
      );
      if (sessionIdForInput() !== sessionId) return;
      if (siteModels.selected() && !await siteModels.select('')) return;
      sessionStore.applyServerHarnessState(sessionId, response);
      setSelectedModel(confirmedModel);
      const label = (id: string) => previous?.ref === id ? previous.label + ' · ' + previous.name
        : modelDisplayLabel(models().find(item => item.id === id) || { id, name: id });
      const labels = { from: label(prev), to: label(confirmedModel) };
      recordModelSwitch(sessionId, prev, confirmedModel, labels);
      await loadAvailableModels(sessionId);
      sessionStore.setStatus(`模型已切换：${labels.to}`);
    } catch (e) {
      console.error('Failed to switch model:', e);
      if (!prev.startsWith('site:')) setSelectedModel(prev);
      const detail = e instanceof Error ? e.message : String(e || '未知错误');
      setModelLoadError(`切换模型失败：${detail}`);
      sessionStore.setStatus(`切换模型失败：${detail}`);
    } finally {
      setModelChangePending(false);
    }
  };

  const isLikelyTextFile = (file: File): boolean => {
    const name = file.name.toLowerCase();
    const binaryDocumentExts = [
      '.xlsx', '.xls', '.xlsm', '.docx', '.doc', '.pptx', '.ppt', '.pdf', '.zip'
    ];
    if (binaryDocumentExts.some(ext => name.endsWith(ext))) {
      return false;
    }

    const type = file.type.toLowerCase();
    if (
      type.startsWith('text/') ||
      type.includes('json') ||
      type.includes('xml') ||
      type.includes('javascript') ||
      type.includes('typescript') ||
      type.includes('yaml')
    ) {
      return true;
    }

    const textExts = [
      '.txt', '.md', '.py', '.js', '.ts', '.tsx', '.jsx', '.json', '.yaml', '.yml',
      '.xml', '.html', '.css', '.java', '.go', '.rs', '.sh', '.sql', '.toml', '.ini', '.cfg'
    ];
    return textExts.some(ext => name.endsWith(ext));
  };

  const switchFileMode = async (targetId: string, nextMode: 'path' | 'content') => {
    const target = attachedFiles().find(f => f.id === targetId);
    if (!target) return;
    if (target.portableRef) {
      sessionStore.setStatus('Artifact/Bundle 附件固定使用引用模式');
      return;
    }

    if (nextMode === 'content') {
      if (target.file && !isLikelyTextFile(target.file)) {
        setCommandFeedback(`${target.name} 是二进制文件，请保持路径模式`);
        return;
      }
      if (!target.content && target.file) {
        try {
          const content = await target.file.text();
          setAttachedFiles(prev =>
            prev.map(f => (f.id === targetId ? { ...f, content, mode: 'content' } : f))
          );
          return;
        } catch (e) {
          console.error('Failed to read file content:', e);
          setAttachedFiles(prev =>
            prev.map(f => (f.id === targetId ? { ...f, mode: 'path' } : f))
          );
          return;
        }
      }

      setAttachedFiles(prev =>
        prev.map(f => (f.id === targetId ? { ...f, mode: f.content ? 'content' : 'path' } : f))
      );
      return;
    }

    setAttachedFiles(prev => prev.map(f => (f.id === targetId ? { ...f, mode: 'path' } : f)));
  };

  const localContext = () => desktop && desktopPrincipal() && sessionIdForInput() && currentWorkspaceId();
  const handleSubmit = async (e: Event) => {
    e.preventDefault();
    if (switchingSession() || needsFileReview() || compactPending() || phoneOffline()) return;
    const builtin = parseBuiltinCommand(input());
    if (builtin) {
      if ((builtin.name === 'skill' || builtin.name === 'skills') && builtin.arguments) {
        const [name, ...task] = builtin.arguments.split(/\s+/);
        const item = availableSkillItems().find(item => item.value === name);
        if (!item || item.disabled) { setCommandFeedback(item?.disabled || `技能不可用：${name}`); return; }
        if (selectedSkills().length >= 8 && !selectedSkills().includes(name)) { setCommandFeedback('每次最多选择 8 个技能'); return; }
        setSelectedSkills([...new Set([...selectedSkills(), name])]); setInput(task.join(' '));
        if (!task.length) { closeCommandMenu(); return; }
      } else {
        if (builtin.arguments && !['model'].includes(builtin.name)) { setCommandFeedback(`/${builtin.name} 不接受参数`); return; }
        const block = builtin.name === 'compact' && compressionBlock();
        if (block) {
          if (!modelsLoading()) setCommandFeedback(block);
          return;
        }
        setInput(''); void executeBuiltin(builtin.name, builtin.arguments); return;
      }
    }
    if (commandBusy() || reviewingFiles()) return;
    if (running() && (side || siteModels.selected())) {
      if (input().trim() || attachedFiles().length) setCommandFeedback(pendingReplyHint);
      return;
    }
    if (side) {
      if (side.blocked() || !side.active() || permissionPending() || siteModels.pending()) return;
      if (modelTurnBlock() || side.attachmentProblem()) return;
      await side.send();
      return;
    }
    const finalMessage = buildFinalMessage();
    if (!finalMessage) return;
    if (agentChangePending()) { sessionStore.setStatus('正在切换运行模式，请稍后发送'); return; }
    if ((!running() || goalMode()) && permissionPending()) return;
    if (!running() && modelTurnBlock()) return;
    const submittedVersion = editor()?.version;
    const submittedExcerpts = hasExcerpts();
    const submittingFeedback = attachedFiles().some(isFindingFeedback);
    if (siteModels.selected() && namedSite && attachedFiles().length) {
      setCommandFeedback('当前站点的官方模型支持文字对话。请移除附件或选择本站其他模型。');
      return;
    }
    if (siteModels.selected() && (submittedExcerpts || structureRefs().length || selectedSkills().length || roundRef()
        || goalMode() || attachedFiles().some(file => !file.path || file.portableRef || file.source === 'smart')
        || attachedFiles().length > 4 || !input().trim())) {
      setCommandFeedback(namedSite ? '请直接输入问题，当前模型仅支持文字对话。'
        : '请在普通对话中输入问题，可附上最多 4 份当前工作区的文本文件或 PNG 图片。');
      return;
    }
    const modelNoticeSession = sessionIdForInput();
    const modelNoticeIdentity = composerIdentity();
    const requestedModel = activeModel();
    if (modelNoticeSession && !running() && !guidingExistingGoal()) {
      if (!await confirmModelSwitch(modelNoticeSession, requestedModel)) return;
      if (sessionIdForInput() !== modelNoticeSession || composerIdentity() !== modelNoticeIdentity || activeModel() !== requestedModel || running() || modelTurnBlock() || permissionPending()) return;
    }
    // A model confirmation can outlive the draft it was opened for. Never
    // transmit a removed excerpt or silently include a new one.
    if (submittedExcerpts || hasExcerpts()) {
      if (running() || guidingExistingGoal()) { setCommandFeedback(excerptHint); return; }
      if (submittedExcerpts !== hasExcerpts() || finalMessage !== buildFinalMessage()) {
        setCommandFeedback('草稿已变化，请核对后再次发送。');
        return;
      }
      if (!await verifyExcerpts()) return;
      if (sessionIdForInput() !== modelNoticeSession || composerIdentity() !== modelNoticeIdentity
        || activeModel() !== requestedModel || running() || modelTurnBlock() || permissionPending()
        || guidingExistingGoal() || finalMessage !== buildFinalMessage()) return;
    }
    if (desktopPrincipal() && (submittedVersion !== editor()?.version || finalMessage !== buildFinalMessage())) {
      setCommandFeedback('草稿已变化，请核对后再发。'); return;
    }
    if (submittingFeedback || attachedFiles().some(isFindingFeedback)) {
      if (!submittingFeedback || !modelNoticeSession || running() || goalMode() ||
          selectedRuntimeId() !== 'tcode-native' || finalMessage.trimStart().startsWith('/') ||
          attachedFiles().some(file => !isFindingFeedback(file)) || selectedSkills().length || roundRef() ||
          activeResearchAssets().length || activeWikiPage() || sessionStore.selectedSchedulerMode() !== 'supervisor' ||
          !['', 'build'].includes(agentNameForInput() || '')) {
        setCommandFeedback(feedbackHint); return;
      }
      const current = sessionStore.currentSession();
      try {
        await checkFeedback(attachedFiles(), modelNoticeSession, sessionWorkspaceId(current), researchLink(current));
      } catch (err) {
        setCommandFeedback(err instanceof Error ? err.message : '无法核实退修来源，已保留草稿。'); return;
      }
      if (modelNoticeIdentity !== composerIdentity() || modelNoticeSession !== sessionIdForInput() ||
          requestedModel !== activeModel() || goalMode() || running() || permissionPending() || modelTurnBlock() ||
          finalMessage !== buildFinalMessage()) return;
    }
    const submittedRound = roundRef();
    if (submittedRound && ((!goalMode() && running()) || selectedRuntimeId() !== 'tcode-native')) { setCommandFeedback(roundSendHint); return; }
    // Capture sticky context before sendMessage updates the session's running
    // state. That update can synchronously rerun the session metadata effects;
    // on a newly selected Wiki page the persisted context is not available yet,
    // so reading the signals later would incorrectly send `page: null`.
    const selectedResearchAssets = activeResearchAssets();
    const selectedWikiPage = activeWikiPage();
    const fileRefs = buildFileRefs();
    const sources = {
      research_context: {
        schema: 'tcode.research-chat-context.v1' as const,
        mode: 'sticky' as const,
        assets: selectedResearchAssets.map((item) => ({
          asset_id: item.asset_id,
          ...(item.source_research_id ? { source_research_id: item.source_research_id } : {}),
        })),
      },
      wiki_context: {
        schema: 'tcode.wiki-chat-context.v1' as const,
        mode: 'sticky' as const,
        page: selectedWikiPage
          ? {
              page_id: selectedWikiPage.page_id,
              ...(selectedWikiPage.source_id ? { source_id: selectedWikiPage.source_id } : {}),
            }
          : null,
      },
      file_refs: fileRefs,
    };
    if (goalMode()) {
      if (selectedSkills().length) { setCommandFeedback('目标模式暂不支持指定 Skill，请让 Agent 按需加载技能。'); return; }
      if (attachedFiles().filter(isImageAttachment).length > 2) { setCommandFeedback('每轮最多上传 2 张图片供 Agent 视觉处理。'); return; }
      if (runtimeChangePending() || modelChangePending() || !submitGoalMessage) { sessionStore.setStatus('目标模式仍在加载，请稍后发送'); return; }
      const identity = composerIdentity();
      const sessionId = sessionIdForInput();
      const isGuidance = guidingExistingGoal();
      const local = editor();
      let ticket: TextReservation | undefined;
      if (desktopPrincipal()) {
        try { ticket = await reserve('goal', finalMessage, generateId()); }
        catch (err) { setCommandFeedback(String(err)); return; }
        resetComposer(true);
      }
      const done = await submitGoalMessage(finalMessage, {...sources, round_ref: submittedRound,
        ...(ticket ? { draftHeaders: ticket.headers } : {})});
      if (ticket) await local?.settle(ticket, done ? 'confirm' : 'unsent');
      if (done) {
        if (identity !== composerIdentity() || !sessionId) return;
        if (!ticket && sessionId === sessionIdForInput() && buildFinalMessage() === finalMessage) resetComposer();
        const receipt = isGuidance ? '目标指导已保存，进入下一轮时读取' : '目标已提交';
        sessionStore.setSessionStatus(sessionId, receipt);
        if (isGuidance && sessionId === sessionIdForInput()) setCommandFeedback(receipt);
      }
      return;
    }

    const submittedSessionId = sessionIdForInput();
    const submittedIdentity = composerIdentity();

    if (!sessionIdForInput()) {
      sessionStore.setStatus('请先在左侧创建会话并选择工作目录，再发送消息');
      return;
    }

    if (running()) {
      if (selectedSkills().length) { setCommandFeedback('请等待当前任务完成后发送带 Skill 的任务'); return; }
      stageRunningGuidance();
      return;
    }

    if (runtimeChangePending() || modelChangePending()) {
      sessionStore.setStatus('Harness 或模型仍在切换，请等待服务端确认后再发送');
      return;
    }

    const stationFiles = attachedFiles().filter(file => file.siteRef);
    if (stationFiles.length && (!namedSite || !input().trim() || stationFiles.length > MAX_STATION_ATTACHMENTS ||
        stationFiles.some(file => file.sessionId !== sessionIdForInput()))) {
      setCommandFeedback(`请在原会话说明要处理的任务，一次最多选择 ${MAX_STATION_ATTACHMENTS} 个本站附件。`);
      return;
    }
    const imageFiles = attachedFiles().filter(isImageAttachment);
    if (imageFiles.length > 2) {
      sessionStore.setStatus('每轮最多上传 2 张图片供 Agent 视觉处理。');
      return;
    }
    if (currentHarnessState().pending_handoff_id) {
      setDismissedHandoffNoticeId(currentHarnessState().pending_handoff_id || '');
    }
    const submittedSkills = [...selectedSkills()];
    if (submittedSkills.length && selectedRuntimeId() !== 'tcode-native') { setCommandFeedback('当前 Harness 不支持 BenchThread Skill 选择'); return; }
    const submittedKey = draftKey();
    const keepOnFailure = submittedRound || hasExcerpts() || attachedFiles().some(file => file.source === 'smart');
    const referencedDraft = keepOnFailure ? { text: input(), files: attachedFiles(), structureRefs: structureRefs(),
      selectedSkills: submittedSkills, roundRef: submittedRound } : undefined;
    const runtimeId = currentHarnessState().runtime_id;
    const predict = !siteModels.selected() && predictionsEnabled() && runtimeId === 'tcode-native';
    const requestId = namedSite || desktopPrincipal() || predict || submittingFeedback ? generateId() : '';
    let siteTurn: object | undefined;
    if (siteModels.selected()) {
      const problem = siteAttachmentError(siteModels.selected()!.inputs, attachedFiles());
      if (problem) {
        setCommandFeedback(problem);
        return;
      }
      // Let the preview replace the picker and attachment cards. Cancelling
      // restores the same draft, including its files, without another upload.
      setShowUpload(false);
      siteTurn = await siteModels.confirm({ text: input().trim(), files: attachedFiles(), message: finalMessage,
        request_id: requestId, allowReports: (!namedSite || !!externalIdentity()?.cloud_workspace) && agentNameForInput() === 'build' });
      if (!siteTurn || submittedKey !== draftKey() || activeModel() !== requestedModel || siteModels.blocked()
          || running() || finalMessage !== buildFinalMessage() || submittedVersion !== editor()?.version) return;
    }
    const local = editor();
    let ticket: TextReservation | undefined;
    if (desktopPrincipal()) {
      try { ticket = await reserve('chat', finalMessage, requestId); }
      catch (err) { setCommandFeedback(String(err)); return; }
      if (running() || activeModel() !== requestedModel || currentHarnessState().runtime_id !== runtimeId
          || permissionPending() || submittedKey !== draftKey()) {
        await local?.settle(ticket, 'unsent'); return;
      }
    }
    const sentRevision = composerDrafts.get(submittedKey).sendRevision;
    // Only consume the version actually admitted by the site. Edits and
    // guidance typed during network transit already belong to the next turn.
    let accepted = false;
    function acceptSiteDraft() {
      if (accepted || !namedSite) return;
      accepted = true;
      if (submittedIdentity !== composerIdentity() || composerDrafts.get(submittedKey).sendRevision !== sentRevision) return;
      composerDrafts.update(submittedKey, {text: '', files: [], structureRefs: [], selectedSkills: [], roundRef: undefined});
      if (submittedKey === draftKey()) {
        setCommandFeedback('');
        setShowUpload(false);
        void siteDraft.refresh();
      }
    }
    // Keep the web draft intact until admission rechecks the cited material.
    // Desktop already reserves this exact draft with its delivery receipt.
    const heldFeedback = submittingFeedback && !ticket && !namedSite ? referencedDraft : undefined;
    const feedbackBound = () => {
      accepted = true;
      if (submittedIdentity !== composerIdentity()) return;
      const latest = composerDrafts.get(submittedKey);
      if (heldFeedback && latest.text === heldFeedback.text && latest.files === heldFeedback.files) {
        if (submittedKey === draftKey()) { resetComposer(); setCommandFeedback(''); }
        else composerDrafts.update(submittedKey, {text:'', files:[]});
      }
      window.dispatchEvent(new Event('tcode-finding-review-changed'));
    };
    if (!namedSite && !heldFeedback) {
      resetComposer(Boolean(ticket));
      setSelectedSkills([]);
    }
    const onNativeReplyCompleted = predict ? prediction.beginTurn(requestId) : undefined;
    if (!onNativeReplyCompleted) prediction.cancelCurrent();
    let sent = false, rejected = false, receipt = false;
    let removeLocalEcho: (() => void) | undefined;
    let sendFailure = '';
    if (ticket) setCommandFeedback('');
    // A live approval or ongoing response is not a lost receipt. Only hide
    // this reservation, and keep its durable copy until delivery is proven.
    if (ticket) setSendingChatDrafts(ids => [...ids, requestId]);
    void sendMessage(finalMessage, {
      savedDraftRevision: siteDraft.revision(finalMessage),
      ...(ticket || namedSite ? {
        desktopDraft: ticket?.context,
        onLocalDraftEcho: (remove: () => void) => { removeLocalEcho = remove; },
        onDraftDelivery: (state: 'sent' | 'rejected' | 'received') => {
          if (state === 'sent') sent = true;
          if (state === 'rejected') rejected = true;
          if (state === 'received') receipt = true;
        },
      } : {}),
      request_id: requestId || undefined,
      onSiteAdmission: acceptSiteDraft,
      onUserMessageBound: submittingFeedback ? feedbackBound : undefined,
      siteAttachments: stationFiles.length ? stationFiles.map(f => f.siteRef!) : undefined,
      onNativeReplyCompleted,
      composerPrediction: predict ? 'inline' : undefined,
      agent_name: agentNameForInput(),
      selected_skills: submittedSkills,
      round_ref: submittedRound,
      model: activeModel(),
      runtime_id: runtimeId,
      reasoning_effort: sessionStore.selectedReasoningEffort(),
      route_symphony_on_mcp_tool: sessionStore.selectedRouteSymphonyOnMcpTool(),
      scheduler_mode: sessionStore.selectedSchedulerMode(),
      ...(siteTurn ? { siteTurn } : sources),
    }).catch((error) => {
      prediction.forgetTurn(requestId, submittedKey);
      sendFailure = error instanceof Error ? error.message : '提交失败';
      console.error('Failed to send message:', error);
      if (submittedSessionId && submittedIdentity === composerIdentity()) {
        if (heldFeedback && !accepted && submittedKey === draftKey()) setCommandFeedback(sendFailure);
        if (referencedDraft && !submittingFeedback && !ticket && !namedSite) composerDrafts.update(submittedKey, { failed: {
          ...referencedDraft, id: generateId(), error: error instanceof Error ? error.message : '提交失败',
        } });
        sessionStore.setSessionStatus(submittedSessionId, sendFailure);
      }
    }).finally(async () => {
      if (siteTurn && submittedKey === draftKey()) {
        void siteModels.lookup(requestId);
        if (namedSite) void siteModels.refreshAfterReply();
      }
      if (namedSite && sent && submittedSessionId && submittedIdentity === composerIdentity()) {
        if (accepted) return;
        const route = '/api/sessions/' + encodeURIComponent(submittedSessionId) + '/chat-receipts/' + encodeURIComponent(requestId);
        const proof = await fetch(route, { cache: 'no-store', signal: AbortSignal.timeout(6000) })
          .then(r => r.ok ? r.json() : null).catch(() => null);
        if (submittedIdentity !== composerIdentity() || composerDrafts.get(submittedKey).sendRevision !== sentRevision) return;
        if (proof?.status === 'accepted' && proof.request_id === requestId && proof.user_message_id) {
          acceptSiteDraft();
        } else if (submittedKey === draftKey()) {
          setCommandFeedback(rejected && proof?.status === 'not_found'
            ? '未发送，原文还在输入框。请核对最新对话，关闭前可存入草稿箱。'
            : '暂时无法确认是否已发送，请先核对最新对话，避免重复发送。');
        }
        return;
      }
      if (!ticket || !local) return;
      if (receipt || rejected) {
        if (await local.settle(ticket)) return;
      }
      if ((!sent || rejected) && await local.settle(ticket, 'unsent') && submittedIdentity === composerIdentity()) {
        removeLocalEcho?.();
        if (sendFailure && submittedKey === draftKey() && local === editor()) setCommandFeedback(sendFailure);
      }
    }).finally(() => {
      if (ticket) setSendingChatDrafts(ids => ids.filter(id => id !== requestId));
    });
  };

  const handleKeyDown = (e: KeyboardEvent) => {
    // Ignore Enter key during IME composition (e.g., Chinese/Japanese input)
    if (composing() || e.isComposing || e.keyCode === 229) {
      return;
    }
    if (e.key === 'Backspace' && !input() && selectedSkills().length && !showCommandMenu()) {
      e.preventDefault(); setSelectedSkills(selectedSkills().slice(0, -1)); return;
    }

    if (isFileMentionMenuOpen()) {
      const items = fileMentionItems();

      if (e.key === 'ArrowDown') {
        e.preventDefault();
        if (items.length > 0) {
          setHighlightedFileMentionIndex(prev => (prev + 1) % items.length);
        }
        return;
      }

      if (e.key === 'ArrowUp') {
        e.preventDefault();
        if (items.length > 0) {
          setHighlightedFileMentionIndex(prev => (prev - 1 + items.length) % items.length);
        }
        return;
      }

      if (e.key === 'Tab' || e.key === 'Enter') {
        e.preventDefault();
        const selected = items[highlightedFileMentionIndex()];
        if (selected) {
          applyFileMention(selected);
        }
        return;
      }

      if (e.key === 'Escape') {
        e.preventDefault();
        const current = input();
        const cursor = textareaRef?.selectionStart ?? current.length;
        const trigger = findFileMentionTrigger(current, cursor);
        closeFileMentionMenu();
        if (trigger) {
          const updated = removeFileMentionTrigger(current, trigger);
          setInput(updated.value);
          queueMicrotask(() => {
            if (!textareaRef) return;
            textareaRef.value = updated.value;
            textareaRef.selectionStart = updated.cursor;
            textareaRef.selectionEnd = updated.cursor;
          });
        }
        return;
      }
    }

    if (showCommandMenu()) {
      handleCommandKeys(e);
      if (e.defaultPrevented) return;
    }

    if ((e.key === 'ArrowUp' || e.key === 'ArrowDown') && !e.altKey && !e.ctrlKey && !e.metaKey && !e.shiftKey) {
      const textarea = e.currentTarget as HTMLTextAreaElement;
      const collapsed = textarea.selectionStart === textarea.selectionEnd;
      const onFirstLine = !textarea.value.slice(0, textarea.selectionStart).includes('\n');
      const navigating = inputHistoryState.index >= 0;
      if (collapsed && (navigating || (e.key === 'ArrowUp' && onFirstLine))) {
        const entries = (side ? side.messages() : sessionForInput()?.messages ?? [])
          .filter(message => message.role === 'user' && message.content.trim())
          .map(message => message.content.trim()) || [];
        const result = navigateInputHistory(entries, input(), inputHistoryState, e.key === 'ArrowUp' ? 'older' : 'newer');
        if (result) {
          e.preventDefault(); inputHistoryState = result.state; setInput(result.value);
          queueMicrotask(() => { if (!textareaRef) return; textareaRef.value = result.value; textareaRef.setSelectionRange(result.value.length, result.value.length); autoSizeTextarea(textareaRef); });
          return;
        }
      }
    }

    if (!side && !goalMode() && running() && e.key === 'Enter' && e.altKey) {
      e.preventDefault();
      void handleSideQuestionSubmit();
      return;
    }

    if (e.key === 'Enter' && !e.shiftKey) {
      if (isPhoneWeb() && !e.metaKey && !e.ctrlKey) return;
      e.preventDefault();
      handleSubmit(e);
    }
  };

  const handleInput = (e: Event) => {
    const target = e.target as HTMLTextAreaElement;
    inputHistoryState = { index: -1, draft: '' };
    setInput(target.value);
    setCommandView('commands'); setCommandQuery(''); setHighlightedCommandIndex(0);
    const fileMention = findFileMentionTrigger(target.value, target.selectionStart);
    if (fileMention) {
      refreshFileMentionMenu(target.value, target.selectionStart);
    } else {
      closeFileMentionMenu();
      setIsCommandMenuOpen(getSlashCommandQuery(target.value, target.selectionStart) !== null);
    }
    autoSizeTextarea(target);
  };

  const handleTextareaClick = (e: Event) => {
    const target = e.currentTarget as HTMLTextAreaElement;
    if (findFileMentionTrigger(target.value, target.selectionStart)) {
      refreshFileMentionMenu(target.value, target.selectionStart);
    } else {
      closeFileMentionMenu();
      setIsCommandMenuOpen(getSlashCommandQuery(target.value, target.selectionStart) !== null);
    }
  };

  const handleCancel = async () => {
    if (side) return side.stop();
    if (cancelling() || phoneOffline()) return;
    if (isPhoneWeb() || cloudWorkspace()) {
      const session = sessionIdForInput(), reply = replyId();
      if (!session || !reply) return;
      setCancelling(true);
      try {
        await stopReply(session, reply);
      } catch (error) {
        if (sessionIdForInput() === session && replyId() === reply) {
          setCommandFeedback(error instanceof Error ? error.message : '请查看最新回复状态');
        }
      } finally {
        setCancelling(false);
        if (sessionIdForInput() === session) void refreshGuidanceQueue(false);
      }
      return;
    }
    setCancelling(true);
    try {
      prediction.cancelCurrent();
      if (namedSite) await cancelMessage(activeTurn()); else await cancelMessage();
      void refreshGuidanceQueue(false);
    } finally {
      setCancelling(false);
    }
  };

  return (
    <div data-composer data-side-composer={side ? '' : undefined} inert={switchingSession()} aria-busy={switchingSession() || undefined} data-site-model={siteModels.selected() ? "true" : undefined} ref={element => {
      onMount(() => {
        if (side) return;
        const body = element.closest<HTMLElement>('.studio-chat-body');
        if (!body) return;
        const observer = new ResizeObserver(() => {
          body.style.setProperty('--chat-composer-height', `${element.offsetHeight}px`);
        });
        observer.observe(element);
        onCleanup(() => {
          observer.disconnect();
          body.style.removeProperty('--chat-composer-height');
        });
      });
    }} data-running={running()} class="shrink-0 border-t px-3 pb-2 pt-0 backdrop-blur-xl md:px-4" style={{ background: 'var(--composer-background, color-mix(in srgb, var(--tcode-bg) 72%, transparent))', 'border-color': 'var(--tcode-border)' }}>
      <Show when={!side && !namedSite}><GoalModePanel onStatus={setGoalStatus} desktopPermissionMode={desktopPermissionMode()} permissionPending={permissionPending()} controlMount={goalControlMount()} sessionId={sessionIdForInput() || undefined} workspaceId={currentWorkspaceId()} identityKey={composerIdentity()} native={currentHarnessState().runtime_id === 'tcode-native'} onMode={(enabled, guiding) => { setGoalMode(enabled); setGuidingExistingGoal(guiding); }} onSubmitReady={handler => {submitGoalMessage = handler;}} /></Show>
      <div class="composer-resize-row mx-auto flex max-w-6xl items-center gap-2">
        <div role="separator" tabindex="0" aria-label="调整输入区高度" aria-orientation="horizontal"
          aria-valuemin={getTextareaMinHeight()} aria-valuemax={getTextareaMaxHeight()}
          aria-valuenow={Math.round(manualTextareaHeight() ?? getTextareaMinHeight())}
          class="group flex h-5 flex-1 cursor-row-resize touch-none items-center justify-center"
          onPointerDown={startTextareaResize} onDblClick={resetManualTextareaHeight}
          onKeyDown={event=>{
            if (!['ArrowUp','ArrowDown','Home','End'].includes(event.key)) return;
            event.preventDefault();
            if (event.key==='Home') resetManualTextareaHeight();
            else resizeTextareaBy(event.key==='End'?getTextareaMaxHeight():event.key==='ArrowUp'?24:-24);
          }}
          title="向上拖动放大输入区，向下缩小；双击恢复默认；方向键微调">
          <span class={`h-1 w-16 rounded-full ${isTextareaResizing() ? 'bg-[#38bdf8]' : 'bg-[#2a3136] group-hover:bg-[#4d5961]'}`} />
        </div>
        <Show when={manualTextareaHeight() !== null}><button type="button" class="text-[10px]" onClick={resetManualTextareaHeight}>恢复默认高度</button></Show>
      </div>
      <form onSubmit={handleSubmit} class="mx-auto max-w-6xl">
        <Show when={siteDraft.available() && draftBoxOpen()}>
          <siteDraft.Controls id={draftBoxId} close={() => setDraftBoxOpen(false)}/>
        </Show>
        <Show when={editor()} keyed>{local => <LocalDrafts editor={local}
          id={draftBoxId} open={draftBoxOpen()} count={setDraftCount} close={() => setDraftBoxOpen(false)}
          hidden={side ? side.pending() : [...stagedGuidanceItems().map(item => item.id), ...sendingChatDrafts()]}
          append={text => {
            setInput(value => [value, text].filter(Boolean).join('\n\n'));
            queueMicrotask(() => { if (textareaRef) { autoSizeTextarea(textareaRef); textareaRef.focus(); } });
          }}/>}</Show>
        <Show when={side?.attachmentProblem()}>{problem => <p role="alert" class="mb-2 text-sm text-error">{problem()}</p>}</Show>
        <SitePanel models={siteModels} choose={() => openModelMenu?.()} running={running()} />
        <Show when={!running() && (!namedSite || !modelsLoading()) && modelTurnBlock() && !(modelTurnBlock() === 'site' && siteModels.selected())}>
          <div class="mb-2 flex flex-wrap items-center justify-between gap-x-3 rounded-lg border px-3 text-sm"
            style={{ color: 'var(--tcode-text)', 'border-color': 'var(--tcode-border)', background: 'var(--tcode-surface)' }}>
            <span role="status" class="py-2">{modelTurnBlock() === 'subscription' ? boundPause(activeModel()) + '，已暂停发送，草稿已保留。'
              : modelTurnBlock() === 'site' ? siteModels.warning() : modelsLoading() || checkingCatalog() ? '正在确认可用模型…'
              : modelTurnBlock() === 'empty' && siteModels.options().length ? '请在下方选择站点模型，或在「我的模型」中添加服务。'
              : modelLoadError() || catalogFailed() ? '暂时无法加载模型列表。消息草稿已保留，请重试。'
              : modelTurnBlock() === 'empty' && !canManageModels() ? '本站暂未提供对话模型，请联系管理员。'
              : modelTurnBlock() === 'empty' ? (desktop ? '从已授权的订阅、服务器或「我的模型」中选择模型。' : '请先在设置中添加对话模型。')
              : '尚未确认可用模型，请重新加载模型列表。'}</span>
            <Show when={modelTurnBlock() !== 'subscription'} fallback={
              <button type="button" class="min-h-11 shrink-0 font-medium underline underline-offset-4"
                onClick={() => { if (!openSubscriptionUsage?.()) props.onOpenModelSettings?.(); }}>核对订阅</button>
            }>
            <Show when={canManageModels() && !modelsLoading() && !checkingCatalog() && !modelLoadError() && !catalogFailed() && modelTurnBlock() === 'empty'} fallback={
              <button type="button" class="min-h-11 shrink-0 font-medium underline underline-offset-4 disabled:opacity-50" disabled={modelsLoading()} onClick={() => {void siteModels.refresh(); void loadAvailableModels(sessionIdForInput(), true);}}>刷新模型</button>
            }>
              <Show when={props.onOpenModelSettings}>
                <button type="button" class="min-h-11 shrink-0 font-medium underline underline-offset-4"
                  onClick={() => desktop && !namedSite && openModelMenu ? openModelMenu() : props.onOpenModelSettings?.()}>{desktop ? '选择模型来源' : '去设置添加模型'}</button>
              </Show>
            </Show>
            </Show>
          </div>
        </Show>
        <Show when={contextRuntime().contextNotice}>{notice =>
          <Show when={notice().kind !== 'overflow'}>
            <div class="context-notice" role={notice().kind === 'failure' ? 'alert' : 'status'}>
              <span>{notice().text}</span>
              <Show when={notice().kind === 'failure'}>
                <button type="button" disabled={!!compressionBlock()} title={compressionBlock()}
                  onClick={() => void compactCurrent()}>重试压缩</button>
              </Show>
              <button type="button" aria-label="关闭压缩提示"
                onClick={() => sessionStore.setContextNotice(sessionIdForInput() || '')}>关闭</button>
            </div>
          </Show>
        }</Show>
        <Show when={commandFeedback()}><div role="status" class="mb-2 flex items-center justify-between gap-2 text-xs text-[var(--tcode-text-muted)]">
          <span>{commandFeedback()}</span><button type="button" aria-label="关闭命令提示" onClick={() => setCommandFeedback('')}>×</button>
        </div></Show>
        <Show when={roundRef()}><div class="composer-skill-chip">已关联所选实验运行 <button type="button" aria-label="移除运行引用" onClick={() => composerDrafts.update(draftKey(), {roundRef:undefined})}>×</button></div></Show>
        <Show when={selectedSkills().length}><div class="mb-2 flex flex-wrap gap-2">
          <For each={selectedSkills()}>{name => <span data-testid="selected-skill" class="composer-skill-chip">
            <span>${name}</span><button type="button" aria-label={`移除技能 ${name}`} onClick={() => setSelectedSkills(selectedSkills().filter(item => item !== name))}>×</button>
          </span>}</For>
        </div></Show>
        <Show when={structureRefs().length > 0}><div class="mb-2 flex flex-wrap items-center gap-2" aria-label="已加入提问的结构位点">
          <For each={structureRefs()}>{ref => <span class="inline-flex items-center gap-1 rounded-full border border-[#38bdf8]/40 bg-[#38bdf8]/10 px-2 py-1 text-xs text-[#c8ecff]">
            <button type="button" title={`在三维结构中聚焦 ${ref.path} ${ref.chain}:${ref.residue_number}`} onClick={() => window.dispatchEvent(new CustomEvent('tcode-focus-structure-ref', { detail: ref }))}>{ref.label} · {ref.chain || '_'}:{ref.name}{ref.residue_number}{ref.insertion_code}</button>
            <button type="button" aria-label={`移除 ${ref.label}`} onClick={() => setStructureRefs(structureRefs().filter(item => item.id !== ref.id))}>×</button>
          </span>}</For>
        </div></Show>
        <Show when={composerDrafts.get(draftKey()).failed}>
          {(failure) => <div role="alert" class="mb-3 rounded-xl border border-red-500/40 p-3 text-sm text-red-300">
            {failure().error}。内容已保留，可恢复后重试。
            <button type="button" class="ml-2 underline" onClick={() => {
              if (composerDrafts.restoreFailed(draftKey()) === false) setCommandFeedback('已保留两份内容。请先处理当前草稿，再恢复原实验轮次。');
            }}>恢复提交内容</button>
          </div>}
        </Show>
        <Show when={activeWikiPage()}>
          {(page) => (
            <div class="mb-2 flex flex-wrap items-center gap-2 rounded-xl border border-[#a78bfa]/30 bg-[#a78bfa]/8 px-3 py-2">
              <span class="text-[10px] font-semibold uppercase tracking-[0.14em] text-[#c4b5fd]">
                当前 Wiki
              </span>
              <span class="inline-flex min-w-0 items-center gap-1.5 rounded-full border border-[#a78bfa]/30 bg-[#a78bfa]/10 px-2.5 py-1 text-xs text-[#eee8ff]">
                <span class="max-w-[320px] truncate">{page().title}</span>
                <Show when={page().access === 'shared_read_only'}>
                  <span class="text-[9px] text-[#ffc176]">共享只读</span>
                </Show>
                <button
                  type="button"
                  class="rounded-full px-1 text-[#9d8fc2] hover:bg-[#a78bfa]/15 hover:text-white"
                  aria-label={`移除 Wiki 上下文 ${page().title}`}
                  title="从后续对话背景中移除"
                  onClick={() => updateLocalWikiContext(null)}
                  disabled={running()}
                >
                  ×
                </button>
              </span>
              <span class="text-[11px] text-[#9085ad]">只传定位信息；内容由 Agent 按需检索</span>
            </div>
          )}
        </Show>
        <Show when={activeResearchAssets().length > 0}>
          <div class="mb-2 flex flex-wrap items-center gap-2 rounded-xl border border-[#31536a] bg-[#10202a] px-3 py-2">
            <span class="text-[10px] font-semibold uppercase tracking-[0.14em] text-[#8ed5ff]">
              本会话背景资料
            </span>
            <For each={activeResearchAssets()}>
              {(asset) => (
                <span class="inline-flex min-w-0 items-center gap-1.5 rounded-full border border-[#38bdf8]/30 bg-[#38bdf8]/10 px-2.5 py-1 text-xs text-[#c8ecff]">
                  <span class="max-w-[340px] truncate" title={selectedPackLabel(asset, activeResearchAssets())}>{selectedPackLabel(asset, activeResearchAssets())}</span>
                  <button
                    type="button"
                    class="rounded-full px-1 text-[#7fa5b9] hover:bg-[#38bdf8]/15 hover:text-white"
                    aria-label={`移除研究资料 ${selectedPackLabel(asset, activeResearchAssets())}`}
                    title="从后续对话背景中移除"
                    onClick={() => composerDrafts.update(draftKey(), { researchSelection: {
                      workspace: currentWorkspaceId(),
                      assets: activeResearchAssets().filter(item => item.asset_id !== asset.asset_id),
                    } })}
                    disabled={running()}
                  >
                    ×
                  </button>
                </span>
              )}
            </For>
            <span class="text-[11px] text-[#7f9aaa]">自动检索已有索引；过期索引在后台刷新</span>
          </div>
        </Show>
        <Show when={visibleHarnessNotice()}>
          <HarnessSwitchNotice
            state={currentHarnessState()}
            onDismiss={() => setDismissedHandoffNoticeId(
              currentHarnessState().pending_handoff_id || '',
            )}
          />
        </Show>
        <Show when={!side}><InteractionPanel mode="permissions" /></Show>

        <Show when={latestUnappliedGuidance()}>
          {(item) => (
            <div class="mb-2 flex min-w-0 items-center gap-2 px-1 text-xs text-[#ffc176]">
              <div class="min-w-0 flex-1" role="status">
                <div>追加指导未应用，请重新发送。</div>
                <div class="truncate text-[#b8c8d2]" title={item().message}>{item().message}</div>
              </div>
              <button
                type="button"
                class="min-h-11 shrink-0 rounded px-3 text-[#b8c8d2] hover:text-white"
                aria-label="关闭未应用指导提示"
                onClick={() => dismissUnappliedGuidance(item().id)}
              >
                关闭
              </button>
            </div>
          )}
        </Show>
        <Show keyed when={queueSession()}>{id=><QueueEditor session={id} turn={activeTurn()} items={activeGuidanceItems()}
          close={()=>setQueueSession('')} refresh={refreshGuidanceQueue} cancel={handleDeleteGuidance}/>}</Show>
        <Show when={pendingGuidanceGroups().length}>
          <div class="mb-2" role="status">
            <Index each={pendingGuidanceGroups()}>{group => {
              const item = () => group().item;
              const cancelLabel = () => item().mode === 'queue' ? '取消排队' : item().mode === 'steer' ? '取消追加' : '取消发送';
              return <div data-guidance-pending-strip class="guidance-strip">
                <GuidanceLabel mode={item().mode}/>
                <Show when={item().deferred_reason === 'user_paused'}><span>已暂停</span></Show>
                <Show when={guidanceStatusLabel(item().status)}>{status =>
                  <span class="shrink-0">{status()}</span>}
                </Show>
                <span class="min-w-0 flex-1 truncate" title={item().message}>{item().message}</span>
                <Show when={group().count > 1}>
                  <span class="shrink-0">另有 {group().count - 1} 条</span>
                </Show>
                <Show when={!namedSite && !isPhoneWeb() && item().mode === 'queue'}>
                  <button type="button" onClick={() => {
                    setQueueSession(sessionIdForInput() || '');
                    void refreshGuidanceQueue(false);
                  }}>管理队列</button>
                </Show>
                <Show when={guidanceCancellable(item().status)}>
                  <button type="button" disabled={deletingGuidanceIds().has(item().id)}
                    onClick={() => void handleDeleteGuidance(item().id)}
                    title={cancelLabel()} aria-label={cancelLabel()}>
                    {deletingGuidanceIds().has(item().id) ? '取消中' : '取消'}
                  </button>
                </Show>
              </div>;
            }}</Index>
          </div>
        </Show>

        <Show when={attachedFiles().some(file => file.source === 'smart')}>
          <div class="composer-smart-refs" aria-label="本次对话引用" role="group">
            <For each={attachedFiles().filter(file => file.source === 'smart')}>{file =>
              <div class="composer-excerpt composer-smart-ref">
                <details>
                  <summary title={file.name}>{file.name}</summary>
                  <Show when={file.selectionSummary} fallback={<blockquote>{file.content}</blockquote>}>
                    <p>{file.selectionSummary}</p>
                    <Show when={hasContext() && props.onOpenReference && file.referenceTarget?.workspace===currentWorkspaceId() && file.referenceTarget}>
                      {target=><button class="btn btn-sm" type="button" onClick={()=>props.onOpenReference?.(target())}>
                        {target().experiment?'打开实验与分支':'定位来源'}</button>}
                    </Show>
                    <details><summary>查看完整引用</summary><blockquote>{file.content}</blockquote></details>
                  </Show>
                </details>
                <button type="button" title="移除引用" aria-label={`移除引用：${file.name}`}
                  onClick={() => setAttachedFiles(prev => prev.filter(f => f.id !== file.id))}>×</button>
              </div>
            }</For>
          </div>
        </Show>
        <Show when={localContext() && !siteModels.pending()}>
          <LocalJobBar workspace={currentWorkspaceId()} session={sessionIdForInput()!}
            model={activeModel()} siteModel={!!siteModels.selected()}
            disabled={running() || permissionPending() || !!modelTurnBlock() || goalMode()
              || selectedRuntimeId() !== 'tcode-native' || modelChangePending() || runtimeChangePending()}/>
        </Show>
        <Show when={namedSite && attachedFiles().some(file => file.siteRef)}>
          <Show when={mixedSelection()}>{selection =>
            <label class="station-file-use">
              <input type="checkbox" checked={!needsFileReview()}
                onChange={e => setReviewedSelection(e.currentTarget.checked ? selection().key : '')} />
              <bdi title={selection().label}>{selection().label}</bdi>
            </label>
          }</Show>
          <div class="station-chips" aria-label="本轮本站附件">
            <For each={attachedFiles().filter(file => file.siteRef)}>{file =>
              <span><button type="button" class="station-preview" title={file.name} aria-label={`预览附件：${file.name}`}
                onClick={() => sessionStore.requestFilePreview(file.name, {ref: file.siteRef!})}><bdi>{siteFileLabel(file.name, file.siteRef?.kind)}{file.siteRef?.kind === 'artifact_bundle' ? ' · 文件夹' : ''}</bdi></button>
                <button type="button" title="移除附件" aria-label={`移除附件：${file.name}`}
                  onClick={() => setAttachedFiles(prev => prev.filter(x => x.id !== file.id))}>×</button>
              </span>}
            </For>
          </div>
        </Show>
        <Show when={!siteModels.pending()?.files.length && otherFiles().length}>
          <div class="composer-files mb-4 space-y-2" data-site-files={siteModels.selected() ? "true" : undefined}>
            <For each={otherFiles()}>
              {(file) => (
                <Show when={file.excerpt} fallback={<div class="composer-file flex flex-col justify-between gap-3 rounded-2xl border border-[#2a3136] bg-[#13191d] px-4 py-3 md:flex-row md:items-center">
                  <div class="flex min-w-0 flex-1 items-center gap-3">
                    <div class="min-w-0 flex-1">
                      <div class="flex flex-wrap items-center gap-2">
                        <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor" class="h-4 w-4 text-[#8ed5ff]">
                          <path d="M14 2H6c-1.1 0-1.99.9-1.99 2L4 20c0 1.1.9 2 1.99 2H18c1.1 0 2-.9 2-2V8l-6-6Zm2 16H8v-2h8v2Zm0-4H8v-2h8v2Zm-3-5V3.5L18.5 9H13Z" />
                        </svg>
                        <button
                          type="button"
                          class="truncate text-left text-sm font-semibold text-[#8ed5ff] hover:underline"
                          onClick={() => openAttachmentPreview(file)}
                          title="预览文件" aria-label={isPhoneWeb() ? '预览附件：' + file.name : undefined}
                        >
                          {file.name}
                        </button>
                        <span class="rounded-full border border-[#3e484f] bg-[#171c20] px-2 py-1 text-[10px] text-[#9faeb7]">
                          {siteModels.selected() && !file.portableRef
                            ? (isImageAttachment(file) ? '确认后发送选区' : '确认后发送内容')
                            : file.source === 'mention' ? '@ Workspace 文件'
                            : file.mode === 'path' ? '路径模式' : '内容模式'}
                        </span>
                      </div>
                      <Show when={file.path && !isPhoneWeb()}>
                        <div class="mt-1 truncate text-xs text-[#8b949e]">{file.displayPath || (desktop && file.path?.startsWith('@roots/') ? file.name : file.path)}</div>
                      </Show>
                    </div>
                  </div>

                  <div class="flex items-center gap-2">
                    <Show when={!siteModels.selected() && file.source !== 'mention' && !file.portableRef && !isImageAttachment(file)}>
                      <button
                        type="button"
                        class="rounded-full border border-[#3e484f] bg-[#171c20] px-3 py-1.5 text-xs font-semibold text-[#bdc8d1] transition-colors hover:border-[#7bd0ff]/35 hover:text-[#8ed5ff]"
                        onClick={() => switchFileMode(file.id, file.mode === 'path' ? 'content' : 'path')}
                        title="切换附件传递模式" aria-label={isPhoneWeb() ? '切换为' + (file.mode === 'path' ? '内容' : '路径') : undefined}
                      >
                        {isPhoneWeb() ? (file.mode === 'path' ? '路径' : '内容') : '切换为' + (file.mode === 'path' ? '内容' : '路径')}
                      </button>
                    </Show>
                    <button
                      type="button"
                      aria-label={`移除附件：${file.name}`} title={`移除附件：${file.name}`}
                      onClick={() => setAttachedFiles(prev => prev.filter(f => f.id !== file.id))}
                      class="inline-flex h-9 w-9 items-center justify-center rounded-full border border-[#5a2d32] bg-[#2d1418] text-[#ffb6b0] transition-colors hover:bg-[#3a171c]"
                    >
                      <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor" class="h-4 w-4">
                        <path d="M19 6.41 17.59 5 12 10.59 6.41 5 5 6.41 10.59 12 5 17.59 6.41 19 12 13.41 17.59 19 19 17.59 13.41 12Z" />
                      </svg>
                    </button>
                  </div>
                </div>}>
                  {excerpt => <div class="composer-excerpt">
                    <details>
                      <summary>{file.name} <small>{'batch' in excerpt().locator ? '批次快照' : '片段'} · {excerpt().locator.sha256.slice(0, 12)}</small></summary>
                      <small>来自 {sessionStore.sessions().find(item => item.session_id === excerpt().locator.source_session_id)?.title || '同工作区会话'}</small>
                      <blockquote>{file.content}</blockquote>
                      <Show when={excerpt().annotation}><p>批注 · {excerpt().annotation}</p></Show>
                      <small>{'batch' in excerpt().locator ? '发送前会核对登记版本和更正记录。' : '发送前会再核对文件版本。此片段尚未登记为证据。'}</small>
                    </details>
                    <button type="button" aria-label={`移除${'batch' in excerpt().locator ? '批次' : '片段'} ${file.name}`}
                      onClick={() => {
                        setAttachedFiles(prev => prev.filter(f => f.id !== file.id));
                        setCommandFeedback('');
                      }}>×</button>
                  </div>}
                </Show>
              )}
            </For>
          </div>
        </Show>

        <Show when={sketchSessionId()}>
          <SketchPanel onClose={() => setSketchSessionId('')} onComplete={attachSketch} />
        </Show>
        <Show when={showUpload()}>
          <div id={uploadPanelId} data-station-upload={namedSite || undefined} role="region" aria-label="上传附件" class="mb-4 rounded-2xl border border-[#2a3136] bg-[#13191d] p-4">
            <div class="mb-3 flex items-center justify-between gap-3">
              <span class="text-sm font-semibold" style={{ color:'var(--tcode-text)' }}>上传附件</span>
              <button type="button" class="composer-upload-close" onClick={() => setShowUpload(false)} aria-label="关闭上传区域">
                <svg aria-hidden="true" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="m6 6 12 12M18 6 6 18" /></svg>关闭
              </button>
            </div>
            <FileUpload
              sitePreview={!!siteModels.selected()}
              allowFolders={!side && !siteModels.selected()}
              sessionId={side?.id()}
              disabled={!!side && (side.sending() || running() || !side.active())}
              onUploadingChange={side?.onUploading}
              onReview={setReviewingFiles}
              onSiteAttachments={(entries, complete) => {
                const current = attachedFiles();
                const incoming = entries.filter(e => !current.some(f => sameSiteObject(f.siteRef, e.ref)));
                if (current.filter(f => f.siteRef).length + incoming.length > MAX_STATION_ATTACHMENTS ||
                    incoming.some(e => current.some(f => f.siteRef && e.name === f.name))) {
                  setCommandFeedback(`一次可添加 ${MAX_STATION_ATTACHMENTS} 个不同名的本站附件，请移除同名或多余附件。`);
                  return;
                }
                setAttachedFiles([...current, ...incoming.map(({name, ref}) => ({
                  id: generateId(), name, siteRef: ref, mode: 'path' as const, sessionId: sessionIdForInput() || '',
                }))]);
                if (complete) setShowUpload(false);
              }}
              onUpload={async (files: UploadedFile[], failed) => {
                const newFiles = files.map(uploadedFile => ({
                  id: generateId(),
                  name: uploadedFile.filename,
                  path: uploadedFile.path,
                  file: uploadedFile.file,
                  uploadSha256: uploadedFile.uploadSha256,
                  mode: 'path' as const,
                  source: 'upload' as const,
                  sessionId: uploadedFile.sessionId,
                  portableRef: uploadedFile.artifactRef || uploadedFile.bundleRef,
                }));
                setAttachedFiles(prev => [...prev, ...newFiles]);
                if (newFiles.length && !failed && (isPhoneWeb() || newFiles.some(hasThumbnail) || namedSite || siteModels.selected() || desktopPrincipal())) setShowUpload(false);
              }}
            />
          </div>
        </Show>

        <Show when={lastSideQuestionResult()}>
          {(item) => (
            <div class="mb-4 rounded-2xl border border-[#7b61ff]/28 bg-[#18122a] px-4 py-3">
              <div class="flex flex-wrap items-center justify-between gap-3">
                <div class="min-w-0">
                  <div class="text-xs font-semibold uppercase tracking-[0.16em] text-[#c7b8ff]">
                    {item().displayName} · {item().sessionId}
                  </div>
                  <div class="mt-1 line-clamp-1 text-[11px] text-[#b7acd9]">
                    旁支已创建：{item().prompt}
                  </div>
                </div>
                <div class="flex items-center gap-2">
                  <button
                    type="button"
                    class="rounded-full border border-[#7b61ff]/35 bg-[#7b61ff]/14 px-3 py-1.5 text-xs font-semibold text-[#d8ceff]"
                    onClick={() => openSideChatWorkspace({
                      parentSessionId: sessionIdForInput() || '',
                      sessionId: item().sessionId,
                    })}
                    title="打开旁支聊天"
                  >
                    打开旁支
                  </button>
                  <button
                    type="button"
                    class="rounded-full border border-[#4b3a77] bg-[#211933] px-3 py-1.5 text-xs font-semibold text-[#c7b8ff]"
                    onClick={() => setLastSideQuestionResult(null)}
                    title="关闭提示"
                  >
                    关闭
                  </button>
                </div>
              </div>
            </div>
          )}
        </Show>

        <Show when={stagedGuidanceItems().length > 0}>
          <div
            data-guidance-staging
            class="mb-2 overflow-hidden rounded-xl border"
            style={{ background: 'color-mix(in srgb, var(--tcode-surface) 90%, transparent)', 'border-color': 'var(--tcode-border)' }}
            aria-label="待确认的追加指导"
          >
            <For each={stagedGuidanceItems()}>
              {(item, index) => (
                <div class="flex min-w-0 items-center gap-2 px-2.5 py-2" classList={{ 'border-t': index() > 0 }} style={{ 'border-color': 'var(--tcode-border)' }}>
                  <span class="shrink-0 rounded-md bg-[#38bdf8]/10 px-2 py-1 text-[10px] font-semibold text-[#8ed5ff]">
                    暂存 · 未发送
                  </span>
                  <span class="min-w-0 flex-1 truncate text-xs" style={{ color: 'var(--tcode-text-muted)' }} title={item.text}>
                    {item.text}
                  </span>
                  <button
                    type="button"
                    data-testid="confirm-staged-guidance"
                    class="inline-flex shrink-0 items-center gap-1 rounded-md px-2.5 py-1.5 text-xs font-semibold text-[#8ed5ff] transition-colors hover:bg-[#38bdf8]/12 active:translate-y-px disabled:cursor-wait disabled:opacity-50"
                    disabled={Boolean(guidanceSubmittingId())}
                    onClick={() => void handleGuideSubmit(item.mode, item)}
                    title="现在追加到运行中的任务"
                  >
                    <StudioGlyph name="steer" size={15}/>
                    {guidanceSubmittingId() === item.id ? '追加中' : '追加'}
                  </button>
                  <button
                    type="button"
                    class="shrink-0 rounded-md px-2 py-1.5 text-xs transition-colors hover:bg-white/5"
                    style={{ color: 'var(--tcode-text-muted)' }}
                    disabled={Boolean(guidanceSubmittingId())}
                    onClick={() => {
                      const local = editor(), ticket = stagedTickets.get(item.id);
                      composerDrafts.restoreStagedGuidance(draftKey(), item.id);
                      if (local && ticket) {
                        void local.flush().then(() => local.settle(ticket, 'discard')).catch(() => {});
                        stagedTickets.delete(item.id);
                      }
                      queueMicrotask(() => {
                        textareaRef?.focus();
                        if (textareaRef) autoSizeTextarea(textareaRef);
                      });
                    }}
                    title="退回输入框继续编辑"
                  >
                    编辑
                  </button>
                </div>
              )}
            </For>
          </div>
        </Show>

        <ComposerInputCard compact={isMinimalComposer()}>
          <Show when={!siteModels.pending()?.files.length}>
            <ChatImages images={thumbnails()} workspaceId={currentWorkspaceId()} sideSessionId={side?.id()}
              disabled={!!side && side.blocked()}
              onRemove={file => setAttachedFiles(prev => prev.filter(f => f.id !== file.id))}/>
          </Show>
          <div class="relative">
            <ComposerTextArea
              disabled={switchingSession() || !!side?.sending()}
              ref={element => { textareaRef = element; }}
              value={input()}
              onInput={handleInput}
              onKeyDown={handleKeyDown}
              onClick={handleTextareaClick}
              onComposition={setComposing}
              label={side ? "侧聊问题" : "消息输入"}
              placeholder={hasContext() ? '输入消息，@ 引用会话或文件，/ 打开命令' : '输入消息，@ 引用文件，/ 打开命令'}
              compact={isMinimalComposer()}
              prediction={prediction}
              onAccept={(text, element) => {
                inputHistoryState = { index: -1, draft: '' };
                setInput(text);
                autoSizeTextarea(element);
              }}
            />

            <Show when={isFileMentionMenuOpen()}>
              <div ref={fileMentionMenu} class="absolute bottom-full left-0 right-0 z-30 mb-3 overflow-hidden rounded-2xl border border-[#2a3136] bg-[#13191d] shadow-[0_20px_40px_rgba(0,0,0,0.28)]">
                <div class="flex items-center justify-between gap-3 border-b border-[#2a3136] bg-[#0f1418] px-4 py-3">
                  <span class="text-[11px] uppercase tracking-[0.18em] text-[#8b949e]">
                    @ 工作区引用
                  </span>
                  <span class="text-[10px] text-[#6f7d87]">↑↓ 选择 · Enter 引用 · Esc 关闭</span>
                </div>
                <Show when={hasContext()}><div class="flex gap-1 overflow-x-auto p-2">
                  <For each={categories.filter(tab=>tab!=='实验与分支' || researchLink(sessionForInput()))}>{tab => <button type="button" aria-pressed={category() === tab}
                    class="shrink-0 rounded px-2 py-1 text-xs aria-pressed:bg-sky-800"
                    onMouseDown={e=>e.preventDefault()} onClick={()=>selectCategory(tab)}>{tab}</button>}</For>
                </div></Show>
                <div
                  ref={setFileMentionListRef}
                  class="tcode-scrollbar max-h-[272px] overflow-y-auto py-2"
                >
                  <Show when={fileMentionLoading()}>
                    <div class="px-4 py-4 text-xs text-[#9faeb7]">正在搜索当前 Workspace...</div>
                  </Show>
                  <Show when={!fileMentionLoading() && Boolean(fileMentionError())}>
                    <div role="status" class="px-4 py-4 text-xs">{fileMentionError()}</div>
                  </Show>
                  <Show when={!fileMentionLoading() && !fileMentionError() && fileMentionItems().length === 0}>
                    <div class="px-4 py-4 text-xs text-[#9faeb7]">没有匹配的结果</div>
                  </Show>
                  <For each={fileMentionItems()}>
                    {(item, index) => (
                      <button
                        type="button"
                        data-file-mention-index={index()}
                        class={`h-16 w-full px-4 py-3 text-left transition-colors ${index() === highlightedFileMentionIndex() ? 'bg-[#182027]' : 'hover:bg-[#171f24]'}`}
                        onMouseEnter={() => setHighlightedFileMentionIndex(index())}
                        onMouseDown={event => event.preventDefault()}
                        onClick={() => applyFileMention(item)}
                      >
                        <div class="flex items-center justify-between gap-4">
                          <div class="min-w-0 flex-1">
                            <div class="truncate text-sm font-semibold text-[#e6edf3]">{item.name}</div>
                            <div class="mt-1 truncate font-mono text-[11px] text-[#8b949e]">{item.type === 'reference' ? item.display_path : item.display_path || item.path}</div>
                          </div>
                          <div class="flex shrink-0 items-center gap-2 text-[10px] text-[#6f7d87]">
                            <span>{item.type === 'reference' ? item.label : item.origin === 'project' ? '项目文件' : item.origin === 'uploaded' ? '已上传' : '新产物'}</span>
                            <span>{item.type === 'file' ? formatMentionFileSize(item.size) : ''}</span>
                          </div>
                        </div>
                      </button>
                    )}
                  </For>
                </div>
              </div>
            </Show>

            <Show when={showCommandMenu()}>
              <SlashCommandMenu title={commandView() === 'models' ? '选择模型' : commandView() === 'skills' ? '选择 Skill' : commandView() === 'help' ? '命令帮助 · 选择条目执行' : '命令与 Skills'}
                query={commandQuery()} secondary={commandView() !== 'commands'} items={filteredPluginCommands()}
                index={highlightedCommandIndex()} loading={commandView() === 'skills' ? skillsLoading() : commandView() === 'models' ? modelsLoading() : false}
                error={commandView() === 'models' ? modelLoadError() : commandView() === 'skills' ? skillsError() : ''}
                onQuery={query => { setCommandQuery(query); setHighlightedCommandIndex(0); }} onHighlight={setHighlightedCommandIndex}
                onSelect={applyPluginCommand} onBack={() => { setCommandView('commands'); setCommandQuery(''); setHighlightedCommandIndex(0); textareaRef?.focus(); }}
                onKeyDown={handleCommandKeys} onManageSkills={commandView() === 'skills' ? () => { closeCommandMenu(); props.onOpenSkills?.(); } : undefined} />
            </Show>
          </div>

          <div class="composer-config-row">
            <Show when={!side}><details class="composer-goal-slot" ref={element => onMount(() => {
              const pane = element.closest('.composer-input-card')!;
              let compact: boolean | undefined;
              const observer = new ResizeObserver(([entry]) => {
                const next = entry.contentRect.width <= 620;
                if (next !== compact) element.open = !next;
                compact = next;
              });
              observer.observe(pane);
              const dismiss = (event: PointerEvent) => {
                if (compact && element.open && !element.contains(event.target as Node)) element.open = false;
              };
              const escape = (event: KeyboardEvent) => {
                if (compact && element.open && event.key === 'Escape') {
                  element.open = false;
                  element.querySelector('summary')?.focus();
                }
              };
              document.addEventListener('pointerdown', dismiss);
              element.addEventListener('keydown', escape);
              onCleanup(() => {
                observer.disconnect();
                document.removeEventListener('pointerdown', dismiss);
                element.removeEventListener('keydown', escape);
              });
            })}>
              <summary aria-label={goalStatus() ? `展开目标模式，${goalStatus()}` : "展开目标模式"} title="目标模式">{goalStatus() || (goalMode() ? "发送目标" : "目标")}</summary>
              <div ref={setGoalControlMount} class="composer-goal-control" />
            </details></Show>
            <ExecutionSettings side={side}
              agents={side ? () => [{name:side.agentName(),description:'',mode:'primary'}] : agents}
              agentPending={agentChangePending}
              goalMode={goalMode}
              guidingGoal={guidingExistingGoal}
              handleAgentChange={handleAgentChange}
              handleReasoningEffortChange={handleReasoningEffortChange}
              runtime={{selected:selectedRuntimeId,available:side ? () => [{runtime_id:'tcode-native',display_name:'BenchThread',enabled:true,available:true}] : runtimeOptions,error:runtimeLoadError,pending:runtimeChangePending,onChange:handleRuntimeChange}}
              model={{selected:activeModel,available:allModels,visible:visibleModelOptions,loading:modelsLoading,sites:siteModels.groups,
                reasoning:siteModels.reasoning,
                desktopScope:() => !!siteModels.scope(),scope:siteModels.scope,onManage:props.onOpenModelSettings,
                onBoundPending:setModelChangePending,
                onBoundChanged:(ref)=>{
                  if (!side && selectedRuntimeId()==='tcode-native') setSelectedModel(ref);
                  window.dispatchEvent(new Event('tcode:model-source-changed'));
                },
                onMenuReady:open => { openModelMenu = open; },
                hasDetails:() => !!siteModels.selected() && !managedModel(siteModels.selected()) && !siteModels.blocked() && !siteModels.pending(),
                showDetails:siteModels.details, toggleDetails:() => siteModels.showDetails(v => !v), error:modelLoadError,pending:modelChangePending,onChange:handleModelChange,onRefresh:()=>{void siteModels.refresh(); if(!modelsLoading()) void loadAvailableModels(sessionIdForInput(), true);}}}
            />
          </div>
          <Show when={permissionBridge && currentHarnessState().runtime_id === 'tcode-native' && sessionIdForInput()}>
            <Show when={permissionModeError()}>
              <div class="flex flex-wrap items-center gap-x-2 text-xs text-[var(--tcode-text-muted)]">
                <span role="status">{permissionModeError()}</span>
                <button type="button" class="min-h-8 rounded px-1 text-[var(--tcode-primary)] underline focus-visible:outline" onClick={() => setPermissionRefresh(n => n + 1)}>重新读取权限</button>
              </div>
            </Show>
            <Show when={!goalMode() && activeDesktopPermissionMode()}>
              {active => <Show when={permissionPending() || active() !== desktopPermissionMode()}>
                <p role="status" data-desktop-permission-turn class="px-1 py-1 text-xs text-[var(--tcode-text-muted)]">
                  当前轮 <span classList={{ 'text-[var(--tcode-danger)]': active() === 'full' }}>{permissionLabels[active()]}</span>
                  {' · 下一轮 '}{permissionPending() ? '权限待确认' : permissionLabels[desktopPermissionMode()!]}
                </p>
              </Show>}
            </Show>
            <Show when={goalMode() && (desktopPermissionMode() === 'full' || desktopPermissionMode() === 'review')}>
              <p class="px-1 py-1 text-xs text-[var(--tcode-text-muted)]">目标模式的执行操作仍需在「结果审查」中批准。</p>
            </Show>
          </Show>
          <div class="composer-toolbar">
            <div class="composer-tools-left">
              <ComposerAttachmentButton open={showUpload()} disabled={!!side && (side.blocked() || running())} controls={uploadPanelId} onClick={() => {
                if (siteModels.pending()) siteModels.settle();
                setPhoneOptions(false);
                setDraftBoxOpen(false);
                setShowUpload(!showUpload());
              }} />
              <Show when={isPhoneWeb()}><button type="button" class="mobile-options" aria-label="模型和更多选项" aria-expanded={phoneOptions()}
                onClick={() => {
                  setShowUpload(false);
                  setDraftBoxOpen(false);
                  setPhoneOptions(open => !open);
                }}><StudioGlyph name="range" size={21}/></button></Show>
              <button
                type="button"
                onClick={() => setSketchSessionId(sessionIdForInput() || '')}
                disabled={!sessionIdForInput() || (!!side && (side.blocked() || running()))}
                class="inline-flex h-10 w-10 shrink-0 items-center justify-center rounded-full border border-[#3e484f] bg-[#171c20] text-[#bdc8d1] transition-colors hover:border-[#7bd0ff]/35 hover:text-[#8ed5ff] disabled:opacity-40"
                title="绘制草图"
                aria-label="绘制草图"
              >
                <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" class="h-6 w-6"><path d="M3 17C8 10 13 2 15 4S5 20 10 20s9-14 11-10-5 8-1 9" /></svg>
              </button>
              <Show when={editor() || siteDraft.available()}>
                <DraftBoxButton id={draftBoxId} open={draftBoxOpen()} count={namedSite ? siteDraft.count() : draftCount()} toggle={() => {
                  if (siteModels.pending()) siteModels.settle();
                  setPhoneOptions(false);
                  setShowUpload(false);
                  if (namedSite && !draftBoxOpen()) void siteDraft.refresh();
                  setDraftBoxOpen(value => !value);
                }}/>
              </Show>
              <Show when={desktop && !namedSite && selectedRuntimeId() === 'tcode-native'}>
                <SubscriptionUsage ready={show => { openSubscriptionUsage = show; }}
                  onManage={() => props.onOpenModelSettings?.()}/>
              </Show>
              <span class="composer-key-hint">{goalMode() ? (guidingExistingGoal() ? '回车补充指导' : '回车发送目标') : running() ? (side || siteModels.selected() ? '正在回复' : '回车暂存') : '回车发送'}</span>
              <Show when={!composerCollapsed()}>
                <span class="composer-inline-hint">Shift+回车换行</span>
              </Show>
              <Show when={!side && running() && !goalMode()}>
                <Show when={!composerCollapsed()}>
                  <span class="composer-inline-hint">Alt+回车单独提问</span>
                </Show>
              </Show>
            </div>

            <div class="composer-tools-right">
              <Show keyed when={selectedRuntimeId() === 'tcode-native' && !siteModels.selected() && sessionIdForInput()}>
                <Show when={usage()}>{value =>
                  <ContextMeter usage={value()} phase={contextRuntime().contextPhase}
                    disabledReason={compressionBlock()} onCompact={() => void compactCurrent()} />
                }</Show>
              </Show>
              <Show when={permissionBridge && currentHarnessState().runtime_id === 'tcode-native'}>
                <select
                  aria-label="权限模式"
                  title={permissionModeError() || permissionDescriptions[desktopPermissionMode() ?? 'ask']}
                  class="h-10 rounded-full border border-[#3e484f] bg-[#171c20] px-3 text-sm font-medium"
                  style={{ color: desktopPermissionMode() === 'full' ? 'var(--tcode-danger)' : undefined }}
                  classList={{ 'text-[#bdc8d1]': desktopPermissionMode() !== 'full' }}
                  value={desktopPermissionMode() ?? ''}
                  onChange={(event) => {
                    const mode = event.currentTarget.value as DesktopPermissionMode;
                    event.currentTarget.value = desktopPermissionMode() ?? '';
                    void updateDesktopPermissionMode(mode);
                  }}
                  disabled={!sessionIdForInput() || permissionPending()}
                >
                  <option value="" disabled>{permissionModeError() ? '权限未确认' : permissionModeLoading() ? '正在读取权限' : '权限待确认'}</option>
                  <option value="ask">请求批准</option>
                  <option value="review">代我审批</option>
                  <option value="full">完全访问</option>
                </select>
              </Show>
            <Show
              when={running()}
              fallback={
                <ComposerSendButton compact={isMinimalComposer()} sending={side?.sending()}
                  disabled={
                    phoneOffline() || switchingSession() || needsFileReview() || compactPending() || Boolean(modelTurnBlock())
                    || reviewingFiles() || Boolean(siteModels.pending()) || side?.blocked() || !!side?.attachmentProblem()
                    || permissionPending()
                    || agentChangePending()
                    || runtimeChangePending()
                    || modelChangePending()
                    || (!input().trim() && attachedFiles().length === 0)
                  }
                />
              }
            >
              <RunningActions chatOnly={!!side || !!siteModels.selected()} phone={isPhoneWeb()} expanded={phoneOptions()} compact={isMinimalComposer() || isPhoneWeb()} empty={!input().trim() && attachedFiles().length === 0}
                goal={goalMode()} busy={runtimeChangePending() || modelChangePending()} asking={askingSideQuestion()}
                reason={turnReason()}
                stopReason={side ? undefined : isPhoneWeb() || cloudWorkspace() ? phoneOffline() ? '网络恢复后再试' : !replyId() ? '当前没有可停止的回复' : undefined : turnReason()}
                queueDisabled={permissionPending() || !!turnReason()} cancelling={side ? side.stopping() : cancelling()}
                sideReason={namedSite ? '本站暂未开放侧聊' : undefined}
                ask={side || namedSite || phoneOffline() ? undefined : () => void handleSideQuestionSubmit()}
                queue={() => void handleGuideSubmit('queue')} cancel={handleCancel}/>
            </Show>
            </div>
          </div>
        </ComposerInputCard>

        <Show when={!composerCollapsed()}>
          <div class="composer-footer-hint mt-3 hidden text-center text-xs text-[#8b949e] sm:block">
            {goalMode() ? '从聊天框发送目标或补充指导；暂停、恢复与停止请使用目标状态入口。' : running()
              ? side || siteModels.selected() ? (side || namedSite ? '请在回复结束后发送下一条消息。' : '回复结束后可继续对话，也可以在旁支单独提问。')
                : '回车只暂存，点击“追加”才发送。单独提问不改变主任务，排队消息在本轮结束后处理。'
              : '按回车发送消息，Shift+回车换行。'}
          </div>
        </Show>
      </form>
    </div>
  );
}
