import { For, Show, createMemo } from 'solid-js';
import type { Message } from '../stores/session';
import { presentChatTurns } from '../utils/chatPresentation';
import { MainProcessGroup } from './ChatView';
import MessageItem from './MessageItem';

export default function SideChatTranscript(props: {
  messages: Message[];
  running: boolean;
  sessionId: string;
}) {
  const turns = createMemo(() => presentChatTurns(props.messages, props.running));
  const latestAssistantId = createMemo(() => {
    for (let index = props.messages.length - 1; index >= 0; index--) {
      if (props.messages[index].role === 'assistant') return props.messages[index].id;
    }
    return '';
  });
  return <For each={turns()}>{turn => (
    <div class="flex min-w-0 flex-col gap-4">
      <Show when={turn.user}>{message => <div class="main-chat-row main-chat-row--user" aria-label="用户问题">
        <MessageItem message={message()} latestAssistantMessageId={latestAssistantId()} allowSessionActions={false} running={props.running} />
      </div>}</Show>
      <Show when={turn.processMessages.length > 0}>
        <div class="main-chat-row main-chat-row--agent main-chat-row--process">
          <MainProcessGroup messages={turn.processMessages} running={turn.running}
            hasFinalResult={Boolean(turn.result)}
            preferenceId={`side:${props.sessionId}:${turn.key}`}
            defaultToolsCollapsed={true} includeOrphanOutputs={true}
            allowSessionActions={false}/>
        </div>
      </Show>
      <Show when={turn.result}>{message => <div class="main-chat-row main-chat-row--agent" aria-label="Agent 回复">
        <MessageItem message={message()} latestAssistantMessageId={latestAssistantId()} allowSessionActions={false} running={props.running} />
      </div>}</Show>
    </div>
  )}</For>;
}
