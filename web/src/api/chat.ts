/** Chat sockets, streaming messages, guidance and interaction state. */
import { activeHistory } from './rowSync';
import { notifyQueueChange, reportPausedQueue } from './queueSync';
import { untrack } from 'solid-js';
import { confirmModelSwitch } from '../utils/modelSwitchNotice';
import { AGENT_EVENTS_PROTOCOL_VERSION } from '../protocol/generated';
import { namedSite, siteSocket } from '../siteSession';
import { runtimeWebSocketAdapter } from '../protocol/websocketAdapter';
import { shouldAcceptResponseModel } from '../components/composer/modelSelection';
import { browserLiveStore } from '../stores/browserLive';
import { composerIdentity } from '../stores/composer';
import {
  sanitizeMessageVerification,
  sanitizeToolCall,
  sessionStore,
  type Message,
  type QuestionRequest,
  type ToolCall,
} from '../stores/session';
import {
  chatSocketCloseStatusText,
  classifyChatSocketClose,
  isForegroundChatRunning,
  shouldAdoptSocketSession,
  type ChatSocketCloseDisposition,
} from '../utils/chatSocketLifecycle';
import { sanitizeMessageContentBlocks } from '../utils/contentBlocks';
import { generateId } from '../utils/id';
import { matchesReceiptHistory, mergeAndStabilizeVisibleMessages, stabilizeMessages } from '../utils/messageSnapshots';
import {
  agentEventDisplayMessage,
  agentEventStatusText,
  contextCompactionStatusText,
  formatAgentRunError,
  llmProgressStatusText,
  outcomeValidationStatusText,
  outcomeVerificationSummary,
  processNoteStatusText,
  streamHeartbeatStatusText,
} from '../utils/runStatus';
import { toolDisplayLabel } from '../utils/userFacingLabels';
import { resolveExecutionAgentName } from '../utils/teamRegistry';
import { invalidateWorkflowRunCache } from './cache';
import type { WorkspaceFileRef } from './files';
import type {
  PermissionRequestEvent,
  QuestionRequestEvent,
  QuestionTimeoutEvent,
  ToolResultEvent,
  ToolUsingEvent,
  UsageStatusEvent,
} from './generated/protocol';
import { getSession, getSessionUsageSummary } from './sessions';

const API_BASE = '';

let activeWs: WebSocket | null = null;
let activeWsSessionId: string | null = null;
const activeChatSockets = new Map<string, WebSocket>();
// A TCP connection may stay OPEN long after the server finished the turn.
// Use the existing status poll, never a second message or a second socket.
const siteStreams = new WeakMap<WebSocket, { last: number; idle: number; reconcile: () => Promise<void> }>();
const activeChatRejects = new Map<string, (reason?: any) => void>();
const cancelRequestedSessions = new Set<string>();
const pendingGuidanceCounts = new Map<string, number>();
const pendingGuidanceInterrupts = new Map<string, boolean>();
const workflowBackgroundSessions = new Set<string>();
const supersededModelMessages = new Set<string>();
const latestModelStreamEpochs = new Map<string, number>();

function backgroundContinuationStatusText(hasBackground: boolean, hasGuidance: boolean, interruptGuidance = false): string {
  if (hasBackground) {
    return '后台编排继续执行中...';
  }
  if (hasGuidance) {
    return interruptGuidance ? '等待人工指导接入...' : '等待排队指导执行...';
  }
  return '';
}

function setPendingGuidanceCount(sessionId: string, count: number) {
  const normalized = Math.max(0, Number(count || 0));
  if (!sessionId) return;
  if (normalized <= 0) {
    pendingGuidanceCounts.delete(sessionId);
    return;
  }
  pendingGuidanceCounts.set(sessionId, normalized);
}

function getPendingGuidanceCount(sessionId: string): number {
  if (!sessionId) return 0;
  return Math.max(0, Number(pendingGuidanceCounts.get(sessionId) || 0));
}

function setPendingGuidanceInterrupt(sessionId: string, interrupt: boolean) {
  if (!sessionId) return;
  pendingGuidanceInterrupts.set(sessionId, Boolean(interrupt));
}

function getPendingGuidanceInterrupt(sessionId: string): boolean {
  if (!sessionId) return false;
  return Boolean(pendingGuidanceInterrupts.get(sessionId));
}

function updatePendingGuidanceMeta(
  sessionId: string,
  count: number,
  guidanceWorkerActive: boolean,
  interrupt: boolean,
) {
  setPendingGuidanceCount(sessionId, count);
  if (count > 0 || guidanceWorkerActive) {
    setPendingGuidanceInterrupt(sessionId, interrupt);
    return;
  }
  pendingGuidanceInterrupts.delete(sessionId);
}

function stableStringify(value: any): string {
  if (Array.isArray(value)) {
    return `[${value.map((item) => stableStringify(item)).join(',')}]`;
  }
  if (value && typeof value === 'object') {
    const entries = Object.entries(value as Record<string, any>)
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([k, v]) => `${JSON.stringify(k)}:${stableStringify(v)}`);
    return `{${entries.join(',')}}`;
  }
  return JSON.stringify(value);
}

// A pending connection already owns the new turn. An earlier idle snapshot
// must not reset its running state while the WebSocket handshake is in flight.
function isActiveChatSocket(socket?: WebSocket): boolean {
  return Boolean(socket && (socket.readyState === WebSocket.CONNECTING || socket.readyState === WebSocket.OPEN));
}

export function hasActiveChatSocket(sessionId?: string): boolean {
  if (sessionId) return isActiveChatSocket(activeChatSockets.get(sessionId));
  return Array.from(activeChatSockets.values()).some(isActiveChatSocket);
}

function unregisterChatSocket(socket: WebSocket) {
  siteStreams.delete(socket);
  for (const [sessionId, candidate] of activeChatSockets.entries()) {
    if (candidate === socket) activeChatSockets.delete(sessionId);
  }
  if (activeWs === socket) {
    activeWs = null;
    activeWsSessionId = null;
  }
}

export function mergeToolCalls(existing: ToolCall[] = [], incoming: ToolCall[] = []): ToolCall[] {
  const merged = existing
    .map((toolCall) => sanitizeToolCall(toolCall))
    .filter((toolCall): toolCall is ToolCall => toolCall !== null);

  for (const rawToolCall of incoming) {
    const tc = sanitizeToolCall(rawToolCall);
    if (!tc) continue;

    const idx = merged.findIndex((x) => {
      if (tc.call_id && x.call_id) return x.call_id === tc.call_id;
      return (
        x.tool_name === tc.tool_name &&
        stableStringify(x.arguments || {}) === stableStringify(tc.arguments || {})
      );
    });

    if (idx >= 0) {
      const nextArguments = Object.keys(tc.arguments || {}).length > 0
        ? tc.arguments
        : (merged[idx].arguments || {});
      const currentState = String(merged[idx].state || '');
      const incomingState = String(tc.state || '');
      const currentIsTerminal = ['completed', 'error', 'skipped', 'interrupted'].includes(currentState);
      const incomingIsActive = ['pending', 'running'].includes(incomingState);
      merged[idx] = {
        tool_name: tc.tool_name || merged[idx].tool_name,
        arguments: nextArguments,
        call_id: tc.call_id || merged[idx].call_id,
        state: currentIsTerminal && incomingIsActive
          ? merged[idx].state
          : (tc.state || merged[idx].state),
        output: tc.output ?? merged[idx].output,
        error: tc.error ?? merged[idx].error,
        metadata: {
          ...(merged[idx].metadata || {}),
          ...(tc.metadata || {}),
        },
      };
    } else {
      merged.push(tc);
    }
  }

  return merged;
}

function isAssistantPlaceholder(message?: Message): boolean {
  return message?.role === 'assistant' && !message.content?.trim()
    && !message.tool_calls?.length && !message.process_notes?.length && !message.content_blocks?.length;
}

/** A silent tool request can start before any assistant text has arrived. */
export function applyAssistantToolEvent(messages: Message[], messageId: string, tool: ToolCall): Message[] {
  const updated = [...messages];
  let index = messageId ? updated.findIndex(item => item.id === messageId) : -1;
  // Preloaded tools can report their user parent ID. Never give an
  // assistant the user's ID or attach a late receipt to unrelated prose.
  if (index >= 0 && updated[index].role !== 'assistant') {
    messageId = '';
    index = -1;
  }
  if (index < 0 && !messageId) {
    for (let i = updated.length - 1; i >= 0 && updated[i].role !== 'user'; i--) {
      if (updated[i].role !== 'assistant') continue;
      if (index < 0) index = i;
      if (tool.call_id && updated[i].tool_calls?.some(call => call.call_id === tool.call_id)) {
        index = i;
        break;
      }
    }
  }
  if (index < 0 && isAssistantPlaceholder(updated[updated.length - 1])) {
    index = updated.length - 1;
    updated[index] = { ...updated[index], id: messageId || updated[index].id };
  }
  if (index < 0) {
    index = updated.length;
    updated.push({ id: messageId || generateId(), role: 'assistant', content: '', created_at: Date.now() });
  }
  const target = updated[index];
  updated[index] = { ...target, tool_calls: mergeToolCalls(target.tool_calls, [tool]) };
  return updated;
}

function normalizeSubagentFinalResponse(value: string): string {
  return String(value || '').replace(/^✅\s*最终回答:\s*/, '').trim();
}

function hasMatchingSubagentAssistantResponse(sessionId: string, responseText: string): boolean {
  const normalizedResponse = normalizeSubagentFinalResponse(responseText);
  if (!sessionId || !normalizedResponse) return false;

  return sessionStore.getSubagentChats(sessionId).some((entry) => {
    if (entry.role !== 'assistant') return false;
    return normalizeSubagentFinalResponse(entry.content) === normalizedResponse;
  });
}

function markLastAssistantCancelled() {
  sessionStore.setMessages(prev => {
    const updated = [...prev];
    const last = updated[updated.length - 1];
    if (!last || last.role !== 'assistant') return updated;

    const current = (last.content || '').trim();
    if (!current) {
      updated[updated.length - 1] = {
        ...last,
        content: '已中止',
      };
      return updated;
    }

    if (!current.includes('已中止')) {
      updated[updated.length - 1] = {
        ...last,
        content: `${last.content}\n\n[已中止]`,
      };
    }

    return updated;
  });
}

function getSessionMessagesSnapshot(targetSessionId: string): Message[] {
  if (!targetSessionId) return [];
  if (sessionStore.currentSessionId() === targetSessionId) {
    return [...sessionStore.messages()];
  }
  const session = sessionStore.sessions().find((item) => item.session_id === targetSessionId);
  return Array.isArray(session?.messages) ? [...session!.messages] : [];
}

function writeSessionMessages(targetSessionId: string, nextMessages: Message[]) {
  if (!targetSessionId) return;
  sessionStore.setSessions(prev => {
    const idx = prev.findIndex((item) => item.session_id === targetSessionId);
    if (idx < 0) return prev;
    const next = [...prev];
    next[idx] = {
      ...next[idx],
      messages: nextMessages,
      updated_at: Date.now(),
    };
    return next;
  });
  if (sessionStore.currentSessionId() === targetSessionId) {
    sessionStore.setMessages(nextMessages);
  }
}

function updateSessionMessages(
  targetSessionId: string,
  updater: (messages: Message[]) => Message[],
) {
  const base = getSessionMessagesSnapshot(targetSessionId);
  writeSessionMessages(targetSessionId, updater(base));
}

/** Socket replay, side-chat SSE and history can carry the same durable note. */
export function receiveSideChatRelay(sessionId: string, note: Message) {
  if (!sessionId || !note?.id || note.role !== 'user' || !note.metadata?.side_chat_source?.session_id) return;
  const current = getSessionMessagesSnapshot(sessionId);
  if (current.some(item => item.id === note.id)) return;
  const created = Number(note.created_at);
  writeSessionMessages(sessionId, [...current, {...note, created_at: created < 1e12 ? created * 1000 : created}]);
}

function markLastAssistantCompleted(targetSessionId: string) {
  updateSessionMessages(targetSessionId, (previous) => {
    const messages = [...previous];
    let index = messages.length - 1;
    while (index >= 0 && messages[index].role !== 'assistant') index -= 1;
    if (index < 0) return messages;
    const message = messages[index];
    messages[index] = {
      ...message,
      metadata: { ...(message.metadata || {}), completed_at: Date.now() },
    };
    return messages;
  });
}

function markLastAssistantCancelledForSession(targetSessionId: string) {
  updateSessionMessages(targetSessionId, (prev) => {
    const updated = [...prev];
    const last = updated[updated.length - 1];
    if (!last || last.role !== 'assistant') return updated;

    const current = (last.content || '').trim();
    if (!current) {
      updated[updated.length - 1] = {
        ...last,
        content: '已中止',
      };
      return updated;
    }

    if (!current.includes('已中止')) {
      updated[updated.length - 1] = {
        ...last,
        content: `${last.content}\n\n[已中止]`,
      };
    }

    return updated;
  });
}

function markLastAssistantErrorForSession(targetSessionId: string, errorText: string, expectedId?: string) {
  updateSessionMessages(targetSessionId, (prev) => {
    const updated = [...prev];
    const last = updated[updated.length - 1];
    if (!last || last.role !== 'assistant' || (expectedId && last.id !== expectedId)) return updated;

    const normalizedError = String(errorText || '').trim() || '请求失败';
    const rendered = `发生错误: ${normalizedError}`;
    updated[updated.length - 1] = {
      ...last,
      content: rendered,
    };
    return updated;
  });
}

export type SendMessageOptions = {
  desktopDraft?: string;
  savedDraftRevision?: number;
  siteAttachments?: import('./space').Entry['ref'][];
  siteTurn?: object;
  onSiteAdmission?: () => void;
  onUserMessageBound?: () => void;
  onLocalDraftEcho?: (remove: () => void) => void;
  onDraftDelivery?: (state: 'sent' | 'rejected' | 'received') => void;
  onNativeReplyCompleted?: (sessionId: string, assistantMessageId: string) => void;
  composerPrediction?: 'inline';
  async_continuation_id?: string;
  site_task_proof?: string;
  selected_skills?: string[];
  request_id?: string;
  stream?: boolean;
  output_format?: Record<string, any>;
  outcome_contract?: Record<string, any>;
  agent_name?: string;
  model?: string;
  runtime_id?: string;
  execution_profile?: 'fast' | 'standard' | 'deep' | 'orchestrated';
  reasoning_effort?: 'minimal' | 'low' | 'medium' | 'high';
  route_symphony_on_mcp_tool?: boolean;
  scheduler_mode?: 'supervisor' | 'chain' | 'swarm' | 'auto_swarm_builder';
  use_swarms?: boolean;
  swarm_topology?: 'concurrent' | 'sequential' | 'voting' | 'rearrange';
  external_swarm_communication_mode?: 'hybrid' | 'p2p' | 'broadcast' | 'handoff';
  external_swarm_bus?: 'memory' | 'redis' | 'kafka';
  external_swarm_rounds?: number;
  external_swarm_agent_timeout_seconds?: number;
  external_swarm_max_retries?: number;
  external_swarm_fallback_on_error?: boolean;
  workdir?: string;
  workdir_name?: string;
  round_ref?: import('../stores/composer').RoundRef;
  file_refs?: WorkspaceFileRef[];
  research_context?: {
    schema: 'tcode.research-chat-context.v1';
    mode: 'sticky';
    assets: Array<{ asset_id: string; source_research_id?: string }>;
  };
  wiki_context?: {
    schema: 'tcode.wiki-chat-context.v1';
    mode: 'sticky';
    page: null | {
      page_id: string;
      source_id?: string;
    };
  };
};

export function isDesktopPermissionPending(sessionId: string, runtimeId?: string): boolean {
  return Boolean(typeof window !== 'undefined' && window.tcodeDesktop?.chatPermissions && sessionId
    && (runtimeId || sessionStore.currentSession()?.metadata?.harness?.runtime_id || 'tcode-native') === 'tcode-native'
    && !sessionStore.getSessionRuntimeState(sessionId).desktopPermissionReady);
}

const receiptConflict = '会话有更新，本次未继续。请核对最新消息后再试。';

function continuationRefusal(reason: unknown): string {
  switch (reason) {
    case 'async_resume_already_claimed':
    case '这项任务已领取，请先查看原会话。':
      return '这项任务已领取，请在原会话查看进度。';
    case 'async_resume_requires_site_authorization':
    case 'async_resume_identity_unavailable':
      return '请登录原账号，核对任务权限后再继续。';
    case 'async_resume_session_unavailable':
    case 'async_resume_original_context_unavailable':
      return '无法读取原会话，请先确认会话和访问权限。';
    case 'async_resume_result_identity_mismatch':
    case 'async_resume_result_unavailable_or_already_continued':
      return '本次未继续，请先在原会话核对任务和结果。';
    default:
      return '本次未继续，请在原会话核对任务状态。';
  }
}

export async function sendMessage(message: string, options: SendMessageOptions = {}): Promise<void> {
  const { currentSessionId, addMessage, setIsRunning, setStatus } = sessionStore;
  const stream = options.stream ?? true;
  const selectedAgentName = options.agent_name ?? sessionStore.selectedAgentName();
  const currentAgentName = sessionStore.currentSession()?.agent_name || '';
  const agentName = resolveExecutionAgentName(selectedAgentName, currentAgentName) || selectedAgentName;
  const executionProfile = options.execution_profile;
  const selectedModel = String(options.model || '').trim();
  const selectedRuntimeId = String(options.runtime_id || sessionStore.currentSession()?.metadata?.harness?.runtime_id || 'tcode-native').trim() || 'tcode-native';
  const reasoningEffort = options.reasoning_effort ?? sessionStore.selectedReasoningEffort();
  const routeSymphonyOnMcpTool =
    options.route_symphony_on_mcp_tool ?? sessionStore.selectedRouteSymphonyOnMcpTool();
  const schedulerMode = options.scheduler_mode ?? sessionStore.selectedSchedulerMode();
  const currentSession = sessionStore.currentSession();
  const selectedWorkdir = options.workdir ?? currentSession?.workdir;
  const selectedWorkdirName = options.workdir_name ?? currentSession?.workdir_name;
  
  let sessionId = currentSessionId();
  if (!sessionId) {
    throw new Error('没有活动会话。请先创建带工作目录的会话。');
  }
  const selectedVersion = namedSite ? currentSession?.metadata?.chat_version : undefined;
  const turnOwner = namedSite ? composerIdentity() : '';
  const continuation = options.async_continuation_id;
  const shown = namedSite && continuation && message === `继续异步任务 ${continuation}。`
    && options.savedDraftRevision == null && !options.siteAttachments?.length && !options.siteTurn
    && sessionStore.messages().some(m => m.presentation === 'async_completion'
      && m.id === 'msg-async-continuation-' + continuation) ? sessionStore.messages() : undefined;
  cancelRequestedSessions.delete(sessionId);

  if (sessionStore.isHarnessSwitchPending(sessionId)) {
    throw new Error('Harness 正在切换，请等待交接完成后再发送或继续任务');
  }

  if (hasActiveChatSocket(sessionId)) {
    throw new Error('当前会话已有请求正在建立连接或执行，请勿重复提交');
  }
  activeChatSockets.delete(sessionId);
  if (!await confirmModelSwitch(sessionId, selectedModel || currentSession?.model)) throw new Error('已取消使用切换后的模型发送');
  if (currentSessionId() !== sessionId || hasActiveChatSocket(sessionId)) throw new Error('会话状态已改变，请重新发送');
  if (isDesktopPermissionPending(sessionId, selectedRuntimeId)) throw new Error('请先确认桌面权限设置，再发送消息');
  // Use the version of the displayed conversation. Fetching a fresh token
  // for an old tab would silently rebase a send onto somebody else's reply.
  let chatVersion = selectedVersion;
  if (shown && continuation && selectedVersion) {
    // A second client may have rendered the final answer before its last
    // metadata commit. Read once on click, never retry a submitted request.
    const fresh = await getSession(sessionId, { bustCache: true });
    if (turnOwner !== composerIdentity() || currentSessionId() !== sessionId || hasActiveChatSocket(sessionId)
        || sessionStore.messages() !== shown) throw new Error(receiptConflict);
    if (fresh?.session_id !== sessionId || !fresh.metadata?.chat_version) {
      throw new Error('暂时无法核对任务状态，本次未继续。请稍后再试。');
    }
    if (fresh.metadata.chat_history_confirmed === false) {
      throw new Error('上一条消息仍待核实，本次未继续。请先核对原会话。');
    }
    const events = fresh.metadata.async_completion_events;
    if (Array.isArray(events) && events.some(e => e.identifier === continuation && e.continuation_status === 'continued')) {
      sessionStore.setSessions(rows => rows.map(row => row.session_id === sessionId
        ? { ...row, metadata: { ...row.metadata, async_completion_events: events } } : row));
      sessionStore.setMessages(mergeAndStabilizeVisibleMessages(shown, fresh.messages));
      throw new Error('这项任务已在另一端继续，本次未继续。');
    }
    if (fresh.metadata.chat_version !== selectedVersion && fresh.metadata.chat_history_confirmed === true) {
      if (!matchesReceiptHistory(shown, fresh.messages, continuation, events)) {
        sessionStore.setMessages(mergeAndStabilizeVisibleMessages(shown, fresh.messages));
        throw new Error(receiptConflict);
      }
      chatVersion = fresh.metadata.chat_version;
    }
  } else if (namedSite && !chatVersion) {
    const fresh = await getSession(sessionId, { bustCache: true });
    if (!fresh?.metadata?.chat_version || fresh.messages.length || sessionStore.messages().length) {
      throw new Error('请重新打开会话并核对草稿后再发送');
    }
    chatVersion = fresh.metadata.chat_version;
  }
  const protocols = namedSite ? await siteSocket() : undefined;
  if (namedSite && (turnOwner !== composerIdentity() || (shown && sessionStore.messages() !== shown))) {
    throw new Error('会话状态已改变，请重新核对后再发送');
  }
  if (currentSessionId() !== sessionId || hasActiveChatSocket(sessionId)) throw new Error('会话状态已改变，请重新发送');
  const clientRequestId = String(options.request_id || generateId()).trim();
  const optimisticUserMessageId = generateId();
  const optimisticAssistantMessageId = generateId();

  addMessage({
    id: optimisticUserMessageId,
    role: 'user',
    content: message,
    created_at: Date.now(),
    metadata: { source_runtime_id: selectedRuntimeId },
  });

  addMessage({
    id: optimisticAssistantMessageId,
    role: 'assistant',
    content: '',
    metadata: { source_runtime_id: selectedRuntimeId },
  });

  // The desktop editor owns the definitive delivery receipt. Give it a way
  // to retract just this attempt if the original draft is actually restored.
  if (options.desktopDraft && options.onLocalDraftEcho) {
    const originalSession = sessionId;
    options.onLocalDraftEcho(() => {
      const rows = getSessionMessagesSnapshot(originalSession);
      const kept = rows.filter(row => row.id !== optimisticUserMessageId && row.id !== optimisticAssistantMessageId);
      if (kept.length !== rows.length) writeSessionMessages(originalSession, kept);
    });
  }

  browserLiveStore.beginObservationTurn(sessionId);
  sessionStore.setSessionDeliveryTurnRunning(sessionId, true);
  setIsRunning(true);
  setStatus('思考中');
  if (sessionId) {
    sessionStore.setContextPhase(sessionId);
    sessionStore.setContextNotice(sessionId);
  }
  sessionStore.setRunningTool(null);
  sessionStore.setPermissionRequest(null);
  sessionStore.setQuestionRequest(null);

  return new Promise((resolve, reject) => {
    let closeDisposition: ChatSocketCloseDisposition = 'unsettled';
    let socketSessionId = String(sessionId || '').trim();
    let settled = false;
    let socketErrored = false;
    let requestSent = false;
    let admitted = false;
    let admittedUser = '';
    // A terminal frame can arrive just before the peer's normal close.
    // Only its handler may reconcile history while that read is in flight.
    let readingTerminalFrame = false;
    let reconcileStream = false;
    let observedV2 = false;
    let deliveredReplyId = '';
    let ws: WebSocket;
    const socketUrl = `${window.location.protocol === 'https:' ? 'wss:' : 'ws:'}//${window.location.host}/ws/chat?protocol_version=${encodeURIComponent(AGENT_EVENTS_PROTOCOL_VERSION)}`;
    try {
      ws = new WebSocket(socketUrl, protocols);
    } catch (error) {
      sessionStore.setSessionIsRunning(sessionId, false);
      sessionStore.setSessionStatus(sessionId, '无法建立聊天连接');
      reject(error);
      return;
    }
    activeWs = ws;
    activeWsSessionId = sessionId || null;
    activeChatSockets.set(sessionId, ws);

    const settleResolved = () => {
      if (settled) return;
      settled = true;
      unregisterChatSocket(ws);
      for (const [targetSessionId, candidate] of activeChatRejects.entries()) {
        if (candidate === settleRejected) activeChatRejects.delete(targetSessionId);
      }
      resolve();
    };

    const settleRejected = (reason: unknown) => {
      if (settled) return;
      settled = true;
      unregisterChatSocket(ws);
      for (const [targetSessionId, candidate] of activeChatRejects.entries()) {
        if (candidate === settleRejected) activeChatRejects.delete(targetSessionId);
      }
      reject(reason);
    };
    activeChatRejects.set(sessionId, settleRejected);

    const ownsRequest = (id: string) => !settled && activeChatRejects.get(id) === settleRejected
      && (!namedSite || turnOwner === composerIdentity());
    const ownsVersion = (id: string, version?: string) => ownsRequest(id) && (!namedSite ||
      sessionStore.sessions().some(row => row.session_id === id && (row.metadata?.chat_version || version) === version));

    const syncSessionSnapshot = async (targetSessionId: string, current = () => true, userId = '', replace = false) => {
      if (!targetSessionId) return false;
      // Keep site reconciliation bounded even if the connection disappears
      // between the WebSocket reply and the history request.
      const latest = await getSession(targetSessionId, {
        ...(namedSite ? {} : { reader: activeHistory(targetSessionId) }),
        bustCache: true, signal: namedSite ? AbortSignal.timeout(8000) : undefined,
      });
      if (!current() || !latest || latest.session_id !== targetSessionId || !Array.isArray(latest.messages)) return false;
      if (userId && (!latest.metadata?.chat_version || latest.metadata.chat_version === chatVersion ||
        !latest.messages.some(item => item.role === 'user' && item.id === userId))) return false;
      if (replace && !latest.metadata?.chat_version) return false;
      sessionStore.updateContext(targetSessionId, latest.metadata, true);
      if (namedSite && latest.metadata?.chat_version) {
        sessionStore.setSessions(items => items.map(row => row.session_id === targetSessionId
          ? { ...row, metadata: { ...row.metadata, chat_version: latest.metadata!.chat_version,
                async_completion_events: latest.metadata!.async_completion_events } } : row));
      }
      updateSessionMessages(targetSessionId, (current) =>
        replace ? stabilizeMessages(current, latest.messages) : mergeAndStabilizeVisibleMessages(current, latest.messages)
      );
      return true;
    };

    const recoverStream = async (id: string) => {
      if (namedSite || !observedV2 || !requestSent || !ownsRequest(id)) return;
      return runtimeWebSocketAdapter.recover(socketUrl, id, selectedWorkdirName,
        () => ownsRequest(id) && !cancelRequestedSessions.has(id));
    };

    ws.onopen = () => {
      activeWsSessionId = sessionId || null;
      ws.send(JSON.stringify({
        message,
        async_continuation_id: options.async_continuation_id,
        site_task_proof: options.site_task_proof,
        selected_skills: options.selected_skills,
        session_id: sessionId,
        request_id: clientRequestId,
        composer_prediction: options.composerPrediction,
        desktop_draft: options.desktopDraft,
        site_attachments: namedSite ? options.siteAttachments : undefined,
        saved_draft_revision: namedSite ? options.savedDraftRevision : undefined,
        site_turn: options.siteTurn,
        chat_version: chatVersion,
        stream,
        output_format: options.output_format,
        outcome_contract: options.outcome_contract,
        model: selectedModel || undefined,
        runtime_id: selectedRuntimeId,
        execution_profile: executionProfile || undefined,
        route_symphony_on_mcp_tool: routeSymphonyOnMcpTool,
        // These settings belong to TCode Native's task tool, not external backends.
        ...(selectedRuntimeId === 'tcode-native' ? {
          agent_name: agentName,
          reasoning_effort: reasoningEffort,
          scheduler_mode: schedulerMode,
          use_swarms: options.use_swarms,
          swarm_topology: options.swarm_topology,
          external_swarm_communication_mode: options.external_swarm_communication_mode,
          external_swarm_bus: options.external_swarm_bus,
          external_swarm_rounds: options.external_swarm_rounds,
          external_swarm_agent_timeout_seconds: options.external_swarm_agent_timeout_seconds,
          external_swarm_max_retries: options.external_swarm_max_retries,
          external_swarm_fallback_on_error: options.external_swarm_fallback_on_error,
        } : {}),
        workdir: selectedWorkdir,
        workdir_name: selectedWorkdirName,
        round_ref: options.round_ref,
        file_refs: options.file_refs,
        research_context: options.research_context,
        wiki_context: options.wiki_context,
      }));
      requestSent = true;
      options.onDraftDelivery?.('sent');
    };

    ws.onmessage = async (event) => {
      if (settled || readingTerminalFrame) return;
      const stream = siteStreams.get(ws);
      if (stream) { stream.last = Date.now(); stream.idle = 0; }
      try {
        const rawData: unknown = JSON.parse(event.data);
        const adaptedFrame = runtimeWebSocketAdapter.consume(rawData);
        if (adaptedFrame.runtimeEvent?.session_id === socketSessionId) observedV2 = true;
        if (adaptedFrame.projection?.needsSnapshot) reconcileStream = true;
        const data = adaptedFrame.uiEvent;
        if (!data) return;
        const targetSessionId = String(data.session_id || sessionId || '').trim();
        if (targetSessionId) socketSessionId = targetSessionId;
        if (
          targetSessionId
          && cancelRequestedSessions.has(targetSessionId)
          && !(data.type === 'status' && data.status === 'cancelled')
        ) {
          return;
        }

        if (targetSessionId && data.context_usage && data.type === 'message') {
          sessionStore.updateContext(targetSessionId, data);
        }
        const upsertStreamedAssistantText = (
          payload: {
            message_id?: string;
            delta?: string;
            content?: string;
            presentation?: string;
            stream_epoch?: number;
          },
          scopeSessionId: string,
        ) => {
          const messageId = String(payload.message_id || '').trim();
          const incomingEpoch = Number(payload.stream_epoch || 0);
          const latestEpoch = latestModelStreamEpochs.get(scopeSessionId) || 0;
          if (Number.isFinite(incomingEpoch) && incomingEpoch < latestEpoch) {
            return;
          }
          if (messageId && supersededModelMessages.has(`${scopeSessionId}:${messageId}`)) {
            return;
          }
          const delta = typeof payload.delta === 'string' ? payload.delta : '';
          const hasContent = typeof payload.content === 'string';
          updateSessionMessages(scopeSessionId, (prev) => {
            const updated = [...prev];
            let targetIndex = messageId
              ? updated.findIndex((item) => item.id === messageId)
              : -1;

            if (targetIndex < 0) {
              const lastIndex = updated.length - 1;
              const last = updated[lastIndex];
              if (isAssistantPlaceholder(last)) {
                targetIndex = lastIndex;
              } else {
                updated.push({
                  id: messageId || generateId(),
                  created_at: Date.now(),
                  role: 'assistant',
                  content: '',
                  presentation: payload.presentation || 'model_output',
                });
                targetIndex = updated.length - 1;
              }
            }

            const target = updated[targetIndex];
            updated[targetIndex] = {
              ...target,
              id: messageId || target.id,
              created_at: target.created_at || Date.now(),
              content: hasContent
                ? String(payload.content || '')
                : `${target.content || ''}${delta}`,
              presentation: payload.presentation || target.presentation || 'model_output',
            };
            return updated;
          });
        };
        
        switch (data.type) {
          case 'session':
            if (data.session_id) {
              const incomingSessionId = String(data.session_id || '').trim();
              // Preserve the optimistic key used by the stream and rewind handlers.
              const modelCallUserId = String(data.user_message_id || '').trim();
              if (incomingSessionId === sessionId) {
                admitted = true;
                if (namedSite && modelCallUserId && clientRequestId && data.accepted_request_id === clientRequestId) {
                  admittedUser = modelCallUserId;
                  const siteSessionId = incomingSessionId;
                  const identity = composerIdentity();
                  let checking = false;
                  const tracker = { last: Date.now(), idle: 0, reconcile: async () => {
                    if (checking) return;
                    const last = tracker.last;
                    const current = () => !settled && tracker.last === last && tracker.idle >= 2
                      && composerIdentity() === identity && activeChatSockets.get(siteSessionId) === ws
                      && siteStreams.get(ws) === tracker;
                    checking = true;
                    try {
                      if (!await syncSessionSnapshot(siteSessionId, current, modelCallUserId) || !current()) return;
                      sessionStore.setSessionIsRunning(siteSessionId, false);
                      sessionStore.setSessionRunningTool(siteSessionId, null);
                      sessionStore.setSessionStatus(siteSessionId, '');
                      closeDisposition = 'terminal';
                      settleResolved();
                      ws.close();
                    } finally { checking = false; }
                  } };
                  siteStreams.set(ws, tracker);
                  options.onSiteAdmission?.();
                }
              }
              if (modelCallUserId && incomingSessionId === sessionId && selectedRuntimeId === 'tcode-native') {
                options.onUserMessageBound?.();
                updateSessionMessages(incomingSessionId, messages => messages.map(item =>
                  item.role === 'user' && item.id === optimisticUserMessageId
                    ? { ...item, metadata: { ...item.metadata, model_call_user_id: modelCallUserId } }
                    : item));
              }
              if (activeWs === ws) {
                activeWsSessionId = incomingSessionId;
              }
              if (incomingSessionId && incomingSessionId !== socketSessionId) {
                activeChatSockets.delete(socketSessionId);
                activeChatSockets.set(incomingSessionId, ws);
                activeChatRejects.delete(socketSessionId);
                activeChatRejects.set(incomingSessionId, settleRejected);
                socketSessionId = incomingSessionId;
              }
              if (
                shouldAdoptSocketSession(
                  sessionStore.currentSessionId(),
                  sessionId,
                  incomingSessionId,
                )
              ) {
                sessionStore.setCurrentSessionId(incomingSessionId);
              }
              if (data.agent_name && selectedRuntimeId === 'tcode-native') {
                sessionStore.updateSessionAgent(data.session_id, data.agent_name);
              }
              if (data.model) {
                const currentModel = String(
                  sessionStore.sessions().find(item => item.session_id === data.session_id)?.model || '',
                ).trim();
                // A response belongs to the model snapshot captured when this
                // request started. Do not let a late response roll back a model
                // the user selected while that request was in flight.
                if (shouldAcceptResponseModel(currentModel, selectedModel)) {
                  sessionStore.updateSessionModel(data.session_id, String(data.model || ''));
                }
              }
              if (data.workspace_id || data.workdir || data.workdir_name) {
                sessionStore.setSessions(prev => prev.map(s =>
                  s.session_id === data.session_id
                    ? {
                        ...s,
                        workspace_id: String(data.workspace_id || s.workspace_id || ''),
                        workdir: String(data.workdir || s.workdir || ''),
                        workdir_name: String(data.workdir_name || s.workdir_name || ''),
                      }
                    : s
                ));
              }
              if (data.research_context && typeof data.research_context === 'object') {
                sessionStore.setSessions(prev => prev.map(s =>
                  s.session_id === data.session_id
                    ? {
                        ...s,
                        metadata: {
                          ...(s.metadata || {}),
                          research_context: data.research_context,
                        },
                      }
                    : s
                ));
              }
              if (data.wiki_context && typeof data.wiki_context === 'object') {
                sessionStore.setSessions(prev => prev.map(s =>
                  s.session_id === data.session_id
                    ? {
                        ...s,
                        metadata: {
                          ...(s.metadata || {}),
                          wiki_context: data.wiki_context,
                        },
                      }
                    : s
                ));
              }
              if (data.scheduler_mode) {
                sessionStore.updateSessionSchedulerMode(data.session_id, data.scheduler_mode);
              }
            }
            break;
          
          case 'status':
            if (data.status === 'thinking') {
              if (targetSessionId) {
                sessionStore.setSessionStatus(targetSessionId, '思考中');
                sessionStore.setSessionRunningTool(targetSessionId, null);
              } else {
                setStatus('思考中');
                sessionStore.setRunningTool(null);
              }
            } else if (data.status === 'using_tool') {
              const toolEvent = data as ToolUsingEvent;
              const toolStatus = '正在' + toolDisplayLabel(toolEvent.tool_name, toolEvent.tool_args);
              if (targetSessionId) {
                sessionStore.setSessionStatus(targetSessionId, toolStatus);
                sessionStore.setSessionRunningTool(targetSessionId, {
                  tool_name: toolEvent.tool_name || 'unknown',
                  tool_args: toolEvent.tool_args || {},
                });
              } else {
                setStatus(toolStatus);
                sessionStore.setRunningTool({
                  tool_name: toolEvent.tool_name || 'unknown',
                  tool_args: toolEvent.tool_args || {},
                });
              }
              if (toolEvent.tool_name && targetSessionId) {
                updateSessionMessages(targetSessionId, prev => applyAssistantToolEvent(
                  prev,
                  String(toolEvent.message_id || '').trim(),
                  {
                    tool_name: toolEvent.tool_name,
                    arguments: toolEvent.tool_args || {},
                    call_id: String(toolEvent.call_id || '').trim() || undefined,
                    state: 'running',
                  },
                ));
              }
            } else if (data.status === 'usage') {
              const usageEvent = data as UsageStatusEvent;
              markLastAssistantCompleted(targetSessionId || sessionStore.currentSessionId() || '');
              if (targetSessionId) {
                sessionStore.setSessionStatus(targetSessionId, '已完成');
                sessionStore.setSessionRunningTool(targetSessionId, null);
              } else {
                setStatus('已完成');
                sessionStore.setRunningTool(null);
              }
              if (usageEvent.usage) {
                sessionStore.updateUsageStats(usageEvent.usage);
              }
              void getSessionUsageSummary().then((summary) => {
                if (summary?.total_usage) {
                  sessionStore.replaceUsageStats(summary.total_usage);
                }
              });
            } else if (data.status === 'cancelled') {
              closeDisposition = 'terminal';
              if (targetSessionId) {
                workflowBackgroundSessions.delete(targetSessionId);
                sessionStore.setSessionStatus(targetSessionId, '已取消');
                sessionStore.setSessionRunningTool(targetSessionId, null);
              } else {
                setStatus('已取消');
                sessionStore.setRunningTool(null);
              }
              if (activeWs === ws && targetSessionId) {
                activeWsSessionId = null;
              }
              if (targetSessionId) {
                markLastAssistantCancelledForSession(targetSessionId);
              } else {
                markLastAssistantCancelled();
              }
              if (targetSessionId) {
                sessionStore.setSessionIsRunning(targetSessionId, false);
              } else {
                setIsRunning(false);
              }
              ws.close();
              settleRejected(new Error('已取消'));
            }
            break;

          case 'async_resume_rejected':
          case 'run_conflict': {
            readingTerminalFrame = true;
            siteStreams.delete(ws);
            options.onDraftDelivery?.('rejected');
            const refused = data.type === 'async_resume_rejected';
            const conflictRunning = !refused && Boolean(data.running);
            const detail = refused ? continuationRefusal(data.error)
              : conflictRunning ? '当前会话正在处理另一条消息' : '该请求已经处理完成，正在同步结果';
            closeDisposition = conflictRunning ? 'background' : 'terminal';
            if (targetSessionId && ownsRequest(targetSessionId)) {
              updateSessionMessages(targetSessionId, (current) =>
                current.filter(
                  (item) =>
                    item.id !== optimisticUserMessageId &&
                    item.id !== optimisticAssistantMessageId,
                )
              );
              sessionStore.setSessionIsRunning(targetSessionId, conflictRunning);
              sessionStore.setSessionStatus(targetSessionId, detail);
              // Another client can still be committing. Reconcile the receipt
              // once without replaying the continuation or claiming success.
              if (namedSite || !refused) {
                await syncSessionSnapshot(targetSessionId, () => ownsVersion(targetSessionId, selectedVersion));
              }
            }
            if (refused || continuation) settleRejected(new Error(detail));
            else settleResolved();
            ws.close();
            return;
          }

          case 'stream_heartbeat': {
            if (data.phase === 'wiki') notifyWikiQueue(targetSessionId);
            const heartbeatStatus = streamHeartbeatStatusText(
              data,
              Boolean(targetSessionId && sessionStore.getSessionRuntimeState(targetSessionId).contextPhase === 'running'),
              targetSessionId ? sessionStore.getSessionRuntimeState(targetSessionId) : undefined,
            );
            if (targetSessionId) {
              sessionStore.setSessionStatus(targetSessionId, heartbeatStatus);
            } else {
              setStatus(heartbeatStatus);
            }
            break;
          }
          
          case 'message':
            if (data.role === 'user' && data.metadata?.side_chat_source) {
              receiveSideChatRelay(targetSessionId, {
                role: 'user', id: data.message_id, content: data.content,
                created_at: data.created_at, metadata: data.metadata,
              });
            }
            if (data.role === 'assistant' && targetSessionId) {
              if (data.metadata?.wiki_execution) notifyWikiQueue(targetSessionId, true);
              updateSessionMessages(targetSessionId, (prev) => {
                const updated = [...prev];
                const incomingMessageId = String(data.message_id || '').trim();
                let targetIndex = incomingMessageId
                  ? updated.findIndex((item) => item.id === incomingMessageId)
                  : -1;
                if (targetIndex < 0) {
                  const lastIndex = updated.length - 1;
                  const last = updated[lastIndex];
                  if (isAssistantPlaceholder(last) ||
                      (!incomingMessageId && last?.role === 'assistant' && !last.content?.trim())) {
                    targetIndex = lastIndex;
                  } else {
                    updated.push({
                      id: incomingMessageId || generateId(),
                      created_at: Date.now(),
                      role: 'assistant',
                      content: '',
                    });
                    targetIndex = updated.length - 1;
                  }
                }
                const target = updated[targetIndex];
                if (target && target.role === 'assistant') {
                  const incomingToolCalls = Array.isArray(data.tool_calls) ? data.tool_calls : [];
                  const nextContent = typeof data.content === 'string'
                    ? data.content
                    : `${target.content || ''}${data.delta || ''}`;
                  const mergedToolCalls = mergeToolCalls(target.tool_calls || [], incomingToolCalls);
                  const incomingContentBlocks = sanitizeMessageContentBlocks(data.content_blocks);

                  updated[targetIndex] = {
                    ...target,
                    id: incomingMessageId || target.id,
                    created_at: target.created_at || Date.now(),
                    content: nextContent,
                    tool_calls: mergedToolCalls.length > 0 ? mergedToolCalls : undefined,
                    content_blocks: incomingContentBlocks.length > 0
                      ? incomingContentBlocks
                      : target.content_blocks,
                    presentation:
                      typeof data.presentation === 'string' && data.presentation
                        ? data.presentation
                        : target.presentation,
                    usage: data.usage || undefined,
                    research_grounding:
                      data.research_grounding && typeof data.research_grounding === 'object'
                        ? data.research_grounding
                        : target.research_grounding,
                    verification: sanitizeMessageVerification(
                      data.verification || data.outcome_validation,
                    ) || target.verification,
                    metadata:
                      data.metadata && typeof data.metadata === 'object'
                        ? data.metadata
                        : target.metadata,
                  };
                }
                return updated;
              });
            }
            break;

          case 'tool_result': {
            const toolEvent = data as ToolResultEvent;
            const sanitizedToolCall = sanitizeToolCall(toolEvent.tool_call);
            if (targetSessionId) {
              if (sanitizedToolCall) {
                const plan = sanitizedToolCall.metadata?.plan_mode;
                if (typeof plan === 'boolean' && ['plan_enter', 'plan_exit'].includes(sanitizedToolCall.tool_name)) {
                  sessionStore.setSessions(list => list.map(s => s.session_id === targetSessionId
                    ? { ...s, metadata: { ...s.metadata, plan_mode: plan } } : s));
                }
                updateSessionMessages(targetSessionId, prev => applyAssistantToolEvent(
                  prev, String(toolEvent.message_id || '').trim(), sanitizedToolCall,
                ));
              }
              sessionStore.setSessionRunningTool(targetSessionId, null);
            } else if (!targetSessionId) {
              sessionStore.setRunningTool(null);
            }
            break;
          }

          case 'permission': {
            const permissionEvent = data as PermissionRequestEvent;
            if (permissionEvent.request_id && permissionEvent.tool_name) {
              const permission = {
                request_id: permissionEvent.request_id,
                session_id: permissionEvent.session_id || sessionId || '',
                tool_name: permissionEvent.tool_name,
                arguments: permissionEvent.arguments || {},
              };
              if (targetSessionId) {
                sessionStore.setSessionPermissionRequest(targetSessionId, permission);
                sessionStore.setSessionStatus(targetSessionId, `需要权限：${permissionEvent.tool_name}`);
              } else {
                sessionStore.setPermissionRequest(permission);
                setStatus(`需要权限：${permissionEvent.tool_name}`);
              }
            }
            break;
          }

          case 'question': {
            const questionEvent = data as QuestionRequestEvent;
            if (questionEvent.request_id && questionEvent.question) {
              const requestObj = {
                request_id: questionEvent.request_id,
                session_id: questionEvent.session_id || sessionId || '',
                question: {
                  ...questionEvent.question,
                  display: questionEvent.question.display || undefined,
                  recommended_option: questionEvent.question.recommended_option ?? undefined,
                },
              };
              if (targetSessionId && sessionStore.getSessionRuntimeState(targetSessionId).questionRequest?.request_id !== requestObj.request_id) {
                sessionStore.setSessionQuestionRequest(targetSessionId, requestObj);
                sessionStore.setSessionStatus(targetSessionId, '需要回答问题');
              } else if (!targetSessionId) {
                sessionStore.setQuestionRequest(requestObj);
                setStatus('需要回答问题');
              }
              sessionStore.addQuestionHistory(requestObj);
            }
            break;
          }

          case 'question_timeout': {
            const timeoutEvent = data as QuestionTimeoutEvent;
            if (timeoutEvent.request_id) {
              sessionStore.resolveQuestionHistory(
                timeoutEvent.request_id,
                timeoutEvent.answer || '',
                'timeout'
              );
              if (targetSessionId && sessionStore.getSessionRuntimeState(targetSessionId).questionRequest?.request_id === timeoutEvent.request_id) {
                sessionStore.setSessionQuestionRequest(targetSessionId, null);
                sessionStore.setSessionStatus(targetSessionId, timeoutEvent.answer ? '问题已超时，已使用默认答案' : '问题等待已超时，未提交答案');
              } else if (!targetSessionId) {
                sessionStore.setQuestionRequest(null);
                setStatus(timeoutEvent.answer ? '问题已超时，已使用默认答案' : '问题等待已超时，未提交答案');
              }
            }
            break;
          }

          case 'agent_event':
            if (data.session_id) {
              const eventKind = String(data.kind || '').trim().toLowerCase();
              // Context assembly is per-call telemetry, not a completed child
              // task. Keep the current model/tool status and agent roster.
              if (eventKind === 'model_context_assembly') break;
              if (eventKind === 'process_note' && targetSessionId) {
                sessionStore.setSessionStatus(targetSessionId, processNoteStatusText(data));
                break;
              }
              if (eventKind === 'guidance.lifecycle' && targetSessionId) {
                const lifecycleStatus = String(data.status || '').trim().toLowerCase();
                const queued = data.mode === 'queue';
                const subject = queued ? '排队消息' : '追加指导';
                const labels: Record<string, string> = {
                  classifying: `正在理解${subject}`,
                  pending: queued ? '已排队，当前轮结束后处理' : '已收到追加指导，等待本轮接入',
                  claimed: `正在接入${subject}`,
                  deferred: `${subject}正在等待当前交互结束`,
                  applying: queued ? '正在启动下一轮' : '正在应用追加指导并重新规划',
                  applied: queued ? '排队消息已开始处理' : '追加指导已应用',
                  superseded: `${subject}已被替代`,
                  cancelled: `${subject}已取消`,
                  failed: `${subject}处理失败`,
                };
                sessionStore.setSessionStatus(
                  targetSessionId,
                  labels[lifecycleStatus] || `${subject}状态已更新`,
                );
                break;
              }
              if (eventKind === 'model_output.superseded' && targetSessionId) {
                const supersededMessageId = String(data.message_id || '').trim();
                if (supersededMessageId) {
                  supersededModelMessages.add(`${targetSessionId}:${supersededMessageId}`);
                  updateSessionMessages(targetSessionId, (messages) =>
                    messages.filter((message) => message.id !== supersededMessageId),
                  );
                }
                const nextEpoch = Number(data.stream_epoch || 0);
                if (Number.isFinite(nextEpoch)) {
                  latestModelStreamEpochs.set(
                    targetSessionId,
                    Math.max(latestModelStreamEpochs.get(targetSessionId) || 0, nextEpoch),
                  );
                }
                sessionStore.setSessionStatus(targetSessionId, '已接入新指导，正在重新规划');
                break;
              }
              if (eventKind === 'browser_session') {
                browserLiveStore.upsertFromAgentEvent(data, sessionId);
                const parentSessionId = String(data.parent_session_id || sessionId || '').trim();
                if (parentSessionId) {
                  sessionStore.setSessionStatus(
                    parentSessionId,
                    String(data.message || '浏览器实时画面已更新'),
                  );
                }
                break;
              }
              if (eventKind === 'model_output' && targetSessionId) {
                upsertStreamedAssistantText(
                  {
                    message_id: data.message_id,
                    delta: data.delta,
                    content:
                      String(data.status || '').trim().toLowerCase() === 'completed'
                        ? String(data.content || '')
                        : undefined,
                    presentation:
                      typeof data.presentation === 'string'
                        ? data.presentation
                        : 'model_output',
                    stream_epoch: Number(data.stream_epoch || 0),
                  },
                  targetSessionId,
                );
                sessionStore.setSessionStatus(
                  targetSessionId,
                  data.presentation === 'image_answer' ? '正在回答图片问题' :
                  String(data.status || '').trim().toLowerCase() === 'completed'
                    ? data.presentation === 'final' ? '正在整理回复' : '正在决定下一步'
                    : data.presentation === 'commentary' ? '正在生成行动说明' : '正在回复',
                );
                break;
              }

              if (eventKind === 'context_compaction' && targetSessionId) {
                const compactionStatus = String(data.status || '').trim().toLowerCase();
                const statusText = contextCompactionStatusText(data);
                const eventParentSessionId = String(data.parent_session_id || sessionId || '').trim();
                const progressing = compactionStatus === 'running' || compactionStatus === 'retrying';
                sessionStore.setContextPhase(targetSessionId, progressing ? compactionStatus : undefined);
                if (compactionStatus === 'running') sessionStore.updateContext(targetSessionId, {context_usage: data});
                if (compactionStatus === 'completed') {
                  sessionStore.updateContext(targetSessionId, data);
                  if (sessionStore.getSessionRuntimeState(targetSessionId).contextNotice?.kind === 'failure') {
                    sessionStore.setContextNotice(targetSessionId);
                  }
                }
                if (compactionStatus === 'failed' || compactionStatus === 'error') {
                  sessionStore.setContextNotice(targetSessionId, {kind: 'failure', text: statusText});
                }
                sessionStore.setSessionStatus(
                  targetSessionId,
                  statusText,
                );
                sessionStore.setSessionRunningTool(targetSessionId, null);
                if (eventParentSessionId && eventParentSessionId !== targetSessionId) {
                  sessionStore.upsertSubagentState({
                    parent_session_id: eventParentSessionId,
                    session_id: targetSessionId,
                    agent_name: data.agent_name || 'subagent',
                    display_name: data.display_name,
                    status: 'running',
                    message: statusText,
                  });
                }
                break;
              }

              if (eventKind === 'llm_progress' && targetSessionId) {
                if (sessionStore.getSessionRuntimeState(targetSessionId).contextPhase === 'running') break;
                if (data.status !== 'running') sessionStore.setContextPhase(targetSessionId);
                sessionStore.setSessionStatus(
                  targetSessionId,
                  llmProgressStatusText(data),
                );
                sessionStore.setSessionRunningTool(targetSessionId, null);
                break;
              }

              if (eventKind === 'tool_runtime_progress' && targetSessionId) {
                const statusText = processNoteStatusText(data);
                const phase = String(data.phase || '').trim().toLowerCase();
                const eventParentSessionId = String(data.parent_session_id || sessionId || '').trim();
                sessionStore.setSessionStatus(targetSessionId, statusText);
                if (phase === 'tool_start' && data.tool_name) {
                  sessionStore.setSessionRunningTool(targetSessionId, {
                    tool_name: data.tool_name || 'unknown',
                    tool_args: data.tool_args || {},
                  });
                } else if (phase === 'tool_result' || phase === 'final_response' || phase === 'model_wait') {
                  sessionStore.setSessionRunningTool(targetSessionId, null);
                }
                if (eventParentSessionId && eventParentSessionId !== targetSessionId) {
                  const subagentStatus =
                    phase === 'tool_result' && String(data.status || '').trim().toLowerCase() === 'error'
                      ? 'running'
                      : data.status || 'running';
                  sessionStore.upsertSubagentState({
                    parent_session_id: eventParentSessionId,
                    session_id: targetSessionId,
                    agent_name: data.agent_name || 'subagent',
                    display_name: data.display_name,
                    status: subagentStatus,
                    message: statusText,
                  });
                }
                break;
              }

              if (eventKind === 'outcome_validation' && targetSessionId) {
                sessionStore.setSessionStatus(
                  targetSessionId,
                  outcomeValidationStatusText(data),
                );
                sessionStore.setSessionRunningTool(targetSessionId, null);
                break;
              }

              const completedResponseText =
                data.status === 'completed' && typeof data.last_response === 'string'
                  ? data.last_response.trim()
                  : '';
              const alreadyHasCompletedResponse = completedResponseText
                ? hasMatchingSubagentAssistantResponse(data.session_id, completedResponseText)
                : false;

              if (String(data.kind || '').trim().toLowerCase() === 'tool_progress' && targetSessionId) {
                const rawToolCall = data.tool_call && typeof data.tool_call === 'object'
                  ? data.tool_call
                  : {
                      tool_name: data.tool_name || 'unknown',
                      arguments: data.tool_args || {},
                      call_id: String(data.call_id || '').trim() || undefined,
                      state: String(data.status || '').trim().toLowerCase() || undefined,
                      output: typeof data.output === 'string' ? data.output : undefined,
                      error: typeof data.error === 'string' ? data.error : undefined,
                    };

                updateSessionMessages(targetSessionId, (prev) => {
                  const updated = [...prev];
                  const last = updated[updated.length - 1];
                  if (!last || last.role !== 'assistant') return updated;

                  const mergedToolCalls = mergeToolCalls(last.tool_calls || [], [rawToolCall]);
                  updated[updated.length - 1] = {
                    ...last,
                    tool_calls: mergedToolCalls.length > 0 ? mergedToolCalls : undefined,
                  };
                  return updated;
                });

                const normalizedStatus = String(data.status || '').trim().toLowerCase();
                if (normalizedStatus === 'running' && data.tool_name) {
                  sessionStore.setSessionStatus(targetSessionId, '正在' + toolDisplayLabel(data.tool_name, data.tool_args));
                  sessionStore.setSessionRunningTool(targetSessionId, {
                    tool_name: data.tool_name || 'unknown',
                    tool_args: data.tool_args || {},
                  });
                } else if (normalizedStatus === 'completed' || normalizedStatus === 'error') {
                  sessionStore.setSessionRunningTool(targetSessionId, null);
                }

                break;
              }

              const eventParentSessionId = String(data.parent_session_id || sessionId || '').trim();
              const eventStatus = String(data.status || '').trim().toLowerCase();
              const eventDisplayName = String(data.display_name || data.agent_name || 'subagent').trim();
              if (String(data.tool_name || '').trim().toLowerCase() === 'browser') {
                const browserArgs = data.tool_args && typeof data.tool_args === 'object'
                  ? data.tool_args
                  : {};
                const agentSessionId = String(data.session_id || '').trim();
                browserLiveStore.upsert({
                  parentSessionId: eventParentSessionId,
                  agentSessionId,
                  browserSessionId: String(browserArgs.session || agentSessionId).trim(),
                  workspaceId: String(data.workspace_id || '').trim(),
                  status: 'starting',
                  action: String(browserArgs.action || '').trim(),
                  url: String(browserArgs.url || '').trim(),
                });
              }
              const workflowStageId = String(data.workflow_stage_id || '').trim();
              const isWorkflowAgentEvent = Boolean(data.workflow_run_id || workflowStageId || data.workflow_template_key);
              const eventMessage = String(data.message || '').trim();
              const workflowStatusText = isWorkflowAgentEvent
                ? [
                    workflowStageId ? `workflow ${workflowStageId}` : 'workflow',
                    `${eventDisplayName}${eventStatus ? ` ${eventStatus}` : ''}`,
                    eventMessage,
                  ].filter(Boolean).join(' · ')
                : agentEventStatusText(data, eventDisplayName);

              if (workflowStatusText) {
                if (targetSessionId && eventParentSessionId === targetSessionId) {
                  sessionStore.setSessionStatus(targetSessionId, workflowStatusText);
                  if (isWorkflowAgentEvent && ['running', 'busy'].includes(eventStatus)) {
                    sessionStore.setSessionIsRunning(targetSessionId, true);
                    workflowBackgroundSessions.add(targetSessionId);
                  }
                } else if (!targetSessionId && eventParentSessionId === sessionId) {
                  setStatus(workflowStatusText);
                  if (isWorkflowAgentEvent && ['running', 'busy'].includes(eventStatus)) {
                    setIsRunning(true);
                  }
                }
              }

              sessionStore.upsertSubagentState({
                parent_session_id: eventParentSessionId,
                session_id: data.session_id,
                agent_name: data.agent_name || 'subagent',
                display_name: data.display_name,
                engine: typeof data.engine === 'string' ? data.engine : undefined,
                scheduler_mode: data.scheduler_mode,
                status: data.status || 'idle',
                message: agentEventDisplayMessage(data),
                tools_used: Array.isArray(data.tools_used) ? data.tools_used : undefined,
                conversation_with: Array.isArray(data.conversation_with) ? data.conversation_with : undefined,
                last_response: typeof data.last_response === 'string' ? data.last_response : undefined,
                context: data.context && typeof data.context === 'object' ? data.context : undefined,
                contract: data.contract && typeof data.contract === 'object' ? data.contract : undefined,
              });

              if (data.tool_name) {
                const argsPreview = data.tool_args ? JSON.stringify(data.tool_args) : '';
                sessionStore.appendSubagentChat({
                  session_id: data.session_id,
                  role: 'assistant',
                  content: `🔧 ${data.tool_name}${argsPreview ? ` ${argsPreview}` : ''}`,
                  timestamp: Date.now(),
                });
              }

              if (Array.isArray(data.received_messages) && data.received_messages.length > 0) {
                for (const item of data.received_messages) {
                  const from = typeof item?.from === 'string' ? item.from : 'unknown';
                  const msg = typeof item?.message === 'string' ? item.message : '';
                  if (!msg) continue;
                  sessionStore.appendSubagentChat({
                    session_id: data.session_id,
                    role: 'system',
                    content: `⬇ 收到 ${from}: ${msg}`,
                    timestamp: Date.now(),
                  });
                }
              }

              if (Array.isArray(data.returned_messages) && data.returned_messages.length > 0) {
                for (const item of data.returned_messages) {
                  const to = typeof item?.to === 'string' ? item.to : 'unknown';
                  const msg = typeof item?.message === 'string' ? item.message : '';
                  if (!msg) continue;
                  sessionStore.appendSubagentChat({
                    session_id: data.session_id,
                    role: 'system',
                    content: `⬆ 发给 ${to}: ${msg}`,
                    timestamp: Date.now(),
                  });
                }
              }

              if (data.message) {
                sessionStore.appendSubagentChat({
                  session_id: data.session_id,
                  role: 'assistant',
                  content: `• ${data.message}`,
                  timestamp: Date.now(),
                });
              }

              if (
                data.status === 'completed' &&
                typeof data.last_response === 'string' &&
                data.last_response.trim() &&
                !alreadyHasCompletedResponse
              ) {
                const responseText = data.last_response.trim();
                sessionStore.appendSubagentChat({
                  session_id: data.session_id,
                  role: 'assistant',
                  content: `✅ 最终回答: ${responseText}`,
                  timestamp: Date.now(),
                });
              }
            }
            break;

          case 'team_delegate':
            if (data.session_id) {
              const displayName = String(data.display_name || data.agent_name || '团队');
              const reason = String(data.reason || '').trim();
              const routeRule = String(data.route_rule || '').trim();
              const routeSource = String(data.route_source || '').trim();
              const workersCreated = Math.max(0, Number(data.workers_created || 0));
              const routeHint = routeRule
                ? `命中规则 ${routeRule}${routeSource ? ` (${routeSource})` : ''}`
                : '';

              sessionStore.upsertSubagentState({
                parent_session_id: data.parent_session_id || sessionId || '',
                session_id: data.session_id,
                agent_name: data.agent_name || 'team',
                display_name: displayName,
                status: 'running',
                message: workersCreated > 0
                  ? `已拉起 ${workersCreated} 个团队成员${routeHint ? `，${routeHint}` : ''}`
                  : (routeHint ? `团队已接管当前任务，${routeHint}` : '团队已接管当前任务'),
              });
              sessionStore.appendSubagentChat({
                session_id: data.session_id,
                role: 'system',
                content: [
                  reason ? `已分配到 ${displayName}: ${reason}` : `已分配到 ${displayName}`,
                  routeHint,
                ].filter(Boolean).join('；'),
                timestamp: Date.now(),
              });
              sessionStore.refreshSubagents();
              setStatus(
                workersCreated > 0
                  ? `已分配到 ${displayName}，已拉起 ${workersCreated} 个成员${routeHint ? `，${routeHint}` : ''}`
                  : `已分配到 ${displayName}${routeHint ? `，${routeHint}` : ''}`,
              );
            }
            break;

          case 'workflow_auto_route':
            invalidateWorkflowRunCache();
            if (targetSessionId) {
              const run = data.run || {};
              const stage = String(run.current_stage_id || '').trim();
              const routePhase = String(data.route_phase || '').trim().toLowerCase();
              const pendingFields = Array.isArray(data.clarification_pending_fields)
                ? data.clarification_pending_fields
                    .map((item: any) => String(item || '').trim())
                    .filter(Boolean)
                : [];
              if (data.auto_execution_scheduled) {
                workflowBackgroundSessions.add(targetSessionId);
                sessionStore.setSessionIsRunning(targetSessionId, true);
              }
              const workflowStatusText =
                routePhase === 'clarification_pending'
                  ? (
                    pendingFields.length > 0
                      ? `workflow 待补充：${pendingFields.join('、')}`
                      : 'workflow 等待补充信息'
                  )
                  : (
                    stage
                      ? `已自动启动 workflow：${stage}`
                      : '已自动启动 workflow'
                  );
              sessionStore.setSessionStatus(
                targetSessionId,
                workflowStatusText,
              );
              sessionStore.setSessionRunningTool(targetSessionId, null);
            } else {
              setStatus('已自动启动 workflow');
              sessionStore.setRunningTool(null);
            }
            break;
          
          case 'error':
            options.onDraftDelivery?.('rejected');
            // Remove only the placeholders for an unaccepted attempt. Never
            // write its error over the preceding turn's assistant reply.
            const unsent = (namedSite || !!options.siteTurn || !!options.onUserMessageBound) && !admitted;
            if (unsent && targetSessionId) {
              updateSessionMessages(targetSessionId, current => current.filter(
                item => item.id !== optimisticUserMessageId && item.id !== optimisticAssistantMessageId));
            }
            console.error('Error:', data.error);
            const displayError = namedSite && unsent && options.async_continuation_id && data.code === 'context_stale'
              ? receiptConflict
              : formatAgentRunError(data.error);
            closeDisposition = 'terminal';
            if (targetSessionId) {
              workflowBackgroundSessions.delete(targetSessionId);
              sessionStore.setSessionRunningTool(targetSessionId, null);
              sessionStore.setSessionPermissionRequest(targetSessionId, null);
              sessionStore.setSessionStatus(targetSessionId, displayError);
            } else {
              sessionStore.setRunningTool(null);
              sessionStore.setPermissionRequest(null);
            }
            if (sessionStore.questionRequest()) {
              sessionStore.resolveQuestionHistory(
                sessionStore.questionRequest()!.request_id,
                '',
                'error'
              );
            }
            if (targetSessionId) {
              if (!unsent && data.code === 'context_length_exceeded') {
                sessionStore.setContextNotice(targetSessionId, {
                  kind: 'overflow', text: displayError, messageId: optimisticUserMessageId,
                });
                updateSessionMessages(targetSessionId, current => current.filter(
                  item => item.id !== optimisticAssistantMessageId || !isAssistantPlaceholder(item)));
              } else if (!unsent) {
                markLastAssistantErrorForSession(targetSessionId, displayError,
                  options.desktopDraft && !admitted ? optimisticAssistantMessageId : undefined);
              }
              // A failed provider call can still have committed the user message.
              // Reconcile that exact receipt or show a conflicting turn in full.
              // Never re-send a draft or adopt a version without its history.
              const conflict = unsent && data.code === 'context_stale';
              if (namedSite && targetSessionId === sessionId && (admittedUser || conflict)) {
                readingTerminalFrame = true;
                siteStreams.delete(ws);
                await syncSessionSnapshot(targetSessionId, () => ownsVersion(targetSessionId, selectedVersion),
                  admittedUser, conflict);
                if (!ownsRequest(targetSessionId)) { settleRejected(new Error(displayError)); ws.close(); return; }
              }
              sessionStore.setSessionIsRunning(targetSessionId, false);
            }
            if (!targetSessionId) {
              setIsRunning(false);
              setStatus(displayError);
            }
            settleRejected(new Error(displayError));
            ws.close();
            return;
        }

        // Some harnesses deliver the answer in message.finished and send a
        // separate, content-free run.finished. Only consider this request's reply.
        const terminal = adaptedFrame.runtimeEvent;
        if (data.role === 'assistant' && (data.done
          || (terminal?.type === 'message.finished' && terminal.run_id === clientRequestId && terminal.session_id === targetSessionId))
          && !['async_completion', 'outcome_confirmation', 'commentary', 'workflow_narration', 'model_output'].includes(data.presentation)
          && (String(data.content || '').trim() || data.content_blocks?.length)) {
          deliveredReplyId = String(data.message_id || '').trim();
        }
        if (data.done) {
          const outcomeStatus = String(data.outcome_status || '').trim().toLowerCase();
          const verificationSummary = outcomeVerificationSummary(data.outcome_validation);
          const payloadBackgroundActive = isForegroundChatRunning(data);
          if (targetSessionId && payloadBackgroundActive) {
            closeDisposition = 'background';
            workflowBackgroundSessions.add(targetSessionId);
            sessionStore.setSessionIsRunning(targetSessionId, true);
            sessionStore.setSessionStatus(
              targetSessionId,
              backgroundContinuationStatusText(true, false),
            );
            ws.close();
            settleResolved();
            return;
          }
          closeDisposition = 'terminal';
          if (targetSessionId) {
            workflowBackgroundSessions.delete(targetSessionId);
          }
          if (targetSessionId) {
            sessionStore.setSessionRunningTool(targetSessionId, null);
            sessionStore.setSessionPermissionRequest(targetSessionId, null);
          } else {
            sessionStore.setRunningTool(null);
            sessionStore.setPermissionRequest(null);
          }
          const remainingGuidance = targetSessionId ? getPendingGuidanceCount(targetSessionId) : 0;
          const interruptGuidance = targetSessionId ? getPendingGuidanceInterrupt(targetSessionId) : false;
          const backgroundActive = targetSessionId
            ? workflowBackgroundSessions.has(targetSessionId)
            : false;
          const nextStatus = backgroundContinuationStatusText(
            backgroundActive,
            remainingGuidance > 0,
            interruptGuidance,
          );
          if (remainingGuidance > 0 || backgroundActive) {
            if (targetSessionId) {
              sessionStore.setSessionIsRunning(targetSessionId, true);
              sessionStore.setSessionStatus(targetSessionId, nextStatus);
            } else {
              setIsRunning(true);
              setStatus(nextStatus);
            }
          } else {
            if (targetSessionId) {
              sessionStore.setSessionIsRunning(targetSessionId, false);
              sessionStore.setSessionStatus(
                targetSessionId,
                outcomeStatus === 'partial'
                  ? '部分完成'
                  : outcomeStatus === 'blocked'
                    ? '未验证'
                    : verificationSummary,
              );
            } else {
              setIsRunning(false);
              setStatus(
                outcomeStatus === 'partial'
                  ? '部分完成'
                  : outcomeStatus === 'blocked'
                    ? '未验证'
                    : verificationSummary,
              );
            }
          }
          const assistantMessageId = typeof data.message_id === 'string' ? data.message_id : '';
          const finishedRun = terminal?.type === 'run.finished'
            && terminal.run_id === clientRequestId && terminal.session_id === targetSessionId;
          const delivered = finishedRun ? terminal.outcome !== 'blocked' : !terminal && data.type === 'message';
          const finalReply = !settled && !backgroundActive && !data.background_running && !data.child_session_active
            && remainingGuidance === 0
            && !Number(data.pending_guidance_count || 0) && !data.guidance_worker_active && !data.question_request;
          if (finalReply && delivered && deliveredReplyId && targetSessionId
            && !['failed', 'cancelled', 'interrupted', 'blocked'].includes(outcomeStatus)) {
            sessionStore.recordCompletedReply(targetSessionId, deliveredReplyId);
          }
          const completedNativeReply = finalReply && requestSent && currentSessionId() === targetSessionId
            && selectedRuntimeId === 'tcode-native' && !options.async_continuation_id
            && finishedRun
            && data.role === 'assistant' && assistantMessageId && String(data.content || '').trim();
          if ((namedSite || reconcileStream) && finishedRun && targetSessionId) {
            readingTerminalFrame = true;
            siteStreams.delete(ws);
            const recovered = reconcileStream && await recoverStream(targetSessionId);
            const confirmed = ownsRequest(targetSessionId) &&
              await syncSessionSnapshot(targetSessionId, () => ownsVersion(targetSessionId, selectedVersion));
            if (confirmed && reconcileStream && !recovered && ownsRequest(targetSessionId)) runtimeWebSocketAdapter.reset(targetSessionId);
            if (!ownsRequest(targetSessionId)) { settleResolved(); ws.close(); return; }
          }
          if (terminal?.run_id === clientRequestId && terminal.session_id === targetSessionId) options.onDraftDelivery?.('received');
          settleResolved();
          ws.close();
          if (completedNativeReply) options.onNativeReplyCompleted?.(targetSessionId, assistantMessageId);
        }
      } catch (e) {
        console.error('Parse error:', e);
      }
    };

    ws.onerror = (error) => {
      if (settled || readingTerminalFrame) return;
      console.error('WebSocket error:', error);
      socketErrored = true;
      const targetSessionId = socketSessionId;
      if (targetSessionId) {
        sessionStore.setSessionStatus(targetSessionId, '连接出现异常，正在确认任务状态');
      } else {
        setStatus('连接出现异常，正在确认任务状态');
      }
    };

    ws.onclose = async (event) => {
      if (readingTerminalFrame) return;
      const targetSessionId = socketSessionId;
      unregisterChatSocket(ws);
      if (settled) return;
      if (options.round_ref && !requestSent) {
        sessionStore.setSessionIsRunning(targetSessionId, false);
        settleRejected(new Error('未连接到聊天服务，实验请求未发送'));
        return;
      }
      if (targetSessionId && cancelRequestedSessions.has(targetSessionId)) {
        sessionStore.setSessionRunningTool(targetSessionId, null);
        sessionStore.setSessionPermissionRequest(targetSessionId, null);
        sessionStore.setSessionQuestionRequest(targetSessionId, null);
        sessionStore.setSessionIsRunning(targetSessionId, false);
        sessionStore.setSessionStatus(targetSessionId, '已中止');
        closeDisposition = 'terminal';
        settleRejected(new Error('用户已中止'));
        return;
      }

      const online = typeof navigator === 'undefined' ? true : navigator.onLine;
      const closeKind = classifyChatSocketClose(event.code, online, closeDisposition);
      if (closeKind === 'auth' || closeKind === 'tenant') {
        const statusText = chatSocketCloseStatusText(closeKind);
        if (targetSessionId) {
          sessionStore.setSessionRunningTool(targetSessionId, null);
          sessionStore.setSessionPermissionRequest(targetSessionId, null);
          sessionStore.setSessionIsRunning(targetSessionId, false);
          sessionStore.setSessionStatus(targetSessionId, statusText);
        } else {
          sessionStore.setRunningTool(null);
          sessionStore.setPermissionRequest(null);
          setIsRunning(false);
          setStatus(statusText);
        }
        settleRejected(new Error(statusText));
        return;
      }

      const version = namedSite
        ? sessionStore.sessions().find(row => row.session_id === targetSessionId)?.metadata?.chat_version
        : undefined;
      const runtime = targetSessionId
        ? await getChatRuntimeStatus(targetSessionId, namedSite ? AbortSignal.timeout(6000) : undefined)
        : null;
      if (targetSessionId) {
        if (!ownsVersion(targetSessionId, version)) { settleResolved(); return; }
        const recovered = online && runtime ? await recoverStream(targetSessionId) : undefined;
        if (!ownsVersion(targetSessionId, version)) { settleResolved(); return; }
        const merged = await syncSessionSnapshot(targetSessionId, () => ownsVersion(targetSessionId, version));
        if (ownsRequest(targetSessionId) && merged) {
          if (recovered?.runs[clientRequestId]?.status === 'run.finished') options.onDraftDelivery?.('received');
          if (observedV2 && !namedSite && !recovered) runtimeWebSocketAdapter.reset(targetSessionId);
        }
        // A newer snapshot may have completed the task while we read history.
        if (!ownsRequest(targetSessionId) || (!merged && !ownsVersion(targetSessionId, version))) {
          settleResolved();
          return;
        }
      }

      if (runtime) {
        const running = isForegroundChatRunning(runtime);
        if (!running) {
          sessionStore.setSessionRunningTool(targetSessionId, null);
          sessionStore.setSessionPermissionRequest(targetSessionId, null);
        }
        sessionStore.setSessionIsRunning(targetSessionId, running);
        sessionStore.setSessionStatus(
          targetSessionId,
          running ? '连接已断开，任务在后台继续处理，正在同步状态' : '',
        );
        closeDisposition = running ? 'background' : 'terminal';
        settleResolved();
        return;
      }

      const statusText = chatSocketCloseStatusText(
        socketErrored && closeKind === 'network' ? 'network' : closeKind,
      );
      if (targetSessionId) {
        // Runtime status is temporarily unknown. Preserve the running state so
        // the visibility-aware poller can reconcile it when connectivity returns.
        sessionStore.setSessionIsRunning(targetSessionId, true);
        sessionStore.setSessionStatus(targetSessionId, statusText);
      } else {
        setIsRunning(true);
        setStatus(statusText);
      }
      closeDisposition = 'background';
      settleResolved();
    };
  });
}

function notifyWikiQueue(sessionId?: string | null, settled = false) {
  if (!sessionId || typeof window === 'undefined') return;
  const workspace = sessionStore.sessions().find(s => s.session_id === sessionId)?.workspace_id;
  if (workspace) window.dispatchEvent(new CustomEvent('tcode-wiki-progress', {detail: {workspace, settled}}));
}

export async function respondQuestion(requestId: string, answer: string, sessionId = sessionStore.currentSessionId()): Promise<void> {
  if (!sessionId) throw new Error('没有活动会话');

  const response = await fetch(`${API_BASE}/api/chat/question`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({
      session_id: sessionId,
      request_id: requestId,
      answer,
    }),
  });
  await requireInteractionSuccess(response);
  sessionStore.resolveQuestionHistory(requestId, answer, 'answered');
  if (sessionStore.getSessionRuntimeState(sessionId).questionRequest?.request_id === requestId) {
    sessionStore.setSessionQuestionRequest(sessionId, null);
    sessionStore.setSessionStatus(sessionId, '问题已回答，正在继续...');
  }
}

export async function respondQuestions(answers: Record<string, string>, sessionId: string): Promise<void> {
  const entries = Object.entries(answers);
  if (entries.length === 1) {
    await respondQuestion(entries[0][0], entries[0][1], sessionId);
    return;
  }
  const response = await fetch(`${API_BASE}/api/chat/question`, {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({session_id:sessionId, answers}),
  });
  await requireInteractionSuccess(response);
  for (const [requestId, answer] of Object.entries(answers)) {
    sessionStore.resolveQuestionHistory(requestId, answer, 'answered');
  }
  const current = sessionStore.getSessionRuntimeState(sessionId).questionRequest;
  if (current && current.request_id in answers) {
    sessionStore.setSessionQuestionRequest(sessionId, null);
    sessionStore.setSessionStatus(sessionId, '问题组已回答，正在继续...');
  }
}

async function requireInteractionSuccess(response: Response): Promise<void> {
  if (response.ok) return;
  const data = await response.json().catch(() => ({}));
  const detail = typeof data.detail === 'string' ? data.detail : data.detail?.message;
  throw new Error(response.status === 404
    ? '请求已过期或不可访问，请刷新会话确认最新状态。'
    : String(detail || `提交失败 (${response.status})，请重试。`));
}

export type OutcomeConfirmationDecision = 'accept' | 'modify';

export type OutcomeConfirmationResponse = {
  status: string;
  session_id: string;
  message_id: string;
  decision: OutcomeConfirmationDecision;
  confirmation_state: 'pending' | 'accepted' | 'modification_requested' | 'objective_failure' | 'repair_exhausted';
  verification?: Message['verification'];
  repair_guidance?: {
    message?: string;
    guidance_id?: string;
    sequence?: number;
    mode?: GuidanceMode;
    target_turn_id?: string;
    guidance_status?: GuidanceStatus;
  };
  timeline_message?: Message;
};

const outcomeConfirmationErrorMessage = (data: any) => {
  const detail = data?.detail;
  if (detail && typeof detail === 'object') {
    return String(detail.message || detail.code || '验收操作失败');
  }
  return String(detail || data?.error || '验收操作失败');
};

export async function confirmOutcomeResult(options: {
  sessionId: string;
  parentSessionId?: string;
  messageId: string;
  decision: OutcomeConfirmationDecision;
  feedback?: string;
  clientRequestId?: string;
  maxRepairAttempts?: number;
}): Promise<OutcomeConfirmationResponse> {
  const clientRequestId = options.clientRequestId || generateId();
  const resp = await fetch(`${API_BASE}/api/chat/outcome-confirmation`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({
      session_id: options.sessionId,
      parent_session_id: options.parentSessionId,
      message_id: options.messageId,
      decision: options.decision,
      feedback: options.feedback || '',
      client_request_id: clientRequestId,
      max_repair_attempts: options.maxRepairAttempts,
    }),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(outcomeConfirmationErrorMessage(data));
  }

  const verification = sanitizeMessageVerification(data.verification);
  const repairGuidance = data.repair_guidance && typeof data.repair_guidance === 'object'
    ? data.repair_guidance
    : undefined;
  const timelineMessage = data.timeline_message && typeof data.timeline_message === 'object'
    ? data.timeline_message as Message
    : undefined;

  updateSessionMessages(options.sessionId, (previous) => {
    const updated = previous.map((message) => (
      message.id === options.messageId && verification
        ? { ...message, verification }
        : message
    ));
    if (timelineMessage && !updated.some((message) => message.id === timelineMessage.id)) {
      updated.push(timelineMessage);
    }
    const guidanceId = String(repairGuidance?.guidance_id || '').trim();
    const guidanceMessage = String(repairGuidance?.message || '').trim();
    if (
      guidanceMessage &&
      !updated.some((message) => (
        message.metadata?.guidance?.id === guidanceId ||
        (message.role === 'user' && message.content.trim() === guidanceMessage)
      ))
    ) {
      updated.push({
        id: generateId(),
        role: 'user',
        content: guidanceMessage,
        presentation: 'outcome_confirmation',
        metadata: {
          guidance: {
            id: guidanceId || undefined,
            sequence: Number.isFinite(Number(repairGuidance?.sequence))
              ? Number(repairGuidance?.sequence)
              : undefined,
            mode: repairGuidance?.mode || 'queue',
            target_turn_id: repairGuidance?.target_turn_id,
          },
        },
      });
    }
    return updated;
  });

  const pendingGuidanceCount = Math.max(0, Number(data.pending_guidance_count || 0));
  const guidanceWorkerActive = Boolean(data.guidance_worker_active);
  const running = Boolean(data.running || pendingGuidanceCount > 0 || guidanceWorkerActive);
  updatePendingGuidanceMeta(
    options.sessionId,
    pendingGuidanceCount,
    guidanceWorkerActive,
    Boolean(data.pending_guidance_interrupt),
  );
  sessionStore.setSessionIsRunning(options.sessionId, running);
  if (data.task_runtime) sessionStore.setSessions(previous => previous.map(session =>
    session.session_id === options.sessionId ? { ...session, task_runtime: data.task_runtime } : session,
  ));
  sessionStore.setSessionStatus(
    options.sessionId,
    data.confirmation_state === 'accepted'
      ? (verification?.advisory ? '已接受当前结果并完成' : '已确认当前结果')
      : data.confirmation_state === 'objective_failure'
        ? '客观验证未通过，需要修改'
        : data.confirmation_state === 'repair_exhausted'
          ? '已达到验证重试上限，可保存或发布为实验性 Workflow'
        : '修改要求已进入任务队列',
  );

  return {
    status: String(data.status || ''),
    session_id: String(data.session_id || options.sessionId),
    message_id: String(data.message_id || options.messageId),
    decision: data.decision === 'modify' ? 'modify' : 'accept',
    confirmation_state: (
      ['pending', 'accepted', 'modification_requested', 'objective_failure', 'repair_exhausted'].includes(
        String(data.confirmation_state || ''),
      )
        ? data.confirmation_state
        : 'pending'
    ),
    verification,
    repair_guidance: repairGuidance,
    timeline_message: timelineMessage,
  } as OutcomeConfirmationResponse;
}

export async function respondPermission(requestId: string, response: 'once' | 'always' | 'reject' | 'allow', sessionId = sessionStore.currentSessionId()): Promise<void> {
  if (!sessionId) throw new Error('没有活动会话');
  const identity = composerIdentity();

  const result = await fetch(`${API_BASE}/api/chat/permission`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({
      session_id: sessionId,
      request_id: requestId,
      response,
    }),
  });
  await requireInteractionSuccess(result);
  if (identity === composerIdentity()) {
    sessionStore.setSessions(items => items.map(s => s.session_id === sessionId && s.pending_permission_id === requestId
      ? {...s,pending_permission_id:''} : s));
  }
}

/** Stop one observed reply. Never retry via a WebSocket or whole-session cancellation. */
export async function stopReply(sessionId: string, replyId: string): Promise<void> {
  if (!sessionId || !replyId) throw new Error('当前没有可停止的回复');
  const params = new URLSearchParams({ session_id: sessionId, reply_id: replyId });
  const response = await fetch(`${API_BASE}/api/chat/stop-reply?${params}`, {
    method: 'POST', redirect: 'error',
  });
  const result = await response.json().catch(() => null);
  if (response.status === 409) throw new Error('回复已变化，请核对当前会话');
  if (!response.ok || result?.status !== 'stopping' || result?.session_id !== sessionId || result?.reply_id !== replyId) {
    throw new Error('未能确认停止，请查看最新状态');
  }
  // Only the original stream can declare itself stopped. A delayed response
  // might arrive after the next queued message has already begun.
}

export async function cancelMessage(targetTurn?: string): Promise<void> {
  const { currentSessionId } = sessionStore;
  const sessionId = currentSessionId();
  const identity = composerIdentity();
  if (!sessionId) return;

  cancelRequestedSessions.add(sessionId);
  sessionStore.setSessionStatus(sessionId, '正在中止…');
  sessionStore.setSessionRunningTool(sessionId, null);
  sessionStore.setSessionPermissionRequest(sessionId, null);
  sessionStore.setSessionQuestionRequest(sessionId, null);

  try {
    const resp = await cancelSessionRun(sessionId, {
      clear_guidance: true, preserve_paused: !namedSite, target_turn_id: targetTurn,
    });
    if (composerIdentity() !== identity) return;

    sessionStore.setSessionRunningTool(sessionId, null);
    sessionStore.setSessionPermissionRequest(sessionId, null);
    sessionStore.setSessionQuestionRequest(sessionId, null);
    sessionStore.setSessionIsRunning(sessionId, false);
    sessionStore.setSessionStatus(sessionId, '已取消');
    markLastAssistantCancelledForSession(sessionId);

    const cancelledDescendants = Array.isArray((resp as any).cancelled_descendant_session_ids)
      ? (resp as any).cancelled_descendant_session_ids
      : [];
    for (const descendantSessionId of cancelledDescendants) {
      const normalizedId = String(descendantSessionId || '').trim();
      if (!normalizedId) continue;
      sessionStore.upsertSubagentState({
        parent_session_id: sessionId,
        session_id: normalizedId,
        status: 'idle',
        message: '已随主会话一起中止',
      });
      sessionStore.appendSubagentChat({
        session_id: normalizedId,
        role: 'system',
        content: '[已中止] 主会话已停止，该子代理回合已一并中止。',
        timestamp: Date.now(),
      });
    }

    const rejectActive = activeChatRejects.get(sessionId);
    if (rejectActive) {
      activeChatRejects.delete(sessionId);
      rejectActive(new Error('用户已取消'));
    }
  } catch (e) {
    cancelRequestedSessions.delete(sessionId);
    console.error('Cancel error:', e);
    if (composerIdentity() === identity) sessionStore.setSessionStatus(sessionId, e instanceof Error ? `取消失败: ${e.message}` : '取消失败，请重试');
    throw e;
  }
}

export type ChatRuntimeStatus = {
  pending_permission_id?: string;
  session_id: string;
  running: boolean;
  chat_running?: boolean;
  background_running?: boolean;
  question_request?: QuestionRequest | null;
  question_requests?: QuestionRequest[];
  workflow_background_active?: boolean;
  child_session_active?: boolean;
  pending_guidance_count: number;
  pending_guidance_interrupt?: boolean;
  guidance_worker_active?: boolean;
  pending_steer_count?: number;
  pending_queue_count?: number;
};

export type GuidanceMode = 'steer' | 'queue';
export type GuidanceStatus =
  | 'classifying'
  | 'pending'
  | 'claimed'
  | 'deferred'
  | 'applying'
  | 'applied'
  | 'superseded'
  | 'cancelled'
  | 'failed';

export type ChatGuidanceQueueItem = {
  editable?: boolean;
  id: string;
  message: string;
  sequence?: number;
  mode?: GuidanceMode;
  status?: GuidanceStatus;
  target_turn_id?: string;
  received_phase?: string;
  claimed_safe_point?: string;
  deferred_reason?: string;
  effect?: string;
  failure_code?: string;
  version?: number;
  interrupt?: boolean;
  source?: string;
  created_at?: string | number;
  updated_at?: string | number;
  applied_at?: string | number;
};

export type ChatGuidanceQueue = ChatRuntimeStatus & {
  active_turn_id?: string;
  reply_id?: string;
  status: string;
  items: ChatGuidanceQueueItem[];
  deleted_guidance_id?: string;
};

export type CancelSessionOptions = {
  target_turn_id?: string;
  notify_parent?: boolean;
  auto_replan?: boolean;
  controller_session_id?: string;
  clear_guidance?: boolean;
  preserve_paused?: boolean;
};

function normalizeChatGuidanceQueue(
  data: any,
  sessionId: string,
  fallbackStatus = 'ok',
): ChatGuidanceQueue {
  const normalized: ChatGuidanceQueue = {
    active_turn_id: typeof data?.active_turn_id === 'string' ? data.active_turn_id : undefined,
    reply_id: typeof data?.reply_id === 'string' ? data.reply_id : undefined,
    status: String(data?.status || fallbackStatus),
    session_id: String(data?.session_id || sessionId),
    running: isForegroundChatRunning(data || {}),
    chat_running: typeof data?.chat_running === 'boolean' ? data.chat_running : undefined,
    background_running: Boolean(data?.background_running),
    workflow_background_active: Boolean(data?.workflow_background_active),
    child_session_active: Boolean(data?.child_session_active),
    pending_guidance_count: Math.max(0, Number(data?.pending_guidance_count || 0)),
    pending_guidance_interrupt: Boolean(data?.pending_guidance_interrupt),
    guidance_worker_active: Boolean(data?.guidance_worker_active),
    pending_steer_count: Math.max(0, Number(data?.pending_steer_count || 0)),
    pending_queue_count: Math.max(0, Number(data?.pending_queue_count || 0)),
    deleted_guidance_id: typeof data?.deleted_guidance_id === 'string' ? data.deleted_guidance_id : undefined,
    items: Array.isArray(data?.items)
      ? data.items
          .map((item: any) => ({
            id: String(item?.id || '').trim(),
            ...(item?.editable === true && typeof item.message === "string" ? {editable:true} : {}),
            message: String(item?.message || item?.message_preview || '').trim(),
            sequence: Number.isFinite(Number(item?.sequence)) ? Number(item.sequence) : undefined,
            mode: item?.mode === 'steer' || item?.mode === 'queue' ? item.mode : undefined,
            status: typeof item?.status === 'string' ? item.status as GuidanceStatus : undefined,
            target_turn_id: String(item?.target_turn_id || '').trim() || undefined,
            received_phase: String(item?.received_phase || '').trim() || undefined,
            claimed_safe_point: String(item?.claimed_safe_point || '').trim() || undefined,
            deferred_reason: String(item?.deferred_reason || '').trim() || undefined,
            effect: String(item?.effect || '').trim() || undefined,
            failure_code: String(item?.failure_code || '').trim() || undefined,
            version: Number.isFinite(Number(item?.version)) ? Number(item.version) : undefined,
            interrupt: Boolean(item?.interrupt || item?.mode === 'steer'),
            source: String(item?.source || '').trim() || undefined,
            created_at: item?.created_at ?? undefined,
            updated_at: item?.updated_at ?? undefined,
            applied_at: item?.applied_at ?? undefined,
          }))
          .filter((item: ChatGuidanceQueueItem) => item.id && item.message)
      : [],
  };

  // Pending user messages and relayed notes share the same server receipt IDs.
  sessionStore.setGuidanceStatuses(normalized.session_id,
    Object.fromEntries(normalized.items.map(item => [item.id,
      item.status === 'pending' && item.deferred_reason === 'user_paused' ? 'paused' : item.status || 'pending',
    ])));
  updatePendingGuidanceMeta(
    normalized.session_id,
    normalized.pending_guidance_count,
    Boolean(normalized.guidance_worker_active),
    Boolean(normalized.pending_guidance_interrupt),
  );
  return normalized;
}

export async function getChatGuidanceQueue(sessionId: string, signal?: AbortSignal): Promise<ChatGuidanceQueue> {
  if (!sessionId) {
    throw new Error('没有活动会话');
  }

  const url = `${API_BASE}/api/chat/guidance/${encodeURIComponent(sessionId)}`;
  const resp = await (signal ? fetch(url, { signal }) : fetch(url));
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(String(data?.detail || data?.error || '读取排队指导失败'));
  }
  return normalizeChatGuidanceQueue(data, sessionId);
}

export async function changeChatQueue(session:string, action:'edit'|'pause'|'resume'|'steer',
  items:ChatGuidanceQueueItem[], message?:string, turn?:string) {
  const response = await fetch(API_BASE + '/api/chat/guidance/' + encodeURIComponent(session), {
    method:'PATCH', headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action, versions:Object.fromEntries(items.map(i=>[i.id,i.version])), message, target_turn_id:turn}),
  });
  if (!response.ok) {
    const data = await response.json().catch(()=>({}));
    throw new Error(data?.detail?.message || (typeof data?.detail === 'string' && data.detail) || '队列更新失败，请重新核对');
  }
  if (!namedSite) notifyQueueChange(session);
}

export async function deleteChatGuidanceItem(
  sessionId: string,
  guidanceId: string,
  expectedVersion?: number,
): Promise<ChatGuidanceQueue> {
  if (!sessionId) {
    throw new Error('没有活动会话');
  }
  if (!guidanceId) {
    throw new Error('缺少排队项 ID');
  }

  const resp = await fetch(
    `${API_BASE}/api/chat/guidance/${encodeURIComponent(sessionId)}/${encodeURIComponent(guidanceId)}`
      + (expectedVersion == null ? '' : '?expected_version=' + expectedVersion),
    { method: 'DELETE' },
  );
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(String(data?.detail?.message || data?.detail || data?.error || '取消发送失败'));
  }
  if (!namedSite) notifyQueueChange(sessionId);
  return normalizeChatGuidanceQueue(data, sessionId, 'deleted');
}

const recoverablePermissions = new WeakSet<object>();
const latestPermissionPoll = new Map<string, symbol>();
export async function getChatRuntimeStatus(sessionId: string, signal?: AbortSignal): Promise<ChatRuntimeStatus | null> {
  // Callers may start polling inside a Solid effect: this snapshot must not
  // subscribe that effect to the runtime state it is about to update.
  const questionAtStart = untrack(() => sessionStore.getSessionRuntimeState(sessionId).questionRequest);
  const {permissionRequest:permissionAtStart,permissionRevision,runningRevision} = untrack(() => sessionStore.getSessionRuntimeState(sessionId));
  const identity = untrack(composerIdentity);
  const pollKey = JSON.stringify([identity, sessionId]);
  const poll = Symbol();
  const socket = activeChatSockets.get(sessionId);
  const tracker = socket && siteStreams.get(socket);
  const last = tracker?.last;
  latestPermissionPoll.set(pollKey, poll);
  try {
    const url = `${API_BASE}/api/chat/status/${encodeURIComponent(sessionId)}`;
    const resp = await (signal ? fetch(url, { signal }) : fetch(url));
    if (!resp.ok) return null;
    const data = await resp.json();
    if (signal?.aborted || composerIdentity() !== identity || (data.session_id && data.session_id !== sessionId)) return null;
    if (latestPermissionPoll.get(pollKey) === poll && 'active_desktop_permission_mode' in data) {
      sessionStore.setSessionDesktopApprovalStatus(sessionId, data.permission_review ?? null,
        data.active_desktop_permission_mode ?? null);
    }
    if ('permission_request' in data && latestPermissionPoll.get(pollKey) === poll &&
        sessionStore.getSessionRuntimeState(sessionId).permissionRevision === permissionRevision) {
      const p = data.permission_request;
      if (p?.session_id === sessionId && p.request_id && p.tool_name) {
        if (permissionAtStart?.request_id !== p.request_id) sessionStore.setSessionPermissionRequest(sessionId, p);
        recoverablePermissions.add(sessionStore.getSessionRuntimeState(sessionId).permissionRequest!);
      } else if (permissionAtStart && recoverablePermissions.has(permissionAtStart)) {
        sessionStore.setSessionPermissionRequest(sessionId, null);
      }
    }
    const normalized: ChatRuntimeStatus = {
      pending_permission_id: data.permission_request?.session_id === sessionId && data.permission_request?.tool_name
        ? data.permission_request.request_id : undefined,
      session_id: String(data.session_id || sessionId),
      running: isForegroundChatRunning(data),
      chat_running: typeof data.chat_running === 'boolean' ? data.chat_running : undefined,
      background_running: Boolean(data.background_running),
      question_request: data.question_request?.request_id && data.question_request?.question
        && data.question_request.session_id === sessionId
        ? { ...data.question_request, question: { ...data.question_request.question, display: data.question_request.question.display || undefined } }
        : null,
      question_requests: Array.isArray(data.question_requests)
        ? data.question_requests.filter((item: QuestionRequest) => item.request_id && item.question && item.session_id === sessionId)
        : undefined,
      workflow_background_active: Boolean(data.workflow_background_active),
      child_session_active: Boolean(data.child_session_active),
      pending_guidance_count: Math.max(0, Number(data.pending_guidance_count || 0)),
      pending_guidance_interrupt: Boolean(data.pending_guidance_interrupt),
      guidance_worker_active: Boolean(data.guidance_worker_active),
      pending_steer_count: Math.max(0, Number(data.pending_steer_count || 0)),
      pending_queue_count: Math.max(0, Number(data.pending_queue_count || 0)),
    };
    // A request started before a socket opened or finished cannot own the next turn.
    if (latestPermissionPoll.get(pollKey) === poll && !hasActiveChatSocket(sessionId)
        && sessionStore.getSessionRuntimeState(sessionId).runningRevision === runningRevision) {
      sessionStore.setSessionDeliveryTurnRunning(sessionId, Boolean(
        (data.direct_running ?? data.running) || data.harness_running || data.pending_guidance_count,
      ));
    }
    // Do not overwrite a newer socket event/answer with an in-flight HTTP snapshot.
    if ('question_request' in data && sessionStore.getSessionRuntimeState(sessionId).questionRequest === questionAtStart) {
      if (normalized.question_requests) {
        const liveIds = new Set(normalized.question_requests.map(item => item.request_id));
        for (const item of normalized.question_requests) {
          const resolved = sessionStore.questionHistory().some(history => history.request_id === item.request_id && history.status !== 'pending');
          if (!resolved) sessionStore.addQuestionHistory(item);
        }
        for (const item of sessionStore.questionHistory()) {
          if (item.session_id === sessionId && item.status === 'pending' && !liveIds.has(item.request_id)) {
            sessionStore.resolveQuestionHistory(item.request_id, '', 'error');
          }
        }
      }
      const pending = normalized.question_request;
      const alreadyResolved = pending && sessionStore.questionHistory().some(
        item => item.request_id === pending.request_id && item.status !== 'pending',
      );
      if (pending && !alreadyResolved) {
        // Preserve object identity so polling cannot erase an answer being typed.
        if (pending.request_id !== questionAtStart?.request_id) {
          sessionStore.setSessionQuestionRequest(sessionId, pending);
          sessionStore.addQuestionHistory(pending);
        }
        sessionStore.setSessionStatus(sessionId, '需要回答问题');
      } else if (!pending && questionAtStart) {
        sessionStore.setSessionQuestionRequest(sessionId, null);
        sessionStore.resolveQuestionHistory(questionAtStart.request_id, '', 'error');
      }
    }
    if (normalized.workflow_background_active && normalized.running) {
      workflowBackgroundSessions.add(normalized.session_id);
    } else if (!normalized.running) {
      workflowBackgroundSessions.delete(normalized.session_id);
    }
    updatePendingGuidanceMeta(
      normalized.session_id,
      normalized.pending_guidance_count,
      Boolean(normalized.guidance_worker_active),
      Boolean(normalized.pending_guidance_interrupt),
    );
    if (!namedSite && data.session_id === sessionId && latestPermissionPoll.get(pollKey) === poll)
      reportPausedQueue(sessionId, data.paused_queue_count);
    if (tracker && tracker.last === last && latestPermissionPoll.get(pollKey) === poll &&
        activeChatSockets.get(sessionId) === socket && data.session_id === sessionId) {
      if (normalized.running || data.chat_running !== false || data.permission_request || data.question_request ||
          normalized.question_requests?.length || normalized.pending_guidance_count || normalized.guidance_worker_active) tracker.idle = 0;
      else if (Date.now() - tracker.last > 8000 && ++tracker.idle >= 2) void tracker.reconcile().catch(() => {});
    }
    return normalized;
  } catch {
    return null;
  } finally {
    if (latestPermissionPoll.get(pollKey) === poll) latestPermissionPoll.delete(pollKey);
  }
}

export type GuideRunningSessionOptions = {
  draftHeaders?: Record<string, string>;
  mode?: GuidanceMode;
  interrupt?: boolean;
  cancel_descendants?: boolean;
  client_request_id?: string;
  target_turn_id?: string;
  apply_policy?: 'next_safe_point' | 'after_current_tool';
  descendant_policy?: 'preserve' | 'cancel_invalidated' | 'cancel_all';
  supersedes_guidance_id?: string;
  output_format?: Record<string, any>;
  outcome_contract?: Record<string, any>;
  file_refs?: WorkspaceFileRef[];
  session_id?: string;
};

export type GuideSessionResponse = ChatRuntimeStatus & {
  status: string;
  guidance_id?: string;
  client_request_id?: string;
  requested_mode?: GuidanceMode;
  accepted_mode?: GuidanceMode;
  target_turn_id?: string;
  sequence?: number;
  guidance_status?: GuidanceStatus;
  apply_state?: string;
  downgrade_reason?: string;
  interrupt_requested?: boolean;
  cancel_descendants_requested?: boolean;
  goal_replaced?: boolean;
  cancelled_descendant_session_ids?: string[];
  cancelled_worker_session_ids?: string[];
};

export async function cancelSessionRun(
  sessionId: string,
  options: CancelSessionOptions = {},
): Promise<ChatRuntimeStatus & {
  status: string;
  cancelled_worker_task?: boolean;
  cancelled_descendant_session_ids?: string[];
  parent_notified_session_ids?: string[];
  replan_session_id?: string;
  replan_queued?: boolean;
}> {
  if (!sessionId) {
    throw new Error('没有活动会话');
  }

  const sessionSocket = activeChatSockets.get(sessionId);
  if (!namedSite && sessionSocket && sessionSocket.readyState === WebSocket.OPEN) {
    sessionSocket.send(
      JSON.stringify({
        action: 'cancel',
        session_id: sessionId,
      })
    );
  }

  const params = new URLSearchParams();
  params.set('session_id', sessionId);
  if (options.notify_parent) params.set('notify_parent', 'true');
  if (options.auto_replan) params.set('auto_replan', 'true');
  if (options.controller_session_id) params.set('controller_session_id', options.controller_session_id);
  if (options.clear_guidance) params.set('clear_guidance', 'true');
  if (options.preserve_paused && !namedSite) params.set('preserve_paused', 'true');
  if (namedSite && options.target_turn_id) params.set('target_turn_id', options.target_turn_id);

  const resp = await fetch(`${API_BASE}/api/chat/cancel?${params.toString()}`, {
    method: 'POST',
  });

  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(String(data?.detail || data?.error || '取消请求失败'));
  }

  const normalized = {
    status: String(data.status || 'cancelled'),
    session_id: String(data.session_id || sessionId),
    running: isForegroundChatRunning(data),
    chat_running: typeof data.chat_running === 'boolean' ? data.chat_running : undefined,
    background_running: Boolean(data.background_running),
    pending_guidance_count: Math.max(0, Number(data.pending_guidance_count || 0)),
    pending_guidance_interrupt: Boolean(data.pending_guidance_interrupt),
    guidance_worker_active: Boolean(data.guidance_worker_active),
    cancelled_worker_task: Boolean(data.cancelled_worker_task),
    cancelled_descendant_session_ids: Array.isArray(data.cancelled_descendant_session_ids)
      ? data.cancelled_descendant_session_ids.map((item: any) => String(item || '')).filter(Boolean)
      : [],
    parent_notified_session_ids: Array.isArray(data.parent_notified_session_ids)
      ? data.parent_notified_session_ids.map((item: any) => String(item || '')).filter(Boolean)
      : [],
    replan_session_id: String(data.replan_session_id || ''),
    replan_queued: Boolean(data.replan_queued),
  };

  const socketToClose = activeChatSockets.get(normalized.session_id);
  if (socketToClose) {
    try {
      socketToClose.close();
    } catch {}
    unregisterChatSocket(socketToClose);
  }
  updatePendingGuidanceMeta(
    normalized.session_id,
    normalized.pending_guidance_count,
    Boolean(normalized.guidance_worker_active),
    Boolean(normalized.pending_guidance_interrupt),
  );
  return normalized;
}

export async function guideSession(
  sessionId: string,
  message: string,
  options: Omit<GuideRunningSessionOptions, 'session_id'> = {},
): Promise<GuideSessionResponse> {
  if (!sessionId) {
    throw new Error('没有活动会话');
  }

  const resp = await fetch(`${API_BASE}/api/chat/guide`, {
    method: 'POST',
    headers: {
      ...options.draftHeaders,
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({
      session_id: sessionId,
      message,
      mode: options.mode,
      client_request_id: options.client_request_id || generateId(),
      target_turn_id: options.target_turn_id,
      apply_policy: options.apply_policy || 'next_safe_point',
      descendant_policy: options.descendant_policy || 'preserve',
      supersedes_guidance_id: options.supersedes_guidance_id,
      interrupt: Boolean(options.interrupt),
      cancel_descendants: Boolean(options.cancel_descendants),
      output_format: options.output_format,
      outcome_contract: options.outcome_contract,
      file_refs: options.file_refs,
    }),
  });

  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    const detail = typeof data?.detail === 'string' ? data.detail : data?.detail?.message;
    throw new Error(String(detail || data?.error || '消息提交失败'));
  }

  const normalized = {
    status: String(data.status || 'queued'),
    guidance_id: typeof data.guidance_id === 'string' ? data.guidance_id : undefined,
    client_request_id: typeof data.client_request_id === 'string' ? data.client_request_id : undefined,
    requested_mode: data.requested_mode === 'steer' || data.requested_mode === 'queue' ? data.requested_mode : undefined,
    accepted_mode: data.accepted_mode === 'steer' || data.accepted_mode === 'queue' ? data.accepted_mode : undefined,
    target_turn_id: typeof data.target_turn_id === 'string' ? data.target_turn_id : undefined,
    sequence: Number.isFinite(Number(data.sequence)) ? Number(data.sequence) : undefined,
    guidance_status: typeof data.guidance_status === 'string' ? data.guidance_status as GuidanceStatus : undefined,
    apply_state: typeof data.apply_state === 'string' ? data.apply_state : undefined,
    downgrade_reason: typeof data.downgrade_reason === 'string' ? data.downgrade_reason : undefined,
    interrupt_requested: Boolean(data.interrupt_requested),
    cancel_descendants_requested: Boolean(data.cancel_descendants_requested),
    goal_replaced: Boolean(data.goal_replaced),
    cancelled_descendant_session_ids: Array.isArray(data.cancelled_descendant_session_ids)
      ? data.cancelled_descendant_session_ids
          .map((item: any) => String(item || ''))
          .filter(Boolean)
      : [],
    cancelled_worker_session_ids: Array.isArray(data.cancelled_worker_session_ids)
      ? data.cancelled_worker_session_ids
          .map((item: any) => String(item || ''))
          .filter(Boolean)
      : [],
    session_id: String(data.session_id || sessionId),
    running: isForegroundChatRunning(data),
    chat_running: typeof data.chat_running === 'boolean' ? data.chat_running : undefined,
    background_running: Boolean(data.background_running),
    pending_guidance_count: Math.max(0, Number(data.pending_guidance_count || 0)),
    pending_guidance_interrupt: Boolean(data.pending_guidance_interrupt),
    guidance_worker_active: Boolean(data.guidance_worker_active),
    pending_steer_count: Math.max(0, Number(data.pending_steer_count || 0)),
    pending_queue_count: Math.max(0, Number(data.pending_queue_count || 0)),
  };

  updatePendingGuidanceMeta(
    normalized.session_id,
    normalized.pending_guidance_count,
    Boolean(normalized.guidance_worker_active),
    Boolean(normalized.pending_guidance_interrupt),
  );
  if (normalized.interrupt_requested && activeWsSessionId === normalized.session_id) {
    activeWsSessionId = null;
  }
  if (!namedSite && (normalized.accepted_mode === 'queue' || options.mode === 'queue'))
    notifyQueueChange(sessionId);
  return normalized;
}

export async function guideRunningSession(
  message: string,
  options: GuideRunningSessionOptions = {},
): Promise<GuideSessionResponse> {
  const sessionId = options.session_id || sessionStore.currentSessionId();
  if (!sessionId) {
    throw new Error('没有活动会话');
  }

  const normalized = await guideSession(sessionId, message, options);
  if (sessionStore.currentSessionId() === normalized.session_id) {
    sessionStore.setIsRunning(
      Boolean(
        normalized.running ||
        normalized.pending_guidance_count > 0 ||
        normalized.guidance_worker_active,
      ),
    );
  }
  return normalized;
}
