import { For, Show, createMemo } from 'solid-js';
import { sessionStore, type Message } from '../stores/session';
import { presentChatTurns } from '../utils/chatPresentation';
import { createChatTurnRows } from '../utils/chatTurnRows';
import type { SideChatActions } from '../utils/sideChat';
import { MainChatTurn } from './ChatView';
import { createDirectoryViews } from './ArtifactDirectoryCard';

export default function SideChatTranscript(props: {
  messages: Message[];
  running: boolean;
  sessionId: string;
  parentId: string;
  actions?: SideChatActions;
}) {
  const receipt = (id: string) => {
    const status = sessionStore.getSessionRuntimeState(props.parentId).guidanceStatuses?.[id];
    if (status === 'applied' || (sessionStore.currentSessionId() === props.parentId &&
        sessionStore.messages().some(m => m.metadata?.guidance?.id === id && m.metadata.guidance.applied_safe_point))) {
      return '主线程已在本轮接入';
    }
    if (status === 'failed' || status === 'cancelled' || status === 'superseded') return '本轮未接入';
    return status ? '等待主线程接入' : '已发送，接入状态待确认';
  };
  const turns = createMemo(() => presentChatTurns(props.messages, props.running));
  const rows = createChatTurnRows(turns);
  const directoryViews = createDirectoryViews();
  const latestAssistantId = createMemo(() => {
    for (let index = props.messages.length - 1; index >= 0; index--) {
      if (props.messages[index].role === 'assistant') return props.messages[index].id;
    }
    return '';
  });
  return <For each={rows.keys()}>{key => {
    const turn = rows.row(key);
    if (!turn) return null;
    return <>
      <MainChatTurn turn={turn()} latestAssistantMessageId={latestAssistantId()}
        directoryViews={directoryViews} sideSessionId={props.sessionId} side={props.actions}/>
      <Show when={turn().result?.metadata?.side_chat_relay?.guidance_id}>{id =>
        <small class="side-relay-status" role="status">{receipt(id())}</small>
      }</Show>
    </>;
  }}</For>;
}
