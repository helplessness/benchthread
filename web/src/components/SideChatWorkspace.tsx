import { For, Show, createEffect, createMemo, createSignal, on, onCleanup, untrack } from 'solid-js';
import {
  cancelSessionRun,
  chatWithSubagent,
  getChatRuntimeStatus,
  getSession,
  getSubagents,
  getSideChats,
  injectSideChat,
  receiveSideChatRelay,
  getTeamWorkers,
  teamChat,
  type SubagentItem,
} from '../api/client';
import { sanitizeVisibleMessages, sessionStore, type Message, type QuestionRequest, type ToolCall } from '../stores/session';
import { composerDrafts, composerKey } from '../stores/composer';
import { getModels } from '../api/catalog';
import MessageInput from './MessageInput';
import { refreshAccount } from '../desktop-app/benchThread';
import { createSiteModels, managedModel, sideApproval, siteAttachmentError } from './composer/SiteInference';
import { desktopPrincipal, openSessionEditor, type TextReservation } from '../stores/desktopDraft';
import { PendingDrafts } from './composer/LocalDrafts';
import { buildFinalMessage, isImageAttachment } from './composer/messagePayload';
import { type createComposerPrediction, latestAssistantReply } from './composer/createComposerPrediction';
import { applySideChatText, readSideChatSelection, saveSideChatSelection, sideChatDraftKey, type SideChatActions } from '../utils/sideChat';
import { createPageVisibleSignal } from '../utils/pageVisibility';
import { getToolTextDisplayStats } from '../utils/toolTextDisplay';
import { toolDisplayLabel } from '../utils/userFacingLabels';
import { getToolRuntimeSummary, getToolVerificationLabel } from '../utils/toolRuntime';
import MarkdownContent from './MarkdownContent';
import StructuredContentBlocks from './StructuredContentBlocks';
import SideChatTranscript from './SideChatTranscript';
import { agentDisplayLabel } from './composer/executionLabels';
import QuestionCard from './QuestionCard';
import InteractionPanel from './composer/InteractionPanel';
import { collaborationActorLabel, isWorkflowExecutionSession } from '../utils/collaborationTasks';
import { generateId } from '../utils/id';

type SideChatWorkspaceProps = {
  active?: boolean;
  selectedSessionId?: string;
  pending?: boolean;
  onSelectedSessionChange?: (sessionId: string) => void;
  onClose?: () => void;
  onQuote?: (text: string) => void;
  sideOnly?: boolean;
  onNewChat?: () => Promise<void>;
  onOpenSkills?: () => void;
  onOpenModelSettings?: () => void;
  onDeleted?: () => void;
};

type RuntimeSnapshot = {
  running?: boolean;
  pending_guidance_count?: number;
  guidance_worker_active?: boolean;
  status?: string;
};

type SideMessageScrollMode = 'force-bottom' | 'follow-if-near-bottom';

const isSideQuestionItem = (item: SubagentItem) => {
  const title = String(item.title || '').trim();
  const displayName = String(item.display_name || '').trim();
  return Boolean(item.side_question) || title.includes('旁路提问') || displayName === '旁路提问';
};

const messageRoleLabel = (role?: string) => {
  switch (String(role || '').trim().toLowerCase()) {
    case 'user':
      return '';
    case 'system':
      return '系统';
    case 'tool':
      return '工具';
    default:
      return '助手';
  }
};

const messageRoleClass = (role?: string) => {
  switch (String(role || '').trim().toLowerCase()) {
    case 'user':
      return 'border-[#2f4552] bg-[#101920]';
    case 'system':
      return 'border-[#4f3f20] bg-[#19160f]';
    case 'tool':
      return 'border-[#38424b] bg-[#10161a]';
    default:
      return 'border-[#2a3136] bg-[#13191d]';
  }
};

const formatToolArguments = (argumentsValue?: Record<string, any>) => {
  try {
    return JSON.stringify(argumentsValue || {}, null, 2);
  } catch (error) {
    console.error('Tool arguments stringify failed:', error);
    return String(argumentsValue ?? '');
  }
};

const formatToolState = (state?: string) => {
  switch (String(state || '').trim().toLowerCase()) {
    case 'running':
      return '运行中';
    case 'completed':
      return '已完成';
    case 'error':
      return '错误';
    case 'skipped':
      return '已跳过';
    case 'interrupted':
      return '已中断';
    case 'pending':
      return '等待中';
    default:
      return state || '未知状态';
  }
};

const getToolDetailKey = (tool: ToolCall, index: number) => {
  if (tool.call_id) return tool.call_id;
  return `${tool.tool_name}:${index}`;
};

function SideToolCall(props: { messageId: string; tool: ToolCall; index: number }) {
  const detailKey = createMemo(() => getToolDetailKey(props.tool, props.index));
  const isCollapsed = createMemo(() =>
    sessionStore.isMessageToolDetailsCollapsed(props.messageId, detailKey())
  );
  const hasArguments = createMemo(() => Object.keys(props.tool.arguments || {}).length > 0);
  const hasResult = createMemo(
    () => Boolean(props.tool.output || props.tool.error || ['completed', 'error', 'skipped', 'interrupted'].includes(String(props.tool.state || '')))
  );
  const runtimeSummary = createMemo(() => getToolRuntimeSummary(props.tool));
  const argumentsText = createMemo(() => formatToolArguments(props.tool.arguments));
  const argumentStats = createMemo(() => getToolTextDisplayStats(argumentsText()));
  const resultText = createMemo(() => getToolVerificationLabel(props.tool)
    ? `操作已发送；此条记录不代表任务完成，实际效果请查看后续观察。\n${props.tool.output || ''}`.trim()
    : props.tool.error || props.tool.output || '（无返回内容）');
  const resultStats = createMemo(() => getToolTextDisplayStats(resultText()));
  const detailLabel = createMemo(() => {
    if (getToolVerificationLabel(props.tool)) return '动作回执';
    if (props.tool.error) return '错误返回';
    if (props.tool.output) return '返回结果';
    if (props.tool.state === 'completed') return '返回结果';
    if (props.tool.state === 'error') return '错误返回';
    if (props.tool.state === 'skipped') return '未执行（已被新指导替代）';
    if (props.tool.state === 'interrupted') return '中断结果';
    return '调用详情';
  });

  return (
    <div class="overflow-hidden rounded-2xl border border-[#2a3136] bg-[#13191d] shadow-[0_10px_24px_rgba(0,0,0,0.14)]">
      <button
        type="button"
        class="flex w-full items-center justify-between gap-3 px-4 py-3 text-left transition-colors hover:bg-[#182027]"
        aria-expanded={!isCollapsed()}
        onClick={() => sessionStore.setMessageToolDetailsCollapsed(props.messageId, detailKey(), !isCollapsed())}
      >
        <span class="min-w-0 flex items-center gap-2">
          <svg
            xmlns="http://www.w3.org/2000/svg"
            class={`h-4 w-4 flex-shrink-0 text-[#9faeb7] transition-transform ${isCollapsed() ? '' : 'rotate-90'}`}
            fill="none"
            viewBox="0 0 24 24"
            stroke="currentColor"
          >
            <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 5l7 7-7 7" />
          </svg>
          <span class="break-all text-xs font-semibold text-[#8ed5ff]">{toolDisplayLabel(props.tool.tool_name)}</span>
          <Show when={runtimeSummary()}>
            <span class={`flex-shrink-0 rounded-full border px-2 py-0.5 text-[10px] ${runtimeSummary()!.badgeClass}`}>
              {runtimeSummary()!.badge}
            </span>
          </Show>
        </span>
        <span class="flex-shrink-0 rounded-full border border-[#3e484f] bg-[#171c20] px-2 py-1 text-[10px] text-[#9faeb7]">{getToolVerificationLabel(props.tool) || formatToolState(props.tool.state)}</span>
      </button>

      <Show when={!isCollapsed()}>
        <div class="space-y-3 px-4 pb-4 text-xs">
          <Show when={runtimeSummary()}>
            <div class={`rounded-xl border p-3 ${runtimeSummary()!.panelClass}`}>
              <div class="mb-2 text-[11px] uppercase tracking-[0.18em] text-[#7f8b93]">运行环境</div>
              <div class="grid gap-2 sm:grid-cols-2">
                <For each={runtimeSummary()!.rows}>
                  {(row) => (
                    <div class="min-w-0">
                      <div class="text-[10px] uppercase tracking-[0.12em] text-[#6f7d87]">{row.label}</div>
                      <div class="break-all text-[#d6e3ea]">{row.value}</div>
                    </div>
                  )}
                </For>
              </div>
            </div>
          </Show>

          <Show when={hasArguments()}>
            <div>
              <div class="mb-2 flex items-center justify-between gap-3 text-[11px] uppercase tracking-[0.18em] text-[#7f8b93]">
                <span>调用参数</span>
                <span class="normal-case tracking-normal text-[#6f7d87]">{argumentStats().label}</span>
              </div>
              <pre class="tcode-scrollbar max-h-44 overflow-auto whitespace-pre-wrap break-words rounded-xl border border-[#2a3136] bg-[#0d1216] p-3 text-[#cfe1e9]">{argumentsText()}</pre>
            </div>
          </Show>

          <Show when={hasResult()}>
            <div>
              <div class="mb-2 flex items-center justify-between gap-3">
                <div class={`text-[11px] uppercase tracking-[0.18em] ${props.tool.error && !getToolVerificationLabel(props.tool) ? 'text-[#ff9c96]' : 'text-[#7f8b93]'}`}>
                  {detailLabel()}
                </div>
                <div class="flex flex-shrink-0 items-center gap-2 text-[11px] text-[#6f7d87]">
                  <Show when={resultStats().isLong}>
                    <span>限制高度</span>
                  </Show>
                  <span>{resultStats().label}</span>
                </div>
              </div>
              <pre class={`tcode-scrollbar max-h-52 overflow-auto whitespace-pre-wrap break-words rounded-xl border p-3 ${props.tool.error && !getToolVerificationLabel(props.tool) ? 'border-[#5a1e23] bg-[#2d1418] text-[#ffc3be]' : 'border-[#2a3136] bg-[#0d1216] text-[#cfe1e9]'}`}>
                {resultText()}
              </pre>
            </div>
          </Show>
        </div>
      </Show>
    </div>
  );
}

function SideToolProcessGroup(props: { messageId: string; toolCalls: ToolCall[] }) {
  const isCollapsed = createMemo(() => sessionStore.isMessageToolsCollapsed(props.messageId));

  return (
    <div class="mt-4 rounded-2xl border border-[#2a3136] bg-[#0d1216] px-4 py-3">
      <button
        type="button"
        class="flex w-full items-center justify-between gap-2 text-xs text-[#9faeb7] hover:text-[#e6edf3]"
        onClick={() => sessionStore.setMessageToolsCollapsed(props.messageId, !isCollapsed())}
      >
        <span class="flex items-center gap-1">
          <svg
            xmlns="http://www.w3.org/2000/svg"
            class={`h-4 w-4 transition-transform ${isCollapsed() ? '' : 'rotate-90'}`}
            fill="none"
            viewBox="0 0 24 24"
            stroke="currentColor"
          >
            <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 5l7 7-7 7" />
          </svg>
          工具过程 ({props.toolCalls.length})
        </span>
        <span class="text-[11px] text-[#6f7d87]">
          {isCollapsed() ? '已折叠' : '展开中'}
        </span>
      </button>

      <Show when={!isCollapsed()}>
        <div class="mt-2 space-y-2">
          <For each={props.toolCalls}>
            {(tool, index) => (
              <SideToolCall
                messageId={props.messageId}
                tool={tool}
                index={index()}
              />
            )}
          </For>
        </div>
      </Show>
    </div>
  );
}

function SideChatMessage(props: { sessionId: string; message: Message; index: number; isolated?: boolean }) {
  const role = createMemo(() => String(props.message.role || '').trim().toLowerCase());
  const renderKey = createMemo(() => props.message.id || `side-message-${props.index}`);
  const messageId = createMemo(() => props.message.id || `side-message-${props.index}`);
  const [processContentCollapsed, setProcessContentCollapsed] = createSignal(true);
  const isProcessContent = createMemo(() => role() === 'tool');
  const isJsonText = createMemo(() => {
    const text = String(props.message.content || '').trim();
    if (!text || !text.startsWith('{')) return false;
    try {
      JSON.parse(text);
      return true;
    } catch {
      return false;
    }
  });

  return (
    <div class={`rounded-2xl border shadow-[0_10px_24px_rgba(0,0,0,0.16)] ${messageRoleClass(role())}`}>
      <div class="flex gap-4 p-4">
        <div class={`flex h-9 w-9 shrink-0 items-center justify-center rounded-xl border ${role() === 'user' ? 'border-[#38bdf8]/35 bg-[#38bdf8]/12 text-[#8ed5ff]' : 'border-[#3e484f] bg-[#171c20] text-[#8ed5ff]'}`}>
          <Show
            when={role() === 'user'}
            fallback={
              <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor" class="h-4.5 w-4.5">
                <path d="M12 2 4 6v6c0 5.55 3.84 10.74 8 12 4.16-1.26 8-6.45 8-12V6l-8-4Zm0 2.18 5.82 2.91v4.77c0 4.24-2.79 8.59-5.82 9.82-3.03-1.23-5.82-5.58-5.82-9.82V7.09L12 4.18Z" />
              </svg>
            }
          >
            <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor" class="h-4.5 w-4.5">
              <path d="M12 12c2.21 0 4-1.79 4-4s-1.79-4-4-4-4 1.79-4 4 1.79 4 4 4Zm0 2c-2.67 0-8 1.34-8 4v2h16v-2c0-2.66-5.33-4-8-4Z" />
            </svg>
          </Show>
        </div>
        <div class="min-w-0 flex-1">
          <div style={role() === 'user' ? {display:'none'} : undefined} class="mb-2 flex flex-wrap items-center gap-2">
            <span class="text-sm font-semibold text-[#f5f7fa]">{messageRoleLabel(role())}</span>
            <span class={`rounded-full border px-2 py-0.5 text-[10px] uppercase tracking-[0.14em] ${role() === 'user' ? 'border-[#38bdf8]/35 bg-[#38bdf8]/10 text-[#8ed5ff]' : role() === 'system' ? 'border-[#f1a02b]/30 bg-[#f1a02b]/10 text-[#ffc176]' : 'border-[#3e484f] bg-[#171c20] text-[#9faeb7]'}`}>
              {role() || 'assistant'}
            </span>
          </div>
          <Show when={props.message.content}>
            <Show
              when={isProcessContent()}
              fallback={
                <div class={role() === 'user' ? 'text-sm text-[#dee3e8]' : 'rounded-2xl border border-[#2a3136] bg-[#10161a] px-4 py-3.5'}>
                  <Show
                    when={isJsonText()}
                    fallback={
                      <MarkdownContent
                        content={String(props.message.content || '')}
                        role={props.message.role}
                        allowSessionActions={!props.isolated}
                        renderKey={renderKey()}
                        class="text-sm text-[#dee3e8]"
                      />
                    }
                  >
                    <pre class="max-h-[70vh] overflow-auto whitespace-pre-wrap break-words rounded-lg bg-[#080d10] p-3 text-xs leading-relaxed text-[#dee3e8]">
                      {String(props.message.content || '')}
                    </pre>
                  </Show>
                </div>
              }
            >
              <div class="overflow-hidden rounded-2xl border border-[#2a3136] bg-[#0d1216]">
                <button
                  type="button"
                  class="flex w-full items-center justify-between gap-2 px-4 py-3 text-left text-xs text-[#9faeb7] transition-colors hover:bg-[#182027] hover:text-[#e6edf3]"
                  onClick={() => setProcessContentCollapsed((prev) => !prev)}
                >
                  <span class="flex min-w-0 items-center gap-1">
                    <svg
                      xmlns="http://www.w3.org/2000/svg"
                      class={`h-4 w-4 shrink-0 transition-transform ${processContentCollapsed() ? '' : 'rotate-90'}`}
                      fill="none"
                      viewBox="0 0 24 24"
                      stroke="currentColor"
                    >
                      <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 5l7 7-7 7" />
                    </svg>
                    <span class="truncate">工具 / Skill 输出</span>
                  </span>
                  <span class="shrink-0 text-[11px] text-[#6f7d87]">
                    {processContentCollapsed() ? '已折叠' : '展开中'}
                  </span>
                </button>
                <Show when={!processContentCollapsed()}>
                  <div class="border-t border-[#2a3136] px-4 py-3.5">
                    <MarkdownContent
                      content={String(props.message.content || '')}
                      role={props.message.role}
                      allowSessionActions={!props.isolated}
                      renderKey={renderKey()}
                      class="text-sm text-[#dee3e8]"
                    />
                  </div>
                </Show>
              </div>
            </Show>
          </Show>
          <StructuredContentBlocks
            blocks={props.message.content_blocks}
            sessionId={props.sessionId}
            inlineVisualizations={props.message.role === 'assistant'}
            allowSessionActions={!props.isolated}
            class={props.message.content ? 'mt-3' : ''}
          />
          <Show when={props.message.tool_calls && props.message.tool_calls.length > 0}>
            <SideToolProcessGroup messageId={messageId()} toolCalls={props.message.tool_calls!} />
          </Show>
        </div>
      </div>
    </div>
  );
}

export default function SideChatWorkspace(props: SideChatWorkspaceProps) {
  let chatContainer: HTMLDivElement | undefined;
  let contentResizeObserver: ResizeObserver | undefined;
  let pendingScrollFrame: number | undefined;
  let messageLoadRequestId = 0;
  let runtimeLoadRequestId = 0;
  let lastSettledRequest = '';
  let disposed = false;
  const pageVisible = createPageVisibleSignal();
  const [messageListElement, setMessageListElement] = createSignal<HTMLDivElement>();
  const [items, setItems] = createSignal<SubagentItem[]>([]);
  const [messages, setMessages] = createSignal<Message[]>([]);
  const [localSelectedId, setLocalSelectedId] = createSignal('');
  const [loadingMessages, setLoadingMessages] = createSignal(false);
  const [sending, setSending] = createSignal(false);
  const [checkingSideRequests, setCheckingSideRequests] = createSignal<string[]>([]);
  const [teamDraft, setDraft] = createSignal('');

  const [uploading, setUploading] = createSignal(false);
  const [error, setError] = createSignal('');
  const [runtime, setRuntime] = createSignal<RuntimeSnapshot | null>(null);
  const [question, setQuestion] = createSignal<QuestionRequest | null>(null);
  const [stopping, setStopping] = createSignal(false);
  const [injecting, setInjecting] = createSignal(false);
  const [injectionFeedback, setInjectionFeedback] = createSignal('');
  // Catalog and history refreshes clear transient fetch errors. Keep a turn
  // failure until the user dismisses it or starts another turn in this tab.
  const [turnFailure, setTurnFailure] = createSignal<{message: string; text: string}>();
  let sentSideText: {requestId: string; text: string} | undefined;
  const liveTextIds = new Set<string>();
  const [userScrolledUp, setUserScrolledUp] = createSignal(false);
  let scrollListenerAttached = false;

  const isActive = () => props.active ?? true;
  const parentSessionId = () => String(sessionStore.currentSessionId() || '').trim();
  const requestedSelectedId = () => String(props.selectedSessionId ?? localSelectedId()).trim();
  const draftKey = () => sideChatDraftKey(parentSessionId(), requestedSelectedId());
  function sideEditor(id: string) {
    const sid = parentSessionId(), session = sessionStore.currentSession();
    const workspace = session?.workspace_id || session?.workdir_name;
    if (!props.sideOnly || !desktopPrincipal() || !workspace || !sid || session?.session_id !== sid) return;
    const key = sideChatDraftKey(sid, id);
    return untrack(() => openSessionEditor(key, workspace, sid,
      text => composerDrafts.restoreText(key, text), composerDrafts.get(key).text, 'side.' + (id || 'new')));
  }
  const newEditor = createMemo(() => sideEditor(''));
  const editor = createMemo(() => requestedSelectedId() ? sideEditor(requestedSelectedId()) : newEditor());
  const draft = () => props.sideOnly ? composerDrafts.get(draftKey()).text : teamDraft();
  const attachedFiles = () => composerDrafts.get(draftKey()).files;
  const updateDraft = (text: string) => {
    if (props.sideOnly) composerDrafts.update(draftKey(), {text});
    else setDraft(text);
  };
  createEffect(on(draftKey, key => {
    runtimeLoadRequestId++;
    lastSettledRequest = '';
    sentSideText = undefined;
    setTurnFailure(undefined);
    setDraft(composerDrafts.get(key).text); setRuntime(null); setMessages([]); setError(''); setQuestion(null); setInjectionFeedback(''); liveTextIds.clear(); messageLoadRequestId++;
  }));
  const orderedItems = createMemo(() =>
    [...items()].sort((left, right) => {
      const leftSide = isSideQuestionItem(left) ? 0 : 1;
      const rightSide = isSideQuestionItem(right) ? 0 : 1;
      if (leftSide !== rightSide) return leftSide - rightSide;
      return Number(right.created_at || 0) - Number(left.created_at || 0);
    }),
  );
  const selectedItem = createMemo(() =>
    orderedItems().find((item) => item.session_id === requestedSelectedId()) || null,
  );
  const workspace = () => sessionStore.currentSession()?.workspace_id || sessionStore.currentSession()?.workdir_name;
  const sideModels = createSiteModels(() => {
    const workspace_id = workspace(), parent = parentSessionId();
    if (props.sideOnly && isActive() && desktopPrincipal() && workspace_id && parent && requestedSelectedId()) {
      return { workspace_id, session_id: requestedSelectedId() };
    }
  }, undefined, true);
  const [myModels, setMyModels] = createSignal<Awaited<ReturnType<typeof getModels>>>();
  const [sourceRevision, setSourceRevision] = createSignal(0);
  const refreshCapability = () => setSourceRevision(rev => rev + 1);
  window.addEventListener('tcode:model-source-changed', refreshCapability);
  onCleanup(() => window.removeEventListener('tcode:model-source-changed', refreshCapability));
  const [effort, setEffort] = createSignal<ReturnType<typeof sessionStore.selectedReasoningEffort>>('medium');
  const [switching, setSwitching] = createSignal(false);
  const expectedModel = () => sideModels.selected()?.ref || sideModels.active()?.local_model || '';
  const currentModel = () => sideModels.scope() && !sideModels.active()
    ? '' : expectedModel() || (selectedItem()?.side_isolated ? '' : myModels()?.current_model || '');
  const isolated = () => selectedItem()?.side_isolated || !!sideModels.active()?.local_model ||
    managedModel(sideModels.selected());
  const remote = () => currentModel().startsWith('site:');
  const attachmentProblem = () => {
    if (sideModels.active() && selectedItem()?.side_isolated && !expectedModel())
      return '请为这段侧聊选择模型。';
    if (remote() && composerDrafts.get(draftKey()).selectedSkills?.length)
      return '当前官方旁支不支持本机技能。请移除技能或选择自带模型。';
    if (!attachedFiles().length) return '';
    if (!remote()) {
      const images = attachedFiles().filter(isImageAttachment);
      if (images.length > 2) return '每次最多发送两张图片。';
      if (images.length && myModels()?.models.find(m => m.id === currentModel())?.supports_images === false)
        return '当前模型不支持图片。请移除图片或切换到支持图片的模型。';
      if (images.some(f => !f.path || !f.uploadSha256 || f.sessionId !== requestedSelectedId()))
        return '请在当前旁支重新选择图片。';
      return '';
    }
    const target = sideModels.selected();
    if (!target || target.ref !== currentModel() || sideModels.blocked()) return '正在核对所选模型，请稍后再发送。';
    if (attachedFiles().some(f => f.sessionId !== requestedSelectedId() || !f.uploadSha256 || !f.path))
      return '请在当前旁支重新添加附件。';
    return siteAttachmentError(target.inputs, attachedFiles());
  };
  createEffect(() => {
    const parent = parentSessionId(), project = workspace();
    sourceRevision();
    if (!props.sideOnly || !isActive() || !desktopPrincipal() || !project || !parent) return;
    const abort = new AbortController();
    setMyModels(undefined);
    void getModels(parent, project, abort.signal).then(result => {
      if (!abort.signal.aborted) setMyModels(result);
    }).catch(() => {});
    onCleanup(() => abort.abort());
  });
  const changeModel = async (value: string) => {
    if (!value || switching() || sending() || uploading() || selectedRunning() || value === currentModel()) return;
    if (!requestedSelectedId() || !isActive()) return;
    const key = draftKey();
    setSwitching(true); setError('');
    try {
      const official = value.startsWith('site:');
      await sideModels.select(official ? value : '', official ? undefined : value);
    } catch (e) {
      if (key === draftKey()) {
        setError(e instanceof Error ? e.message : '切换模型失败。');
        void sideModels.refresh();
      }
    } finally { setSwitching(false); }
  };
  const selectedRunning = createMemo(() => {
    const currentRuntime = runtime();
    if (currentRuntime) return Boolean(currentRuntime.running || currentRuntime.guidance_worker_active || currentRuntime.pending_guidance_count);
    const status = String(selectedItem()?.status || '').trim().toLowerCase();
    return status === 'running' || status === 'busy';
  });
  const latestReply = createMemo(() => latestAssistantReply(messages()));
  let prediction: ReturnType<typeof createComposerPrediction> | undefined;
  // Also recover after switching away while a side request was running.
  createEffect(on(() => {
    if (!props.sideOnly || !isActive() || sending() || selectedRunning()) return;
    const id = latestReply()?.metadata?.native_chat_request_id;
    return id && [editor(), newEditor()].some(e => e?.snapshot()?.pending.some(p => p.request_id === id))
      ? id : undefined;
  }, id => {
    if (!id) return;
    for (const local of new Set([editor(), newEditor()])) void local?.checkSideReply(id);
  }));

  const scrollToBottom = () => {
    if (!chatContainer) return;
    chatContainer.scrollTop = chatContainer.scrollHeight;
  };

  const handleChatScroll = () => {
    if (!chatContainer) return;
    const distFromBottom = chatContainer.scrollHeight - chatContainer.scrollTop - chatContainer.clientHeight;
    setUserScrolledUp(distFromBottom > 120);
  };

  const attachScrollListener = () => {
    if (scrollListenerAttached || !chatContainer) return;
    scrollListenerAttached = true;
    chatContainer.addEventListener('scroll', handleChatScroll, { passive: true });
  };

  const scheduleScrollToBottom = () => {
    if (pendingScrollFrame !== undefined) {
      window.cancelAnimationFrame(pendingScrollFrame);
    }
    pendingScrollFrame = window.requestAnimationFrame(() => {
      pendingScrollFrame = undefined;
      scrollToBottom();
    });
  };

  const scheduleFollowIfNearBottom = () => {
    if (!userScrolledUp()) scheduleScrollToBottom();
  };

  const normalizeMessages = (raw: any[]): Message[] =>
    sanitizeVisibleMessages(raw, {includeToolMessages:true}).filter(message =>
      !message.metadata?.side_chat_context && !message.content.startsWith('[Side Chat Context]'));

  const stabilizeMessages = (current: Message[], next: Message[]) => {
    const currentById = new Map(
      current.map((message) => [String(message.id || ''), message]),
    );
    return next.map((message) => {
      const previous = currentById.get(String(message.id || ''));
      if (!previous) return message;
      const unchanged =
        String(message.role || '') === String(previous.role || '') &&
        String(message.content || '') === String(previous.content || '') &&
        message.presentation === previous.presentation &&
        JSON.stringify(message.content_blocks || []) === JSON.stringify(previous.content_blocks || []) &&
        JSON.stringify(message.tool_calls || []) === JSON.stringify(previous.tool_calls || []) &&
        JSON.stringify(message.metadata || null) === JSON.stringify(previous.metadata || null) &&
        JSON.stringify(message.verification || null) === JSON.stringify(previous.verification || null) &&
        JSON.stringify(message.research_grounding || null) === JSON.stringify(previous.research_grounding || null) &&
        JSON.stringify(message.process_notes || []) === JSON.stringify(previous.process_notes || []) &&
        JSON.stringify(message.usage || null) === JSON.stringify(previous.usage || null);
      return unchanged ? previous : message;
    });
  };
  const reconcileLiveMessages = (current: Message[], next: Message[], running = selectedRunning()) => {
    const received = new Set(next.map(message=>message.id));
    for (const id of received) liveTextIds.delete(id);
    if (!running) liveTextIds.clear();
    return stabilizeMessages(current, [...next, ...current.filter(message=>
      !received.has(message.id) && (liveTextIds.has(message.id) || (running && message.id.startsWith('local-side-user-') && !next.some(m=>m.role==='user' && m.content===message.content)))
    )]);
  };

  const selectSession = (sessionId: string, load = true) => {
    const normalized = String(sessionId || '').trim();
    setLocalSelectedId(normalized);
    if (props.sideOnly) saveSideChatSelection(parentSessionId(), normalized);
    props.onSelectedSessionChange?.(normalized);
    if (load && normalized) {
      void loadSessionMessages(normalized, true, 'force-bottom');
    }
  };

  const loadSessionMessages = async (
    sessionId = requestedSelectedId(),
    bustCache = false,
    scrollMode: SideMessageScrollMode = 'follow-if-near-bottom',
  ) => {
    const normalized = String(sessionId || '').trim();
    const requestId = ++messageLoadRequestId;
    if (!normalized) {
      setMessages([]);
      return;
    }
    setLoadingMessages(true);
    setError('');
    try {
      const detail = await getSession(normalized, {
        includeToolMessages: true,
        bustCache,
      });
      if (disposed || requestId !== messageLoadRequestId || normalized !== requestedSelectedId()) return;
      if (!detail) {
        // getSession also returns null on network failures; only an
        // authoritative deleted event/list refresh may remove a saved tab.
        setError('暂时无法加载这段聊天，请稍后重试。');
        return;
      }
      if (props.sideOnly && (detail.parent_id !== parentSessionId() || !detail.metadata?.side_question)) {
        setMessages([]);
        setError('这段侧聊不属于当前主会话。');
        return;
      }
      const nextMessages = normalizeMessages(detail?.messages || []);
      setMessages((current) => props.sideOnly ? reconcileLiveMessages(current,nextMessages) : stabilizeMessages(current, nextMessages));
      if (scrollMode === 'force-bottom') {
        setUserScrolledUp(false);
        scheduleScrollToBottom();
      } else {
        scheduleFollowIfNearBottom();
      }
    } catch (err) {
      if (requestId !== messageLoadRequestId) return;
      console.error('Failed to load side chat messages:', err);
      setError(err instanceof Error ? err.message : '加载旁支消息失败');
    } finally {
      if (requestId === messageLoadRequestId) {
        setLoadingMessages(false);
      }
    }
  };

  const loadRuntime = async (sessionId = requestedSelectedId()) => {
    const request = ++runtimeLoadRequestId;
    const normalized = String(sessionId || '').trim();
    if (!normalized) {
      setRuntime(null);
      return;
    }
    try {
      const snapshot = await getChatRuntimeStatus(normalized);
      if (disposed || request !== runtimeLoadRequestId || normalized !== requestedSelectedId()) return;
      setRuntime(snapshot || null);
    } catch (err) {
      console.error('Failed to load side chat runtime:', err);
    }
  };

  const loadItems = async () => {
    const parentId = parentSessionId();
    if (!isActive() || !parentId) return;
    setError('');
    try {
      const [subagents, workers] = await Promise.all([
        props.sideOnly ? getSideChats(parentId) : getSubagents(parentId),
        props.sideOnly ? Promise.resolve([]) : getTeamWorkers(parentId),
      ]);
      if (disposed || parentId !== parentSessionId()) return;
      const nextItems = subagents.filter(item => !isWorkflowExecutionSession(item) && (!props.sideOnly || isSideQuestionItem(item)));
      const seen = new Set(nextItems.map(item => item.session_id));
      for (const worker of workers) {
        if (props.sideOnly) break;
        if (seen.has(worker.session_id) || worker.visible === false || worker.enabled === false) continue;
        nextItems.push({
          session_id: worker.session_id,
          parent_session_id: parentId,
          agent_name: `worker_${worker.name}`,
          display_name: worker.name,
          title: worker.role || worker.name,
          status: worker.status,
          created_at: worker.created_at,
          message_count: 0,
          last_message: worker.last_task || '',
          is_team_worker: true,
          team_owner_session_id: parentId,
          worker_name: worker.name,
          team_worker: worker.team_worker,
          resident_worker: Boolean(worker.resident_worker),
        });
        seen.add(worker.session_id);
      }
      if (disposed || parentId !== parentSessionId()) return;
      const pendingItem = props.sideOnly ? items().find(item=>item.session_id===requestedSelectedId()) : undefined;
      setItems(pendingItem && !nextItems.some(item=>item.session_id===pendingItem.session_id) ? [...nextItems,pendingItem] : nextItems);
      const currentId = requestedSelectedId();
      if (currentId) {
        await loadSessionMessages(currentId, true);
        await loadRuntime(currentId);
        return;
      }
      const fallback = props.sideOnly && readSideChatSelection(parentId) !== null ? undefined : nextItems.find(isSideQuestionItem) || nextItems[0];
      if (props.pending) return;
      if (fallback?.session_id) {
        selectSession(fallback.session_id, false);
        await loadSessionMessages(fallback.session_id, true, 'force-bottom');
        await loadRuntime(fallback.session_id);
      } else {
        setMessages([]);
      }
    } catch (err) {
      console.error('Failed to load side chat items:', err);
      setError(err instanceof Error ? err.message : '加载旁支列表失败');
    }
  };

  // Capture both IDs. An action completing after a tab change must never use
  // the newly selected child, or take over either composer's unsent draft.
  const sideActions = createMemo<SideChatActions | undefined>(() => {
    const parentId = parentSessionId(), sessionId = requestedSelectedId();
    if (!props.sideOnly || !sessionId || !parentId || sessionId === parentId) return;
    const isCurrent = () => !disposed && isActive() && parentId === parentSessionId()
      && sessionId === requestedSelectedId() && selectedItem()?.parent_session_id === parentId;
    const busy = () => selectedRunning() || sending() || uploading() || injecting();
    return {
      sessionId, parentId, isCurrent,
      get messages() { return messages(); },
      get running() { return !isCurrent() || busy(); },
      async refresh() {
        if (isCurrent()) await Promise.all([loadSessionMessages(sessionId, true), loadRuntime(sessionId)]);
      },
      async submit(text, editMessageId) {
        if (!isCurrent() || busy()) throw new Error('请在原侧聊空闲后重试。');
        if (isolated()) {
          updateDraft(text);
          return;
        }
        const requestId = generateId();
        setSending(true); setError(''); setTurnFailure(undefined);
        try {
          await chatWithSubagent(parentId, sessionId, text, {
            integrateToParent:false, background:true, requestId, editMessageId,
          });
          if (!isCurrent() || lastSettledRequest === requestId) return;
          // An older HTTP history/status read must not undo an accepted edit.
          messageLoadRequestId++; runtimeLoadRequestId++; setLoadingMessages(false);
          if (editMessageId) {
            // A fast turn may already have replaced the edited row over SSE.
            setMessages(current => {
              const cutoff = current.findIndex(m => m.id === editMessageId);
              return cutoff < 0 ? current : [...current.slice(0, cutoff),
                {id:`local-side-user-${requestId}`, role:'user', content:text}];
            });
          }
          if (latestReply()?.metadata?.native_chat_request_id !== requestId) setRuntime({running:true});
          setInjectionFeedback(''); setUserScrolledUp(false); scheduleScrollToBottom();
        } finally { setSending(false); }
      },
    };
  });

  const sendSideMessage = async () => {
    const originalDraft = draft();
    const files = attachedFiles();
    const question = originalDraft.trim() || (remote() && files.length ? '请查看附件。' : '');
    const text = props.sideOnly ? buildFinalMessage(question, files, []) : originalDraft.trim();
    const parentId = parentSessionId();
    const subSessionId = requestedSelectedId();
    if (!text || !parentId || !subSessionId || sending() || uploading() || selectedRunning()) return;

    if (props.sideOnly) {
      const originalKey = draftKey();
      const {selectedSkills, sendRevision} = composerDrafts.get(originalKey);
      const reasoningEffort = effort();
      const siteEffort = sideModels.reasoning.effort();
      if (switching() || sideModels.blocked() || attachmentProblem()) return;
      const expected = expectedModel(), project = workspace();
      const local = editor();
      const requestId = generateId();
      let ticket: TextReservation | undefined;
      let confirming = false;
      const showUnconfirmed = () => setCheckingSideRequests(ids => ids.filter(id => id !== requestId));
      setSending(true); setError(''); setTurnFailure(undefined); setInjectionFeedback('');
      try {
        if (desktopPrincipal() && !local) throw new Error('本机侧聊尚未就绪');
        // Resolve the one-use file approval before consuming this child's draft.
        // Changing tabs, a changed recipient or cancellation leaves the draft intact.
        let fileTurn;
        if (files.length && remote()) {
          const epoch = sideModels.active()?.epoch, version = local?.version;
          if (!local || !project || !subSessionId || !epoch || !managedModel(sideModels.selected()))
            throw new Error('请在当前旁支核对模型后再发送附件。');
          const siteTurn = await sideModels.confirm({text:question, files, message:text, request_id:requestId, allowReports:false});
          if (!siteTurn || disposed || !isActive() || draftKey() !== originalKey || editor() !== local ||
              draft() !== originalDraft || attachedFiles() !== files || local.version !== version || selectedRunning() ||
              sideModels.active()?.epoch !== epoch || sideModels.blocked() || expectedModel() !== expected) return;
          fileTurn = {sideEpoch:epoch, siteTurn};
        }
        if (local) setCheckingSideRequests(ids => [...ids, requestId]);
        if (local) ticket = await local.prepare('side', text, requestId,
          () => !disposed && draftKey() === originalKey && editor() === local && draft() === originalDraft &&
            composerDrafts.get(originalKey).sendRevision === sendRevision && attachedFiles() === files);
        const approval = fileTurn ?? (ticket && project ? await sideApproval(
          {workspace_id:project, session_id:subSessionId}, text, requestId, expected, siteEffort) : undefined);
        if (approval?.siteTurn && siteEffort !== sideModels.reasoning.effort())
          throw Error('推理强度已变化，请核对后重新发送。');
        const siteTurn = approval?.siteTurn;
        if (!siteTurn) prediction?.beginTurn(requestId, sideChatDraftKey(parentId, subSessionId));
        if (originalKey === draftKey()) sentSideText = { requestId, text: originalDraft };
        if (subSessionId === requestedSelectedId()) setRuntime({running:true});
        await chatWithSubagent(parentId, subSessionId, text, {
          integrateToParent:false, background:true, requestId, draftHeaders: ticket?.headers,
          ...(siteTurn ? {} : {reasoningEffort, selectedSkills,
            sideImages: files.filter(isImageAttachment).map(f=>({path:f.path!,sha256:f.uploadSha256!}))}),
          siteTurn, sideEpoch: approval?.sideEpoch, composerPrediction: !siteTurn && prediction?.enabled() ? 'inline' : undefined,
        });
        if (local && ticket) {
          // Give the background turn time to persist the receipt before
          // asking the user to reconcile. Never hide a different reservation.
          confirming = true;
          void local.confirmSide(ticket).finally(showUnconfirmed);
          composerDrafts.update(originalKey, {files:[], selectedSkills:[]});
        } else {
          composerDrafts.update(originalKey, {text:'', files:[], selectedSkills:[]});
        }
        if (disposed || parentId !== parentSessionId() || subSessionId !== requestedSelectedId()) return;
        setMessages(current => latestReply()?.metadata?.native_chat_request_id === requestId || current.some(m=>m.role==='user' && m.content===text)
          ? current : [...current,{id:`local-side-user-${Date.now()}`,role:'user',content:text}]);
        setUserScrolledUp(false); scheduleScrollToBottom();
        sessionStore.refreshSubagents();
      } catch (err) {
        prediction?.forgetTurn(requestId, sideChatDraftKey(parentId, subSessionId));
        if (local && ticket) await local.settle(ticket, 'unsent');
        if (!local) composerDrafts.update(sideChatDraftKey(parentId, subSessionId), {text:originalDraft, files});
        if (!disposed && parentId === parentSessionId() && subSessionId === requestedSelectedId()) {
          if (sentSideText?.requestId === requestId) sentSideText = undefined;
          setRuntime({running:false});
          setTurnFailure({message:err instanceof Error ? err.message : '侧聊发送失败', text:originalDraft});
        }
      } finally {
        if (!confirming) showUnconfirmed();
        setSending(false);
      }
      return;
    }

    setSending(true);
    setError('');
    setDraft('');
    setMessages((prev) => [
      ...prev,
      {
        id: `local-side-user-${Date.now()}`,
        role: 'user',
        content: text,
      },
    ]);
    setUserScrolledUp(false);
    scheduleScrollToBottom();

    try {
      const target = selectedItem();
      const resp = target?.is_team_worker && target.worker_name
        ? await teamChat(parentId, target.worker_name, text)
        : await chatWithSubagent(parentId, subSessionId, text, { integrateToParent: false });
      if (!resp) throw new Error('团队成员没有返回结果');
      if (disposed || parentId !== parentSessionId() || subSessionId !== requestedSelectedId()) return;
      sessionStore.upsertSubagentState({
        parent_session_id: parentId,
        session_id: resp.session_id || subSessionId,
        agent_name: ('agent_name' in resp ? resp.agent_name : '') || selectedItem()?.agent_name || 'subagent',
        display_name: ('display_name' in resp ? resp.display_name : '') || selectedItem()?.display_name || selectedItem()?.title,
        status: resp.status === 'completed' ? 'completed' : (resp.status as any) || 'idle',
        message: resp.status === 'completed' ? '旁支回复已完成' : '旁支聊天已更新',
        last_response: ('last_response' in resp ? resp.last_response : '') || resp.response,
        tools_used: 'tools_used' in resp ? resp.tools_used : undefined,
        conversation_with: 'conversation_with' in resp ? resp.conversation_with : undefined,
        context: 'context' in resp ? resp.context : undefined,
        contract: 'contract' in resp ? resp.contract : undefined,
      });
      sessionStore.refreshSubagents();
      await loadSessionMessages(subSessionId, true, 'force-bottom');
      await loadRuntime(subSessionId);
      await loadItems();
    } catch (err) {
      if (disposed || parentId !== parentSessionId() || subSessionId !== requestedSelectedId()) return;
      console.error('Failed to send side chat message:', err);
      const detail = err instanceof Error ? err.message : '旁支聊天发送失败';
      setError(detail);
      setDraft(text);
    } finally {
      setSending(false);
    }
  };

  const stopSideChat = async () => {
    const id=requestedSelectedId(); if (!id || stopping()) return;
    setStopping(true);
    prediction?.cancelCurrent(sideChatDraftKey(parentSessionId(), id));
    try { await cancelSessionRun(id, {clear_guidance:true}); await loadRuntime(id); await loadSessionMessages(id,true); }
    catch (err) { setError(err instanceof Error ? err.message : '停止失败'); }
    finally { setStopping(false); }
  };
  const injectIntoMain = async () => {
    const parent=parentSessionId(), id=requestedSelectedId();
    if (!parent || !id || injecting() || selectedRunning()) return;
    if (isolated()) {
      const reply = latestReply()?.content?.trim();
      if (!reply || selectedItem()?.parent_session_id !== parent) return;
      const key = composerKey(parent), draft = composerDrafts.get(key).text;
      const quote = '旁支回复\n' + reply.split('\n').map(line => '> ' + line).join('\n');
      if (!draft.includes(quote)) composerDrafts.update(key, { text: [draft, quote].filter(Boolean).join('\n\n') });
      setInjectionFeedback('已放入主会话输入框，尚未发送。');
      return;
    }
    setInjecting(true); setError(''); setInjectionFeedback('');
    try {
      const result = await injectSideChat(parent,id);
      if (!disposed && parent===parentSessionId() && id===requestedSelectedId()) setInjectionFeedback(result.duplicate ? '没有新内容，主会话已是最新。' : '注入成功，主会话已收到本次讨论。');
      window.dispatchEvent(new CustomEvent('tcode-side-chat-injected',{detail:{parentSessionId:parent}}));
    } catch(err) {
      if (!disposed && parent===parentSessionId() && id===requestedSelectedId()) setError(err instanceof Error ? err.message : '注入失败');
    } finally { if (!disposed) setInjecting(false); }
  };
  createEffect(() => {
    const id=requestedSelectedId(), parent = parentSessionId();
    if (!props.sideOnly || !isActive() || !pageVisible() || !id) return;
    const stream=new EventSource(`/api/subagents/${encodeURIComponent(id)}/events`);
    stream.onmessage=event=>{
      if (disposed || id!==requestedSelectedId() || parent !== parentSessionId()) return;
      try {
        const payload=JSON.parse(event.data);
        if (payload.type==='side_chat_snapshot') {
          if (payload.session_id !== id || (payload.parent_id && payload.parent_id !== parent)) return;
          messageLoadRequestId++; runtimeLoadRequestId++;
          const next=normalizeMessages(payload.messages);
          setMessages(current=>reconcileLiveMessages(current,next,Boolean(payload.runtime?.running)));
          setRuntime(payload.runtime || {running:false}); setQuestion(payload.question || null); setLoadingMessages(false);
          sessionStore.setSessionPermissionRequest(id, payload.permission || null);
        } else if (payload.type==='side_chat_relay_saved' && payload.parent_session_id === parentSessionId()
            && payload.message?.metadata?.side_chat_source?.session_id === id) {
          receiveSideChatRelay(parentSessionId(), payload.message);
        } else if (payload.type==='side_chat_deleted') { stream.close(); props.onDeleted?.(); }
        else if (payload.type==='question') setQuestion(payload);
        else if (payload.type==='question_timeout') setQuestion(null);
        else if (payload.type === 'permission' && payload.session_id === id) sessionStore.setSessionPermissionRequest(id, payload);
        else if (payload.type === 'permission_closed') {
          if (sessionStore.getSessionRuntimeState(id).permissionRequest?.request_id === payload.request_id) {
            sessionStore.setSessionPermissionRequest(id, null);
          }
        }
        else if (payload.kind?.startsWith('model_output')) {
          if(payload.message_id) liveTextIds.add(payload.message_id);
          setMessages(current=>applySideChatText(current,payload));
        }
        else if (payload.type==='side_chat_result') {
          if (remote()) void refreshAccount();
          lastSettledRequest = payload.request_id || '';
          runtimeLoadRequestId++;
          setRuntime({running:false,status:payload.status}); setQuestion(null);
          sessionStore.setSessionPermissionRequest(id, null);
          if ((payload.status === 'failed' || payload.status === 'cancelled') && payload.request_id) {
            prediction?.forgetTurn(payload.request_id, sideChatDraftKey(parentSessionId(), id));
          }
          if (payload.status === 'failed') {
            setTurnFailure({message:payload.error || '侧聊运行失败',
              text:sentSideText && sentSideText.requestId === payload.request_id ? sentSideText.text : ''});
          }
          if (sentSideText?.requestId === payload.request_id) sentSideText = undefined;
          void loadItems();
        }
        scheduleFollowIfNearBottom();
      } catch { setError('侧聊状态解析失败，请重新打开面板同步历史。'); }
    };
    stream.onerror=()=>{ if (!disposed && id===requestedSelectedId()) void loadRuntime(id); };
    onCleanup(()=>stream.close());
  });

  createEffect(on([
    () => isActive(),
    () => parentSessionId(),
    () => sessionStore.subagentsVersion(),
  ], ([active]) => {
    if (!active) return;
    void loadItems();
  }));

  createEffect(on(() => props.selectedSessionId, (sessionId) => {
    const normalized = String(sessionId || '').trim();
    if (!isActive() || !normalized) return;
    setLocalSelectedId(normalized);
    void loadSessionMessages(normalized, true, 'force-bottom');
    void loadRuntime(normalized);
  }));

  createEffect(() => {
    if (chatContainer) attachScrollListener();
  });

  createEffect(() => {
    const list = messageListElement();
    if (!list || typeof ResizeObserver === 'undefined') return;
    contentResizeObserver?.disconnect();
    contentResizeObserver = new ResizeObserver(scheduleFollowIfNearBottom);
    contentResizeObserver.observe(list);
  });

  onCleanup(() => {
    disposed = true; messageLoadRequestId++;
    contentResizeObserver?.disconnect();
    contentResizeObserver = undefined;
    if (pendingScrollFrame !== undefined) {
      window.cancelAnimationFrame(pendingScrollFrame);
      pendingScrollFrame = undefined;
    }
    if (scrollListenerAttached && chatContainer) {
      chatContainer.removeEventListener('scroll', handleChatScroll);
      scrollListenerAttached = false;
    }
  });

  createEffect(() => {
    const sessionId = requestedSelectedId();
    if (props.sideOnly || !isActive() || !pageVisible() || !sessionId) return;
    const timer = window.setInterval(() => {
      void loadRuntime(sessionId);
      if (selectedRunning()) {
        void loadSessionMessages(sessionId, true);
      }
    }, 3000);
    onCleanup(() => window.clearInterval(timer));
  });

  const selectedTitle = createMemo(() => {
    const item = selectedItem();
    if (!item) return '旁支聊天';
    return collaborationActorLabel(item);
  });

  return (
    <Show when={props.sideOnly} fallback={
    <section class="flex min-w-0 flex-1 overflow-hidden bg-[#0f1418]/76 collaboration-sidechat">

      <div class="flex min-w-0 flex-1 flex-col">
          <header class="collaboration-chat-header">
            <div><b>侧边讨论</b><Show when={props.onClose}><button type="button" aria-label="关闭侧边讨论" onClick={() => props.onClose?.()}>×</button></Show></div>
            <label>讨论对象<select aria-label="选择侧边讨论对象" value={requestedSelectedId()} onChange={event => selectSession(event.currentTarget.value)}>
              <option value="">选择执行者或独立讨论</option>
              <For each={orderedItems()}>{item => <option value={item.session_id} selected={requestedSelectedId() === item.session_id}>{collaborationActorLabel(item)} · {item.session_id.match(/wf-([a-z0-9]+)/)?.[1] || item.session_id.slice(0,8)}</option>}</For>
            </select></label>
            <small>所属主会话 · {sessionStore.currentSession()?.title || '当前主会话'}</small>
            <Show when={props.pending}><p role="status">正在创建独立讨论…</p></Show>
            <Show when={selectedRunning()}><p>执行者正在运行，暂不能追问。请展开上方任务详情进行指导或中止。</p></Show>
            <Show when={props.onQuote && messages().some(message => message.role === 'assistant' && message.content)}>
              <button onClick={() => {
                const message = [...messages()].reverse().find(message => message.role === 'assistant' && message.content);
                if (message) props.onQuote?.(`来自「${selectedTitle()}」的讨论结论：\n${message.content}`);
              }}>引用最新回复到主聊天草稿</button>
            </Show>
          </header>

        <div ref={chatContainer} class="tcode-scrollbar min-h-0 flex-1 overflow-y-auto px-4 py-5 [overflow-anchor:none] md:px-6">
          <Show when={error()}>
            <div class="mx-auto mb-4 max-w-5xl rounded-2xl border border-[#ef6767]/35 bg-[#251315] px-4 py-3 text-sm text-[#ffd0cb]">
              {error()}
            </div>
          </Show>
          <Show
            when={requestedSelectedId()}
            fallback={
              <div class="flex min-h-full items-center justify-center py-10">
                <div class="rounded-2xl border border-dashed border-[#3e484f] bg-[#13191d] px-6 py-8 text-center text-sm text-[#8b949e]">
                  选择一个旁支聊天，或在主任务运行时用“旁路提问”创建新的旁支。
                </div>
              </div>
            }
          >
            <Show
              when={!loadingMessages() || messages().length > 0}
              fallback={<div class="mx-auto max-w-5xl rounded-2xl border border-[#2a3136] bg-[#13191d] px-4 py-4 text-sm text-[#8b949e]">加载旁支消息中...</div>}
            >
              <Show
                when={messages().length > 0}
                fallback={<div class="mx-auto max-w-5xl rounded-2xl border border-dashed border-[#3e484f] bg-[#13191d] px-4 py-8 text-center text-sm text-[#8b949e]">这个旁支还没有消息。</div>}
              >
                <div ref={setMessageListElement} class="mx-auto flex w-full max-w-5xl flex-col gap-4 py-2">
                  <For each={messages()}>
                    {(message, index) => <SideChatMessage sessionId={requestedSelectedId()} message={message} index={index()} />}
                  </For>
                </div>
              </Show>
            </Show>
          </Show>
        </div>

        <div class="border-t border-[#2a3136] bg-[#0d1216]/92 px-4 py-4">
          <div class="mx-auto flex max-w-5xl flex-col gap-3 rounded-2xl border border-[#2a3136] bg-[#13191d] p-3 shadow-[0_16px_38px_rgba(0,0,0,0.22)]">
            <small>{requestedSelectedId() ? '发送给 ' + selectedTitle() : '尚未选择讨论对象'}</small>
            <textarea
              class="tcode-scrollbar min-h-[86px] w-full resize-none rounded-xl border border-[#2a3136] bg-[#0f1418] px-3 py-3 text-sm leading-6 text-[#e6edf3] outline-none transition-colors placeholder:text-[#6f7d87] focus:border-[#7bd0ff]/55"
              placeholder={selectedRunning() ? '这个旁支正在运行，完成后可以继续追问...' : '继续问这个旁支...'}
              value={draft()}
              disabled={!requestedSelectedId() || selectedRunning() || sending()}
              onInput={(event) => updateDraft(event.currentTarget.value)}
              onKeyDown={(event) => {
                if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
                  event.preventDefault();
                  void sendSideMessage();
                }
              }}
            />
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="text-xs text-[#8b949e]">
                {selectedRunning() ? '旁支运行中，正在自动同步状态。' : 'Enter 发送，Shift+Enter 换行。'}
              </div>
              <button
                type="button"
                class="inline-flex h-9 items-center justify-center rounded-full border border-[#7b61ff]/28 bg-[#7b61ff]/12 px-4 text-sm font-semibold text-[#d8ceff] transition-colors hover:bg-[#7b61ff]/18 disabled:cursor-not-allowed disabled:opacity-50"
                disabled={!draft().trim() || !requestedSelectedId() || selectedRunning() || sending()}
                onClick={() => void sendSideMessage()}
              >
                {sending() ? '发送中...' : '发送到旁支'}
              </button>
            </div>
          </div>
        </div>
      </div>
    </section>
    }>
      <section class="side-chat-panel" aria-label="侧边聊天" data-testid="side-chat-panel">
        <header class="side-chat-header">
          <div class="side-chat-heading">
            <h2>侧边聊天</h2>
            <span>{selectedRunning() ? '运行中' : agentDisplayLabel(selectedItem()?.agent_name || sessionStore.currentSession()?.agent_name || '')}</span>
          </div>
          <button type="button" class="side-chat-inject" aria-label={isolated() ? '发回主会话' : '注入主会话'} aria-busy={injecting()}
            title={isolated() ? '将最新回复放入主会话输入框，保留已有草稿' : '将本侧聊新增的提问、回复和执行记录带回主会话'}
            disabled={injecting() || selectedRunning() || sending() || (isolated() ? !latestReply()?.content : !messages().length)} onClick={()=>void injectIntoMain()}>
            <svg aria-hidden="true" width="16" height="16" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
              <path d="M5 16V3m-3 3 3-3 3 3M15 13c0-5-10-2-10-8"/><circle cx="15" cy="15" r="2"/>
            </svg>
            {isolated() ? '发回主会话' : injecting() ? '注入中…' : '注入主会话'}
          </button>
          <Show when={injectionFeedback()}><p class="side-chat-inject-note" role="status">{injectionFeedback()}</p></Show>
        </header>
        <div ref={chatContainer} class="side-chat-messages tcode-scrollbar" role="log" aria-label="侧聊消息">
          <Show when={error()}><div class="side-chat-error" role="alert">{error()}</div></Show>
          <Show when={messages().length} fallback={<div class="side-chat-empty"><b>想单独聊哪一点？</b><p>{isolated()
            ? '旁支独立对话。点击“发回主会话”可以带回最新回复。'
            : '想让主线程知道时，直接说“把这个问题告诉主线程”。要带回完整讨论和资料，点击“注入主会话”。'}</p></div>}>
            <div ref={setMessageListElement} class="side-chat-transcript main-chat-transcript mx-auto flex w-full flex-col">
              <SideChatTranscript messages={messages()} running={selectedRunning()} sessionId={requestedSelectedId()}
                parentId={parentSessionId()} actions={sideActions()} />
            </div>
          </Show>
          <Show when={turnFailure()}>{failure =>
            <div class="side-chat-error" role="alert">
              {failure().message}
              <Show when={failure().text && !draft() && !attachedFiles().length}>
                <button type="button" disabled={selectedRunning() || sending()} onClick={() => {
                  if (draft() || attachedFiles().length) return;
                  updateDraft(failure().text);
                  setTurnFailure(undefined);
                }}>放回输入框</button>
              </Show>
              <button type="button" onClick={() => setTurnFailure(undefined)}>关闭</button>
            </div>}
          </Show>
          <Show when={selectedRunning()}><p class="side-chat-progress" role="status">{question() ? '等待你的回答' : '正在回复…'}</p></Show>
          <Show when={question()} keyed>{request=><QuestionCard request={request}/>}</Show>
          <Show when={requestedSelectedId()}>{id =>
            <InteractionPanel mode="permissions" sessionId={id()} />
          }</Show>
        </div>
        <Show when={editor() !== newEditor() && newEditor()} keyed>{unsent =>
          <PendingDrafts editor={unsent} hidden={checkingSideRequests()}/>
        }</Show>
        <MessageInput onOpenSkills={props.onOpenSkills} onOpenModelSettings={props.onOpenModelSettings} side={{
          id: requestedSelectedId, active: isActive, workspace, draftKey, messages,
          agentName: () => selectedItem()?.agent_name || sessionStore.currentSession()?.agent_name || 'build',
          running:selectedRunning, sending, stopping, currentModel, siteModels:sideModels, editor,
          availableModels: () => myModels()?.models ?? [], pending:checkingSideRequests,
          bindPrediction: controller => { prediction = controller; }, onUploading:setUploading,
          waiting: () => !!question() || !!sessionStore.getSessionRuntimeState(requestedSelectedId()).permissionRequest,
          newChat: props.onNewChat, effort, changeEffort:setEffort,
          changeModel, attachmentProblem, blocked: () => sending() || switching() || uploading() || !parentSessionId() || !requestedSelectedId(),
          send:sendSideMessage, stop:stopSideChat,
        }}/>

      </section>
    </Show>
  );
}
