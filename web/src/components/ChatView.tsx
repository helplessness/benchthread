import { mountHistory, rowReader } from '../api/rowSync';
import TurnReview from './TurnReview';
import { isPhoneWeb } from '../mobile/browserLayout';
import { cloudWorkspace, namedSite } from '../siteSession';
import { composerDrafts, composerKey } from '../stores/composer';
import { createChatTurnRows } from '../utils/chatTurnRows';
import type { SideChatActions } from '../utils/sideChat';
import { ContextProgress, ContextReceipts } from './ContextCompaction';
import { contextReceipts, receiptAnchors, type ContextReceipt } from '../utils/contextCompaction';
import { BenchThreadMark, StudioGlyph } from './StudioGlyph';
import { ModelCallDetails } from './ModelCallDetails';
import ResearchActionCard from './ResearchActionCard';
import WikiActionCard from './WikiActionCard';
import { wikiActionReceipts } from '../utils/wikiAction';
import {researchActionReceipts,researchActionDisplayKey} from '../utils/researchAction';
import {hypothesisMapLinks} from '../api/hypothesisMap';
import {HypothesisEvidenceSummary} from './HypothesisEvidenceMap';
import { publicNarrationText, toolDisplayLabel } from '../utils/userFacingLabels';
import { For, Index, Show, createEffect, createMemo, createSignal, on, onCleanup, onMount, untrack } from 'solid-js';
import { sessionStore, type Message } from '../stores/session';
import type { SessionPlaceStore } from '../stores/sessionPlaces';
import { researchLink, SessionPlaces, type SessionTab } from '../utils/sessionPlaces';
import { sessionWorkspaceId } from '../utils/sessionRuntimeNotices';
import { unreadReplyId } from '../utils/sessionWorkspaces';
import MessageItem, { ToolCallItem } from './MessageItem';
import HumanReviewCard, { reviewReferences, type ReviewReference } from './HumanReviewCard';
import MarkdownContent from './MarkdownContent';
import { getChatRuntimeStatus, getSession, getSymphonyLocalIssues, hasActiveChatSocket } from '../api/client';
import { collectProcessTools, isSubmissionReceipt, processElapsedLabel, type PresentedChatTurn } from '../utils/chatPresentation';
import { followsCloudTurn, hasNewVisibleReceipt, initialStationHistory, mergeAndStabilizeVisibleMessages } from '../utils/messageSnapshots';
import { chatPollDelayMs, createChatPoll } from '../utils/chatSocketLifecycle';
import { followsChatBottom } from '../utils/scrollBoundary';
import { createPageVisibleSignal } from '../utils/pageVisibility';
import { agentDisplayLabel } from './composer/executionLabels';
import { isDelegationTool, processStepState } from '../utils/delegation';
import { delegationHeading } from './SwarmRunSummary';
import BrowserLivePanel from './BrowserLivePanel';
import InteractionPanel from './composer/InteractionPanel';
import ResearchSessionPanel, { type ResearchSessionTab } from './ResearchSessionPanel';
import { ResearchChangesSummary } from './ResearchChangesPanel';
import { researchChangesLinks } from '../api/researchChanges';
import ArtifactDirectoryCard, { createDirectoryViews, directoryFromTool, withoutDirectoryEcho } from './ArtifactDirectoryCard';
import { publishedFileAliases } from '../utils/inlineFiles';

interface RelaySourceProps {
  sideChats?: {session_id: string; parent_session_id?: string; title?: string}[];
  openSideChat?: (id: string) => void;
}
interface ChatViewProps extends RelaySourceProps {
  workspaceLabel: string;
  places: SessionPlaceStore;
  turns: PresentedChatTurn[];
  onStartConversation?: () => void;
  onInitializeWorkspace?: () => void;
  activeTab?: 'task' | ResearchSessionTab;
  workflowRuns?: import('../utils/researchReads').ReproductionRun[] | null;
  onResearchTabChange?: (tab: ResearchSessionTab) => void;
  searchFocus?: {sessionId: string; messageId?: string; key: number};
}

export function MainProcessGroup(props: {
  messages: Message[];
  running: boolean;
  hasFinalResult?: boolean;
  preferenceId: string;
  modelMessageId?: string;
  sideSessionId?: string;
  allowSessionActions?: boolean;
  defaultToolsCollapsed?: boolean;
  includeOrphanOutputs?: boolean;
}) {
  const commentaryText = (message: Message) => publicNarrationText(message.content,
    props.messages.flatMap(entry => (entry.tool_calls || []).map(tool => tool.tool_name)),
  ).trim().replace(
    /^(?:\*{0,2}(?:第[一二三四五六七八九十\d]+步|步骤\s*[一二三四五六七八九十\d]+|Step\s+\d+)\*{0,2})\s*[：:]\s*/iu,
    '',
  );
  const commentary = createMemo(() => {
    const entries = new Map<string, Message>();
    props.messages.forEach((message) => {
      if (message.role === 'assistant' && String(message.content || '').trim()) {
        entries.set(String(message.id || `${message.created_at || ''}:${message.content}`), message);
      }
    });
    const groups: { message: Message; content: string; count: number }[] = [];
    for (const message of entries.values()) {
      const text = commentaryText(message);
      const paragraphs = text.split(/\n\s*\n/).map(part => part.trim());
      const count = paragraphs.every(part => part === paragraphs[0]) ? paragraphs.length : 1;
      const content = count > 1 ? paragraphs[0] : text;
      const previous = groups[groups.length - 1];
      if (previous?.content === content) previous.count += count;
      else groups.push({ message, content, count });
    }
    return groups;
  });
  const tools = createMemo(() => collectProcessTools(props.messages, props.includeOrphanOutputs));
  // Completion starts a fresh disclosure state; an open live view must not
  // prevent auto-collapse, while reopening the completed view stays possible.
  const narrationKey = () => `commentary:${props.preferenceId}${props.hasFinalResult ? ':result' : ''}`;
  const toolsKey = () => `tools:${props.preferenceId}`;
  const narrationCollapsed = createMemo(() =>
    sessionStore.messageToolsCollapsePreference(narrationKey()) ?? Boolean(props.hasFinalResult)
  );
  const toolsCollapsed = createMemo(() =>
    sessionStore.messageToolsCollapsePreference(toolsKey()) ?? (props.defaultToolsCollapsed ?? true)
  );

  // Playback only moves a local cursor over stored receipts. Never rerun a tool.
  const [playhead, setPlayhead] = createSignal(-1);
  const [paused, setPaused] = createSignal(false);
  let timeline: HTMLDivElement | undefined;
  const stopReplay = () => { setPlayhead(-1); setPaused(false); };
  const canReplay = () => Boolean(props.hasFinalResult && !props.running && tools().length > 1);
  createEffect(on(() => props.preferenceId, stopReplay, {defer:true}));
  createEffect(() => {
    const step = playhead();
    if (step < 0) return;
    if (!canReplay() || toolsCollapsed()) { stopReplay(); return; }
    if (paused()) return;
    const count = tools().length;
    const timer = window.setTimeout(() => {
      if (step + 1 >= count) { stopReplay(); return; }
      setPlayhead(step + 1);
      const next = timeline?.children.item(step + 1) as HTMLElement | null;
      if (timeline && next) {
        const top = next.getBoundingClientRect().top - timeline.getBoundingClientRect().top;
        if (top < 0 || top + next.offsetHeight > timeline.clientHeight) timeline.scrollTop += top;
      }
    }, Math.max(450, Math.min(1450, 12000 / count)));
    onCleanup(() => window.clearTimeout(timer));
  });

  const delegation = createMemo(() => delegationHeading(tools()));
  const sectionHeader = (
    title: string,
    collapsed: () => boolean,
    toggle: () => void,
    live = false,
    count?: number,
    summary?: ReturnType<typeof delegationHeading>,
  ) => (
    <button
      type="button"
      class="process-disclosure flex w-full items-center justify-between gap-3 px-4 py-3 text-left transition-colors hover:bg-[#182027]"
      aria-expanded={!collapsed()}
      onClick={toggle}
    >
      <span class="flex items-center gap-2 text-xs font-semibold text-[#c7d2da]">
        <svg aria-hidden="true" xmlns="http://www.w3.org/2000/svg" class={`h-4 w-4 text-[#9faeb7] transition-transform ${collapsed() ? '' : 'rotate-90'}`} fill="none" viewBox="0 0 24 24" stroke="currentColor">
          <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 5l7 7-7 7" />
        </svg>
        <Show when={live}><span class="h-2 w-2 rounded-full bg-[#38bdf8] animate-pulse" /></Show>
        {`${title}${count !== undefined ? ` · ${count}` : ''}`}
        <Show when={collapsed() && summary}>{item =>
          <span class="text-xs font-medium" classList={{'text-[var(--tcode-danger)]': item().failed, 'text-[var(--tcode-warning-text)]': item().attention}}
            data-delegation-status>{item().label}</span>
        }</Show>
      </span>
      <span class="process-disclosure-hint">{collapsed() ? '展开' : '收起'}</span>
    </button>
  );

  const [showCalls, setShowCalls] = createSignal(false);
  return (
    <div class="process-transcript">
      <Show when={tools().length > 0}>
        <section class="process-tools">
          <div class="process-heading"><StudioGlyph name="changes" size={15}/>
          {sectionHeader(
            '运行工具',
            toolsCollapsed,
            () => sessionStore.setMessageToolsCollapsed(toolsKey(), !toolsCollapsed()),
            false,
            tools().length,
            delegation(),
          )}
          <Show when={canReplay() && processElapsedLabel(tools())}>{duration =>
            <span class="process-duration" title="从首个工具启动到最后一个工具结束">{duration()}</span>
          }</Show>
          <Show when={canReplay()}>
            <button class="process-replay" type="button" title="按顺序回看记录，不会重新执行任务" onClick={() => {
              if (playhead() >= 0) { setPaused(value => !value); return; }
              sessionStore.setMessageToolsCollapsed(toolsKey(), false);
              if (timeline) timeline.scrollTop = 0;
              setPlayhead(0);
            }}>
              <svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true">
                <path d={playhead() < 0 || paused() ? 'M4 2.5 13 8 4 13.5Z' : 'M5 3v10m6-10v10'}/>
              </svg>
              {playhead() < 0 ? '回放' : paused() ? '继续回放' : '暂停回放'}
            </button>
            <Show when={playhead() >= 0}>
              <span class="process-count">{playhead()+1}/{tools().length}</span>
              <button type="button" class="process-replay" aria-label="结束回放" onClick={stopReplay}><StudioGlyph name="close"/></button>
            </Show>
          </Show></div>
          <Show when={!toolsCollapsed()}>
            <div ref={timeline} class="process-scroll process-timeline max-h-[min(36rem,60vh)] overflow-y-auto overscroll-x-contain overscroll-y-auto space-y-2 border-t border-[#2a3136] px-3 py-3"
              role="region" aria-label="工具调用记录" tabIndex={0}>
              <For each={tools()}>
                {(entry, index) => <div class="process-step" data-state={processStepState(entry.tool)}
                  data-branch={isDelegationTool(entry.tool.tool_name)}
                  data-replay={playhead() < 0 ? undefined : playhead() === index() ? 'current' : playhead() > index() ? 'past' : 'next'}>
                  <i class="process-node" aria-hidden="true" />
                  <ToolCallItem messageId={entry.messageId} tool={entry.tool} index={entry.index}
                    allowSessionActions={props.allowSessionActions} timeline/>
                </div>}
              </For>
            </div>
          </Show>
        </section>
      </Show>
      <Show when={commentary().length > 0}>
        <section class="process-commentary">
          {sectionHeader(
            props.running ? '实时行动说明' : '行动说明',
            narrationCollapsed,
            () => sessionStore.setMessageToolsCollapsed(narrationKey(), !narrationCollapsed()),
            props.running,
          )}
          <Show when={!narrationCollapsed()}>
            <div class="process-scroll max-h-[min(25rem,60vh)] overflow-y-auto overscroll-x-contain overscroll-y-auto divide-y divide-[#31536a]/70 border-t border-[#31536a]/80 px-4"
              role="region" aria-label="旁白内容" tabIndex={0}>
              <For each={commentary()}>
                {(entry) => (
                  <div class="flex min-w-0 items-start gap-2 py-3">
                    <MarkdownContent
                      content={entry.content}
                      role="assistant"
                      sideSessionId={props.sideSessionId}
                      allowSessionActions={props.allowSessionActions}
                      renderKey={`commentary:${entry.message.id}`}
                      class="min-w-0 flex-1 text-sm text-[#d7e5ec]"
                    />
                    <Show when={entry.count > 1}>
                      <span class="shrink-0 rounded-full border border-current/20 px-2 py-0.5 text-xs opacity-70"
                        aria-label={`重复 ${entry.count} 次`}>{`×${entry.count}`}</span>
                    </Show>
                  </div>
                )}
              </For>
            </div>
          </Show>
        </section>
      </Show>
      <Show when={props.modelMessageId}>{id => <section class="process-model-calls">
        {sectionHeader('模型调用', () => !showCalls(), () => setShowCalls(value => !value))}
        <Show when={showCalls()}><ModelCallDetails messageId={id()} running={props.running} sessionId={props.sideSessionId}/></Show>
      </section>}</Show>
    </div>
  );
}

export function MainChatTurn(props: RelaySourceProps & {
  previous?: PresentedChatTurn;
  turn: PresentedChatTurn; latestAssistantMessageId: string; receipts?: Map<string, ContextReceipt[]>;
  expandedReceipts?: Set<string>;
  directoryViews?: ReturnType<typeof createDirectoryViews>;
  sideSessionId?: string;
  side?: SideChatActions;
}) {
  const sessionId = () => props.sideSessionId ?? sessionStore.currentSessionId() ?? '';
  const main = () => props.sideSessionId === undefined;
  const sideOrigin = () => props.turn.result?.metadata?.side_origin_id || props.turn.user?.metadata?.side_origin_id;
  const sourceSideId = () => props.sideSessionId || sideOrigin();
  const modelMessageId = () => {
    if (sideOrigin()) return;
    const user = props.turn.user;
    if (!main() && (!props.side || user?.id.startsWith('local-side-user-'))) return;
    if (!user || user.presentation === 'async_hidden_prompt' || user.metadata?.guidance || user.metadata?.side_chat_source) return undefined;
    const runtime = user.metadata?.source_runtime_id || props.turn.result?.metadata?.source_runtime_id;
    if (runtime && runtime !== 'tcode-native') return undefined;
    return String(user.metadata?.model_call_user_id || user.id || '') || undefined;
  };
  const stageResults = () => props.turn.processMessages.filter(message => message.metadata?.goal_stage_result === true);
  // Acknowledge the change in the conversation, even after the action log
  // folds. Keep tool receipts on that same message in the action log.
  const relayReply = createMemo(() => props.turn.user?.metadata?.side_chat_source && props.turn.user.metadata.guidance
    ? props.turn.processMessages.find(m => m.role === 'assistant' && m.presentation === 'commentary' &&
      !m.metadata?.superseded_by_guidance && m.content.trim()) : undefined);
  // The stream is public, but it is classified only when we know whether
  // this step called a tool. Keep it readable outside both disclosures until
  // then. A final candidate still has to pass the server's completion checks.
  const liveReply = createMemo(() => {
    if (!props.turn.running || props.turn.result) return;
    const messages = props.turn.processMessages;
    const message = messages[messages.length - 1];
    if (message?.role === 'assistant' && !message.metadata?.goal_stage_result && message.content?.trim()
      && (message.presentation === 'model_output' || message.presentation === 'final')) return message;
  });
  const processMessages = createMemo(() => props.turn.processMessages
    .filter(message => message.metadata?.goal_stage_result !== true)
    .map(message => message === relayReply() || (message.id && message.id === liveReply()?.id)
      ? {...message, content: ''} : message));
  const turnTools = createMemo(() => collectProcessTools([
    ...props.turn.processMessages, ...(props.turn.result ? [props.turn.result] : []),
  ]).map(({tool}) => tool));
  const directoryReceipts = createMemo(() => turnTools().flatMap((tool, index) => {
    const page = directoryFromTool(tool);
    return page ? [{ page, id: JSON.stringify([props.turn.key, tool.call_id || index]) }] : [];
  }));
  const directories = createMemo(() => directoryReceipts().map(entry => entry.page));
  const hasDirectories = createMemo(() => directoryReceipts().length > 0);
  const fileAliases = createMemo(() => publishedFileAliases(turnTools()));
  const renderDirectories = () => <Index each={directoryReceipts()}>{entry =>
    <ArtifactDirectoryCard page={entry().page} receiptId={entry().id} views={props.directoryViews}
      sessionId={sourceSideId() || sessionId()} isCurrent={props.side?.isCurrent} />
  }</Index>;
  const cleanDirectoryEcho = (message: Message) => {
    if (!directories().length || message.role !== 'assistant' || !message.content) return message;
    const content = withoutDirectoryEcho(message.content, directories());
    return content === message.content ? message : { ...message, content };
  };
  const reviewCards = createMemo<ReviewReference[]>(previous => reviewReferences(turnTools(), previous), []);
  const wikiCards = createMemo(() => wikiActionReceipts(turnTools()));
  const actionCards=createMemo(()=>{
    const current=researchActionReceipts(turnTools());
    if (!current.length) return current;
    const history = main() ? sessionStore.messages() : props.side?.messages || [];
    const latest=new Map(researchActionReceipts(collectProcessTools(history).map(entry=>entry.tool)).map(action=>[researchActionDisplayKey(action),action]));
    return current.map(action=>latest.get(researchActionDisplayKey(action))||action);
  });
  const evidenceLinks=createMemo(()=>hypothesisMapLinks(turnTools()));
  const changeLinks=createMemo(()=>researchChangesLinks(turnTools()));
  const topicPapers = createMemo(() => {
    const papers = new Map<string, {title: string; path?: string}>();
    for (const tool of turnTools()) {
      if (tool.tool_name !== 'paper_wiki_get_page' || tool.error || tool.state !== 'completed') continue;
      const sources = tool.metadata?.topic_sources;
      if (Array.isArray(sources)) for (const source of sources) {
        if (typeof source?.doc_id === 'string' && typeof source.title === 'string') papers.set(source.doc_id, {title:source.title, path:source.path});
      }
    }
    return [...papers.entries()];
  });
  return <div class="flex min-w-0 flex-col gap-4" data-search-message-ids={main() ? [props.turn.user?.id, props.turn.result?.id, ...props.turn.processMessages.map(message=>message.id)].filter(Boolean).join(' ') : undefined}>
    <Show when={props.turn.user?.presentation !== 'async_hidden_prompt' ? props.turn.user : undefined}>
      {message => <><div class="main-chat-row main-chat-row--user" aria-label={main() ? undefined : '用户问题'}>
        <Show when={message().metadata?.side_chat_source}>{source => {
          const tab = () => props.sideChats?.find(item => item.session_id === source().session_id &&
            item.parent_session_id === sessionStore.currentSessionId());
          const sourceTitle = () => {
            const title = tab()?.title || '';
            const auto = title.match(/^侧边聊天\s*·\s*(.*)/);
            const topic = auto ? auto[1].split(/[，。！？\n]/, 1)[0].trim() : title;
            return topic && topic !== '侧边聊天' ? topic : source().title;
          };
          return <div class="side-relay-source">
            <StudioGlyph name="chat" size={14}/><span>由 BenchThread 从</span>
            <Show when={tab()} fallback={<span class="side-relay-title" title="来源侧聊已关闭">{source().title}</span>}>
              <button type="button" class="side-relay-title" title={sourceTitle()} onClick={() => {
                if (tab()) props.openSideChat?.(source().session_id);
              }}>{sourceTitle()}</button>
            </Show>
            <span>发来</span>
          </div>;
        }}</Show>
        <MessageItem message={message()} latestAssistantMessageId={props.latestAssistantMessageId}
          side={props.side} allowSessionActions={main() && !message().metadata?.side_chat_source}/>
      </div>
        <ContextReceipts items={props.receipts?.get(message().id)} expanded={props.expandedReceipts} />
      </>}
    </Show>
    <Show when={relayReply()}>{message =>
      <div class="main-chat-row main-chat-row--agent" aria-label="主线程回应">
        <MarkdownContent content={publicNarrationText(message().content, turnTools().map(t => t.tool_name))}
          role="assistant" renderKey={`relay:${message().id}`}/>
      </div>}
    </Show>
    <Show when={modelMessageId() || processMessages().some(message => message.content?.trim() || message.tool_calls?.length || message.content_blocks?.length)}>
      <div class="main-chat-row main-chat-row--agent main-chat-row--process">
        <MainProcessGroup messages={processMessages().map(cleanDirectoryEcho)} running={props.turn.running}
          hasFinalResult={Boolean(props.turn.result)} modelMessageId={modelMessageId()}
          preferenceId={main() ? props.turn.key : `side:${props.sideSessionId}:${props.turn.key}`}
          defaultToolsCollapsed={main() ? undefined : true} includeOrphanOutputs={!main()}
          allowSessionActions={main() && !sideOrigin()} sideSessionId={sourceSideId()}/>
      </div>
    </Show>
    <For each={stageResults()}>{message => <div class="main-chat-row main-chat-row--agent">
      <MessageItem message={cleanDirectoryEcho(message)} latestAssistantMessageId={props.latestAssistantMessageId}
        fileAliases={fileAliases()} allowSessionActions={main()} side={props.side} resultSessionId={sourceSideId() || sessionId()}/>
    </div>}</For>
    <Show when={liveReply()}>{message =>
      <div class="main-chat-row main-chat-row--agent" aria-label="正在回复" aria-busy="true">
        <MarkdownContent content={publicNarrationText(cleanDirectoryEcho(message()).content, turnTools().map(t => t.tool_name))}
          role="assistant" renderKey={`stream:${message().id}`}/>
      </div>}
    </Show>
    <Show when={props.turn.result}>
      {message => <><div class="main-chat-row main-chat-row--agent" aria-label={main() ? undefined : 'Agent 回复'}>
        <MessageItem message={isSubmissionReceipt(props.turn) ? { ...message(), verification: undefined } : cleanDirectoryEcho(message())}
          latestAssistantMessageId={props.latestAssistantMessageId}
          resultSessionId={sourceSideId() || sessionId()}
          allowSessionActions={main()} side={props.side}
          running={props.turn.running}
          fileAliases={fileAliases()}
          renderResultContent={hasDirectories() ? renderDirectories : undefined}/>
        <Show when={main() && !sideOrigin() && !props.turn.running && !namedSite && !isPhoneWeb()
          && sessionId() && message().role === 'assistant'}>
          <div class="mt-2">
            <TurnReview session={sessionId()} workspace={sessionWorkspaceId(sessionStore.currentSession())}
              turn={props.turn} previous={props.previous} links={changeLinks().filter(link=>link.workspace_id===sessionWorkspaceId(sessionStore.currentSession()))}
              isolated={!!sessionStore.currentSession()?.metadata?.agent_workspace?.isolated}/>
          </div>
        </Show>
      </div>
        <ContextReceipts items={props.receipts?.get(message().id)} expanded={props.expandedReceipts} />
        <Show when={message().metadata?.fork_point}>
          <div class="chat-fork-point">{sideOrigin() ? '从侧聊分支，历史文件仍在原侧聊' : '分支从这里开始，原会话保持不变'}</div>
        </Show>
      </>}
    </Show>
    <Show when={!props.turn.result && hasDirectories()}>
      <div class="main-chat-row main-chat-row--agent">{renderDirectories()}</div>
    </Show>
    <Show when={!sideOrigin() && (main() || props.side)}>
      <For each={reviewCards()}>{reference => <div class="main-chat-row main-chat-row--agent">
        <HumanReviewCard reference={reference} sessionId={sessionId()} parentId={props.side?.parentId}/>
      </div>}</For>
      <Show when={!props.turn.running}>
        <For each={wikiCards()}>{action => <div class="main-chat-row main-chat-row--agent">
          <WikiActionCard action={action} side={props.side}/>
        </div>}</For>
        <For each={actionCards()}>{action => <div class="main-chat-row main-chat-row--agent">
          <ResearchActionCard action={action} side={props.side}/>
        </div>}</For>
      </Show>
      <For each={evidenceLinks()}>{link => <div class="main-chat-row main-chat-row--agent">
        <HypothesisEvidenceSummary link={link}/>
      </div>}</For>
      <For each={changeLinks()}>{link => <div class="main-chat-row main-chat-row--agent">
        <ResearchChangesSummary link={link}/>
      </div>}</For>
    </Show>
    <Show when={topicPapers().length}><div class="main-chat-row main-chat-row--agent flex flex-wrap items-center gap-2 text-sm">
      <span>查看来源原文</span><For each={topicPapers()}>{([docId, {title,path}]) =>
        <button class="text-left underline underline-offset-2" onClick={() => path ? sessionStore.requestFilePreview(path, undefined, sourceSideId()) : window.dispatchEvent(
          new CustomEvent('tcode-preview-library-paper', {detail: {docId, title}}))}>{title}</button>
      }</For>
    </div></Show>
  </div>;
}

export default function ChatView(props: ChatViewProps) {
  let chatContainer: HTMLDivElement | undefined;
  let contentResizeObserver: ResizeObserver | undefined;
  let pendingScrollFrame: number | undefined;
  const [messageListElement, setMessageListElement] = createSignal<HTMLDivElement>();
  const [researchElement, setResearchElement] = createSignal<HTMLDivElement>();
  const activeTab = () => props.activeTab || 'task';
  const currentSession = createMemo(() => sessionStore.currentSession());
  const researchId = createMemo(() => researchLink(currentSession()));
  const researchWorkspace = createMemo(() => sessionWorkspaceId(currentSession()));
  const pageVisible = createPageVisibleSignal();
  const presentedTurns = () => props.turns;
  const receipts = createMemo(() => contextReceipts(currentSession()?.metadata?.context_compactions));
  // Keep disclosures open when a live row is replaced with a persisted message ID.
  const expandedReceipts = createMemo(() => {
    sessionStore.currentSessionId();
    return new Set<string>();
  });
  const directoryViews = createMemo(() => {
    sessionStore.currentSessionId();
    return createDirectoryViews();
  });
  const anchors = createMemo(() => receiptAnchors(presentedTurns(), receipts()));
  const contextPhase = () => sessionStore.getSessionRuntimeState(sessionStore.currentSessionId() || '').contextPhase
    || currentSession()?.metadata?.context_usage?.phase;
  const turnRows = createChatTurnRows(presentedTurns);
  const unreadReply = createMemo(() => unreadReplyId(currentSession()));
  createEffect(() => {
    const replyId = unreadReply();
    const sessionId = sessionStore.currentSessionId();
    if (!replyId || !sessionId || !pageVisible() || activeTab() !== 'task') return;
    if (!presentedTurns().some(turn => turn.result?.id === replyId)) return;
    const reply = messageListElement()?.querySelector(`[data-message-id="${CSS.escape(replyId)}"]`);
    if (!reply) return;
    // Selecting a session can precede loading its messages, or restore a scrolled-up transcript.
    let visible = false;
    const markViewed = () => {
      if (visible && document.hasFocus() && !document.hidden) sessionStore.markReplyViewed(sessionId, replyId);
    };
    const observer = new IntersectionObserver(([entry]) => {
      visible = entry.isIntersecting;
      markViewed();
    });
    observer.observe(reply);
    window.addEventListener('focus', markViewed);
    onCleanup(() => { observer.disconnect(); window.removeEventListener('focus', markViewed); });
  });
  const latestAssistantMessageId = createMemo(() => {
    const messages = sessionStore.messages();
    for (let index = messages.length - 1; index >= 0; index -= 1) {
      if (messages[index].role === 'assistant') {
        return messages[index].id;
      }
    }
    return '';
  });
  // 离开底部即暂停跟随，避免小幅向上滚动后又被内容更新拉回。
  const [userScrolledUp, setUserScrolledUp] = createSignal(false);
  let followedTop: number | undefined;
  let appliedSearchKey: number | undefined;
  const searchTargetReady = createMemo(() => {
    const id = props.searchFocus?.messageId;
    return Boolean(id && presentedTurns().some(turn => turn.user?.id === id || turn.result?.id === id || turn.processMessages.some(message=>message.id===id)));
  });
  createEffect(() => {
    const request = props.searchFocus;
    const list = messageListElement();
    if (!request || !list || activeTab() !== 'task' || request.key === appliedSearchKey || request.sessionId !== sessionStore.currentSessionId()) return;
    if (request.messageId && !searchTargetReady()) return;
    let highlighted: HTMLElement | undefined;
    let clearHighlight: number | undefined;
    const timer = window.setTimeout(() => {
      cancelRestore();
      if (!request.messageId) {
        jumpToLatest();
        appliedSearchKey = request.key;
        return;
      }
      const target = [...list.querySelectorAll<HTMLElement>('[data-search-message-ids]')]
        .find(element => element.dataset.searchMessageIds?.split(' ').includes(request.messageId!));
      if (target) {
        setUserScrolledUp(true);
        target.scrollIntoView({block: 'start'});
        target.tabIndex = -1; target.focus({preventScroll: true});
        // Keep the destination visible even when the desktop window is unfocused.
        highlighted = target;
        target.setAttribute('data-turn-target', '');
        clearHighlight = window.setTimeout(() => target.removeAttribute('data-turn-target'), 2400);
        appliedSearchKey = request.key;
      }
    }, 60);
    onCleanup(() => {
      window.clearTimeout(timer);
      window.clearTimeout(clearHighlight);
      highlighted?.removeAttribute('data-turn-target');
    });
  });
  type ReadingPosition = { top: number; message?: string; offset?: number };
  const positions = new SessionPlaces<Partial<Record<SessionTab, ReadingPosition>>>();
  createEffect(() => positions.retain(props.places.liveKeys()));
  let pendingPosition: ReadingPosition | undefined;
  const cancelRestore = () => { pendingPosition = undefined; };

  const handleChatScroll = () => {
    const pane = chatContainer;
    if (!pane?.clientHeight || pendingPosition) return;
    const key = props.places.key(), tab = activeTab();
    const follow = tab === 'task' && followsChatBottom(pane, userScrolledUp() ? undefined : followedTop);
    // A layout change may cause more than one scroll event before the next
    // frame. Keep the target until a gesture or a real departure from the tail.
    if (!follow) followedTop = undefined;
    else if (!followsChatBottom(pane)) scheduleScrollAfterContentResize();
    setUserScrolledUp(!follow && tab === 'task');
    const saved: ReadingPosition | undefined = follow ? undefined : { top: pane.scrollTop };
    if (saved && tab === 'task') {
      // A message anchor survives line wrapping and additional earlier messages.
      const bounds = pane.getBoundingClientRect();
      const row = document.elementFromPoint(bounds.left + bounds.width / 2, bounds.top + 12)
        ?.closest<HTMLElement>('[data-search-message-ids]');
      if (row && pane.contains(row)) {
        saved.message = row.dataset.searchMessageIds?.split(' ')[0];
        saved.offset = row.getBoundingClientRect().top - bounds.top;
      }
    }
    positions.remember(key, {...positions.get(key), [tab]: saved});
  };

  const restorePosition = () => {
    const pane = chatContainer, saved = pendingPosition;
    if (!pane?.clientHeight || !saved) return;
    const row = saved.message && [...pane.querySelectorAll<HTMLElement>('[data-search-message-ids]')]
      .find(el => el.dataset.searchMessageIds?.split(' ').includes(saved.message!));
    const target = row ? pane.scrollTop + row.getBoundingClientRect().top
      - pane.getBoundingClientRect().top - (saved.offset || 0) : saved.top;
    pane.scrollTop = Math.max(0, target);
    if (Math.abs(pane.scrollTop - Math.max(0, target)) < 1) cancelRestore();
  };

  const handleChatWheel = (event: WheelEvent) => {
    // Wheel intent arrives before scroll/ResizeObserver: cancel pending bottom
    // following immediately so freshly loaded content cannot pull history back.
    cancelRestore();
    followedTop = undefined;
    if (activeTab() === 'task' && event.deltaY < 0) setUserScrolledUp(true);
  };

  const handleContentInteraction = (event: PointerEvent | KeyboardEvent) => {
    cancelRestore();
    followedTop = undefined;
    // Local diagram disclosures/forms can resize the last message. Reading or
    // editing them is explicit intent to keep position, even at the chat bottom.
    if (event.target instanceof Element && event.target.closest('.intelligent-canvas, .smart-results, .sent-smart-ref, [data-mcp-app]')) {
      setUserScrolledUp(true);
    }
  };

  const scrollToBottom = () => {
    if (chatContainer) {
      chatContainer.scrollTop = chatContainer.scrollHeight;
      followedTop = chatContainer.scrollTop;
    }
  };

  const jumpToLatest = () => {
    cancelRestore();
    scrollToBottom();
    setUserScrolledUp(false);
  };
  const JumpToLatestButton = () => (
    <button
      type="button"
      class="inline-flex min-h-11 shrink-0 cursor-pointer items-center gap-2 whitespace-nowrap rounded-full border border-[var(--tcode-border-strong)] bg-[var(--tcode-surface)] py-1.5 pl-2 pr-4 text-[13px] font-semibold text-[var(--tcode-text)] shadow-[0_3px_12px_#0002] hover:border-[var(--tcode-primary)] hover:bg-[var(--tcode-surface-soft)] active:bg-[var(--tcode-surface-muted)] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--tcode-primary)] motion-safe:transition-colors"
      aria-label="跳转到最新回复"
      data-hint=""
      onClick={jumpToLatest}
    >
      <span aria-hidden="true" class="grid size-7 shrink-0 place-items-center rounded-full bg-[var(--tcode-surface-muted)] text-[var(--tcode-primary)]">
        <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" class="size-4">
          <path d="M8 2.5V10m-3-3 3 3 3-3M4 13h8" />
        </svg>
      </span>
      <span class="chat-latest-label">跳转到最新回复</span>
    </button>
  );

  // 只有在用户没有向上翻看时才自动滚到底
  const scrollToBottomIfAtBottom = () => {
    // 研究页复用外层滚动容器，但不属于聊天时间线。后台消息轮询和
    // ResizeObserver 不应改变用户正在阅读或填写的研究页位置。
    if (pendingPosition) { restorePosition(); return; }
    if (activeTab() !== 'task') return;
    if (!userScrolledUp()) {
      scrollToBottom();
    }
  };

  const scheduleScrollAfterContentResize = () => {
    if (pendingScrollFrame !== undefined) {
      window.cancelAnimationFrame(pendingScrollFrame);
    }
    pendingScrollFrame = window.requestAnimationFrame(() => {
      pendingScrollFrame = undefined;
      scrollToBottomIfAtBottom();
    });
  };

  const isActiveAsyncIssueState = (state?: string) => {
    const normalized = String(state || '').trim().toLowerCase();
    return (
      normalized === 'in progress'
      || normalized === 'running'
      || normalized === 'processing'
      || normalized === 'queued'
      || normalized === 'pending'
      || normalized === 'review_pending'
      || normalized === 'open'
    );
  };

  // Record each conversation and each research page separately. During an
  // async load scrollTop may be clamped until the actual content is rendered.
  createEffect(on([props.places.key, activeTab], ([key, tab]) => {
    followedTop = undefined;
    pendingPosition = positions.get(key)?.[tab];
    setUserScrolledUp(tab === 'task' && !!pendingPosition);
    if (chatContainer && !pendingPosition && tab !== 'task') chatContainer.scrollTop = 0;
    scheduleScrollAfterContentResize();
    const timer = window.setTimeout(cancelRestore, 5000);
    onCleanup(() => window.clearTimeout(timer));
  }));

  // 新消息到来时，只在用户没有向上翻看历史的情况下才自动滚到底
  createEffect(on(() => sessionStore.messages().length, () => {
    scheduleScrollAfterContentResize();
  }));

  // 流式内容会改变最后一条消息的高度，但不会改变消息数量。
  // 使用 ResizeObserver 跟随底部；用户向上阅读时则完全不干预当前位置。
  createEffect(() => {
    const list = activeTab() === 'task' ? messageListElement() : researchElement();
    contentResizeObserver?.disconnect();
    if (!list || typeof ResizeObserver === 'undefined') return;
    contentResizeObserver = new ResizeObserver(scheduleScrollAfterContentResize);
    contentResizeObserver.observe(list);
    // The composer and running status change the bottom padding without
    // changing the outer box. Follow the actual space left for messages.
    if (chatContainer) contentResizeObserver.observe(chatContainer);
  });

  onCleanup(() => {
    contentResizeObserver?.disconnect();
    contentResizeObserver = undefined;
    if (pendingScrollFrame !== undefined) {
      window.cancelAnimationFrame(pendingScrollFrame);
      pendingScrollFrame = undefined;
    }
  });

  createEffect(() => {
    const sessionId = sessionStore.currentSessionId();
    const visible = pageVisible();
    if (!sessionId || !visible) return;

    const existsInStore = untrack(() =>
      sessionStore.sessions().some((s) => s.session_id === sessionId)
    );
    if (!existsInStore) return;

    let disposed = false;
    let timer: number | undefined;
    let consecutiveFailures = 0;
    let hasActiveAsyncIssue = false;
    const historyReader = namedSite ? undefined : rowReader('messages');
    if (historyReader) onCleanup(mountHistory(sessionId, historyReader));
    let initialHistory = namedSite ? initialStationHistory(untrack(sessionStore.messages)) : undefined;
    const activity = namedSite ? new AbortController() : undefined;
    onCleanup(() => activity?.abort());
    const readRuntime = () => activity
      ? getChatRuntimeStatus(sessionId, activity.signal)
      : getChatRuntimeStatus(sessionId);

    // A response can outlive both the selected session and this effect (even
    // when the user switches away and back). A live socket owns newer turns.
    const ownsSnapshot = () => !disposed && pageVisible()
      && sessionStore.currentSessionId() === sessionId && !hasActiveChatSocket(sessionId);

    const syncRuntimeStatus = async () => {
      const fresh = initialHistory;
      initialHistory = undefined;
      try {
        const [runtime, localIssuesData] = await Promise.all([
          readRuntime(),
          getSymphonyLocalIssues(200, sessionId, namedSite ? {
            sessionIds: [sessionId], activity: true, signal: activity?.signal,
          } : undefined),
        ]);
        if (!runtime) return;
        // A new user turn may have started while this background poll was in
        // flight. Its live socket owns foreground state until it finishes.
        if (!ownsSnapshot()) return;

        hasActiveAsyncIssue = (Array.isArray(localIssuesData?.issues) ? localIssuesData.issues : [])
          .some((issue) => isActiveAsyncIssueState(issue?.state));

        const waitingNextStep =
          runtime.pending_guidance_count > 0 ||
          Boolean(runtime.guidance_worker_active);
        const interruptGuidance = Boolean(runtime.pending_guidance_interrupt);
        // The status API separates chat ownership from detached descendants.
        const running = Boolean(runtime.running) && contextPhase() !== 'manual';
        const currentHistory = !!fresh && !running && !hasActiveAsyncIssue && !waitingNextStep &&
          !runtime.workflow_background_active && !runtime.child_session_active &&
          !localIssuesData?.unavailable && Array.isArray(localIssuesData?.issues) &&
          fresh(sessionStore.messages(), localIssuesData.issues);

        sessionStore.setSessionIsRunning(sessionId, running);
        if (sessionStore.getSessionRuntimeState(sessionId).questionRequest) {
          sessionStore.setSessionStatus(sessionId, '需要回答问题');
        } else if (!running && waitingNextStep) {
          sessionStore.setSessionStatus(
            sessionId,
            interruptGuidance ? '待接入指导（单步）' : '待执行追加指导（单步）',
          );
        } else if (hasActiveAsyncIssue) {
          sessionStore.setSessionStatus(sessionId, '异步运行');
        } else if (!running) {
          sessionStore.setSessionStatus(sessionId, '');
        } else {
          if (runtime.workflow_background_active || runtime.child_session_active) {
            sessionStore.setSessionStatus(sessionId, '后台编排继续执行中...');
          } else {
            sessionStore.setSessionStatus(sessionId, '后台继续处理中...');
          }
        }
        return { currentHistory };
      } catch (e) {
        console.error('Runtime status sync error:', e);
      }
    };

    const scheduleNextPoll = () => {
      if (disposed || !pageVisible()) return;
      // A detached job can finish while the composer is idle, even if another
      // client has already read the notification. Keep only its visible chat warm.
      const delay = chatPollDelayMs(sessionStore.isRunning() || hasActiveAsyncIssue, consecutiveFailures);
      timer = window.setTimeout(() => void poll(), delay);
    };

    const poll = createChatPoll(ownsSnapshot, async takeReceipt => {
      if (disposed || !pageVisible()) return;
      if (sessionStore.currentSessionId() !== sessionId) return;
      let pollSucceeded = true;
      try {
        const hasLiveSocket = hasActiveChatSocket(sessionId);
        if (hasLiveSocket) {
          // A live socket does not guarantee receipt of an earlier question.
          pollSucceeded = Boolean(await readRuntime());
        }
        if (!hasLiveSocket && sessionStore.getSessionRuntimeState(sessionId).contextPhase !== 'manual') {
          const runtimeSynced = await syncRuntimeStatus();
          if (!ownsSnapshot()) return;
          const currentMessages = sessionStore.messages();
          const receipt = takeReceipt();
          if (runtimeSynced?.currentHistory && !receipt) return;
          const latest = await getSession(sessionId, { bustCache: receipt, reader:historyReader });
          if (!ownsSnapshot() || currentMessages !== sessionStore.messages()) return;
          const snapshotSynced = Boolean(latest?.session_id === sessionId && Array.isArray(latest.messages));
          pollSucceeded = !!runtimeSynced || snapshotSynced;

          if (snapshotSynced && latest) {
            const stableNext = mergeAndStabilizeVisibleMessages(currentMessages, latest.messages);
            if (stableNext !== currentMessages) sessionStore.setMessages(stableNext);
            // The server commits the card and its claimable receipt together.
            // Adopt the revision only alongside the matching visible history.
            const metadata = latest.metadata;
            sessionStore.updateContext(sessionId, metadata, true);
            const receivedReply = namedSite && metadata?.chat_history_confirmed === true && cloudWorkspace()
              && followsCloudTurn(currentMessages, latest.messages, stableNext);
            const draft = receivedReply && composerDrafts.get(composerKey(sessionId));
            const answered = draft && !draft.text && !draft.files.length && !draft.selectedSkills?.length
              && !draft.roundRef && !draft.structureRefs?.length;
            if (namedSite && metadata?.chat_version && metadata.chat_history_confirmed !== false && ownsSnapshot()
              && (answered || hasNewVisibleReceipt(
                sessionStore.currentSession()?.metadata?.async_completion_events, metadata.async_completion_events, stableNext,
              ))) {
              sessionStore.setSessions(rows => rows.map(row => row.session_id === sessionId
                ? { ...row, metadata: { ...row.metadata, chat_version: metadata.chat_version,
                    async_completion_events: metadata.async_completion_events } } : row));
            }
          }
        }
      } catch (e) {
        console.error('Session sync error:', e);
        pollSucceeded = false;
      } finally {
        consecutiveFailures = pollSucceeded ? 0 : consecutiveFailures + 1;
      }
    }, scheduleNextPoll);

    const wake = (receipt: boolean) => {
      consecutiveFailures = 0;
      if (timer !== undefined) window.clearTimeout(timer);
      timer = undefined;
      void poll(receipt);
    };
    const handleOnline = () => wake(false);
    const phoneChanged = () => { if (ownsSnapshot()) wake(true); };

    // A second client can own the turn just as this tab starts sending.
    // Don't leave a running chat waiting on the previous 15-second idle timer.
    createEffect(on(sessionStore.isRunning, running => {
      if (!running || timer === undefined || consecutiveFailures) return;
      window.clearTimeout(timer);
      scheduleNextPoll();
    }, {defer: true}));

    // Resuming a held message can start a background turn without opening
    // a foreground socket. Refresh at the handoff and when delivery lands.
    if (!namedSite) createEffect(on(
      () => sessionStore.getSessionRuntimeState(sessionId).guidanceStatuses,
      (next, previous) => {
        if (!previous || !next || previous === next || !ownsSnapshot()) return;
        if (Object.entries(next).some(([id, status]) =>
          previous[id] && previous[id] !== status &&
          (status === 'applied' || (previous[id] === 'paused' && ['pending', 'claimed', 'applying'].includes(status)))
        )) wake(true);
      },
      { defer: true },
    ));

    // Reuse the existing unread-notification poll. Only a new receipt for this
    // conversation wakes the idle view, without another timer or a page reload.
    createEffect(on(() => currentSession()?.async_completion_unread_count || 0, (count, previous) => {
      if (count > (previous ?? 0) && ownsSnapshot()) wake(true);
    }, {defer: true}));

    // The first poll reads contextPhase synchronously and writes back to the
    // same runtime store after fetch. Only session/visibility should restart
    // this effect. Later polls already run outside its dependency tracking.
    void untrack(poll);
    window.addEventListener('online', handleOnline);
    if (!namedSite) window.addEventListener('tcode:phone-change', phoneChanged);

    onCleanup(() => {
      disposed = true;
      if (timer !== undefined) window.clearTimeout(timer);
      window.removeEventListener('online', handleOnline);
      window.removeEventListener('tcode:phone-change', phoneChanged);
    });
  });

  return (
    <div
      ref={chatContainer}
      data-chat-timeline
      data-research-view={activeTab() !== 'task'}
      class="tcode-scrollbar min-h-0 flex-1 overflow-y-auto overscroll-contain px-4 py-5 [overflow-anchor:none] md:px-6"
      onScroll={handleChatScroll}
      onWheel={handleChatWheel}
      onPointerDown={handleContentInteraction}
      onKeyDown={handleContentInteraction}
    >
      <Show
        when={activeTab() === 'task'}
        fallback={
          <Show when={props.places.key()} keyed>{_key =>
            <div ref={setResearchElement}>
              <ResearchSessionPanel
                tab={activeTab() as ResearchSessionTab}
                researchId={researchId()} reading={props.places.reading()}
                followUp={props.places.followUp()} onFollowUp={props.places.openFollowUp}
                workspaceId={researchWorkspace()}
                workflowRuns={props.workflowRuns}
                onNavigateTab={props.onResearchTabChange}
              />
            </div>
          }</Show>
        }
      >
      <Show
        when={sessionStore.messages().length > 0 || sessionStore.questionRequest() || sessionStore.questionHistory().some(item => item.session_id === sessionStore.currentSessionId())}
        fallback={
          <section class="studio-welcome" aria-labelledby="studio-welcome-title">
            <BenchThreadMark size={36}/>
            <h2 id="studio-welcome-title">今天想做什么？</h2>
            <p>{sessionStore.currentSessionId() ? '在下方输入想法，或拖入文件开始。' : '选择工作区，开始一个新任务。'}</p>
            <div class="welcome-actions">
              <button type="button" onClick={() => {
                if (props.onStartConversation) props.onStartConversation();
                else sessionStore.setStatus('在下方输入需求，按回车发送。');
              }}>
                <StudioGlyph name="compose" size={16}/>开启新对话
              </button>
              <button type="button" onClick={() => {
                if (props.onInitializeWorkspace) props.onInitializeWorkspace();
                else sessionStore.setStatus('可以先在左侧创建会话并选择工作目录。');
              }}>
                <StudioGlyph name="assets" size={16}/>选择工作区
              </button>
            </div>
            <small>
              <Show when={(sessionStore.currentSession()?.metadata?.harness?.runtime_id || 'tcode-native') === 'tcode-native'}>
                <span>{agentDisplayLabel(sessionStore.selectedAgentName())}</span>
              </Show>
              <Show when={props.workspaceLabel}>{name =>
                <span title={name()}><StudioGlyph name="assets" size={13}/>{name()}</span>
              }</Show>
            </small>
          </section>
        }
      >
        <div ref={setMessageListElement} class="main-chat-transcript mx-auto flex w-full max-w-6xl flex-col gap-4 py-2">
          <For each={turnRows.keys()}>
            {(key,index) => {
              const turn = turnRows.row(key);
              if (!turn) return null;
              return <MainChatTurn turn={turn()} previous={presentedTurns()[index()-1]} latestAssistantMessageId={latestAssistantMessageId()}
                receipts={anchors()} expandedReceipts={expandedReceipts()} directoryViews={directoryViews()}
                sideChats={props.sideChats} openSideChat={props.openSideChat}/>;
            }}
          </For>
          <InteractionPanel mode="questions" />
        </div>
      </Show>

      <Show when={userScrolledUp() && (sessionStore.questionRequest() || (!sessionStore.isRunning() && presentedTurns().length > 0))}>
        <div class="chat-latest-reply pointer-events-none sticky bottom-0 z-10 flex justify-center py-3">
          <div class="pointer-events-auto">
            <Show when={sessionStore.questionRequest()} fallback={<JumpToLatestButton />}>
              <button type="button" class="rounded-full border border-[#f1a02b]/30 bg-[#211a0f] px-4 py-2 text-xs text-[#ffe1b3]" onClick={jumpToLatest}>
                有问题等待回答 · 查看
              </button>
            </Show>
          </div>
        </div>
      </Show>
      <Show when={(sessionStore.isRunning() || contextPhase()) && !sessionStore.questionRequest() && !sessionStore.permissionRequest()}>
        <div class="chat-running-dock sticky bottom-0 z-10 pb-3 pt-4" ref={element => {
          onMount(() => {
            const body = element.closest<HTMLElement>('.studio-chat-body');
            if (!body) return;
            const observer = new ResizeObserver(() => {
              body.style.setProperty('--chat-running-dock-height', `${element.offsetHeight}px`);
              scheduleScrollAfterContentResize();
            });
            observer.observe(element);
            onCleanup(() => {
              observer.disconnect();
              body.style.removeProperty('--chat-running-dock-height');
              scheduleScrollAfterContentResize();
            });
          });
        }}>
          <div class="chat-running-card mx-auto flex max-w-6xl gap-3 rounded-2xl border border-[#38b46a]/28 bg-[#102017]/92 px-4 py-3 shadow-[0_18px_40px_rgba(0,0,0,0.26)] backdrop-blur">
            <Show when={contextPhase()} fallback={<>
            <div class="flex h-10 w-10 flex-shrink-0 items-center justify-center rounded-xl bg-[#38b46a]/14">
              <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor" class="h-5 w-5 text-[#7ee787]">
                <path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm-2 15l-5-5 1.41-1.41L10 14.17l7.59-7.59L19 8l-9 9z"/>
              </svg>
            </div>
            <div class="min-w-0 flex-1">
              <div class="flex flex-wrap items-center gap-2">
                <span class="text-[11px] font-semibold uppercase tracking-[0.18em] text-[#9ee6bb]">编排器运行中</span>
                <Show when={sessionStore.runningTool()}>
                  {(running) => (
                    <div class="inline-flex items-center gap-2 rounded-full border border-[#38bdf8]/28 bg-[#38bdf8]/12 px-2 py-1 text-[11px] font-semibold text-[#8ed5ff]">
                      <span class="inline-block h-1.5 w-1.5 rounded-full bg-current" />
                      {toolDisplayLabel(running().tool_name, running().tool_args)}
                    </div>
                  )}
                </Show>
                <Show when={userScrolledUp()}>
                  <div class="ml-auto"><JumpToLatestButton /></div>
                </Show>
              </div>
              <div class="mt-1 text-sm text-[#d8f3df] typing-cursor">
                {sessionStore.status() || '思考中...'}
              </div>
            </div>
            </>}>{phase => <>
              <ContextProgress phase={phase()} />
              <Show when={userScrolledUp()}><div class="ml-auto"><JumpToLatestButton /></div></Show>
            </>}</Show>
          </div>
        </div>
      </Show>
      <BrowserLivePanel
        parentSessionId={sessionStore.currentSessionId() || ''}
        running={sessionStore.isRunning()}
        workspaceId={String(
          sessionStore.currentSession()?.workspace_id
          || sessionStore.currentSession()?.workdir_name
          || ''
        )}
      />
      </Show>
    </div>
  );
}
