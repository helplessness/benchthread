import { For, Show, createMemo } from 'solid-js';
import DOMPurify from 'dompurify';
import { MainProcessGroup } from '../components/ChatView';
import MessageItem from '../components/MessageItem';
import type { TurnModelCall } from '../api/sessions';
import { presentChatTurns, type PresentedChatTurn } from '../utils/chatPresentation';
import type { Message } from '../stores/session';
import { request, target, type SiteMessage, type Workbench } from './workbench';
import { siteMarkup } from './siteMarkdown';

const allowed = ['p','br','strong','em','del','h1','h2','h3','h4','h5','h6','ul','ol','li','hr',
  'table','thead','tbody','th','td','tr','blockquote','code','pre'];
function stationText(text: string) {
  const clean = DOMPurify.sanitize(siteMarkup(text), {
    ALLOWED_TAGS: allowed, ALLOWED_ATTR: [], ALLOW_DATA_ATTR: false, ALLOW_ARIA_ATTR: false,
  });
  return <div class="markdown-content wb-markdown text-sm" dir="auto" innerHTML={clean}/>;
}

// Keep remote ids out of selectors used by the hidden local session. All
// commands are resolved via the current binding, never the local session store.
export function stationTurns(messages: SiteMessage[], running: boolean) {
  return presentChatTurns(messages.map(m => ({ id: 'station:' + m.id, content: m.text,
    role: m.role, created_at: m.created_at })), running);
}

export default function StationTranscript(props: {
  hub: Workbench; turns: PresentedChatTurn[]; messages: SiteMessage[]; side?: boolean;
}) {
  const h = props.hub;
  const items = createMemo(() => new Map(props.turns.map(t => [t.key, t])));
  const read = async (id: string, signal: AbortSignal) => {
    const v = h.view();
    if (props.side || !v || !h.isView(v) || h.reconnecting() || signal.aborted) throw Error();
    const data = await request<{ calls: TurnModelCall[] }>(v.site,
      { action: 'calls', ...target(v.detail), message_id: id.slice('station:'.length) });
    if (!h.isView(v) || signal.aborted) throw Error();
    return data.calls;
  };
  const truncated = createMemo(() => new Set(props.messages.filter(m => m.truncated).map(m => 'station:' + m.id)));
  function row(message: Message, running: boolean) {
    return <div class={'main-chat-row main-chat-row--' + (message.role === 'user' ? 'user' : 'agent')}>
      <MessageItem message={message} allowSessionActions={false} renderText={stationText}
        latestAssistantMessageId="" running={running}/>
      <Show when={truncated().has(message.id)}><small>消息较长，请在本站查看全文。</small></Show>
    </div>;
  }
  return <div class="main-chat-transcript mx-auto flex w-full max-w-6xl flex-col gap-4 py-2">
    <For each={[...items().keys()]}>{key => {
      const turn = createMemo<PresentedChatTurn>(prev => items().get(key) || prev, items().get(key)!);
      return <div class="flex flex-col gap-4" data-station-message={turn().user?.id || turn().result?.id}>
        <Show when={turn().user} keyed>{m => row(m, false)}</Show>
        <Show when={turn().user && !props.side}>
          <div class="main-chat-row main-chat-row--agent main-chat-row--process">
            <MainProcessGroup messages={[]} running={turn().running} preferenceId={key}
              modelMessageId={turn().user?.id} readCalls={read} allowSessionActions={false}/>
          </div>
        </Show>
        <For each={turn().processMessages}>{m => row(m, turn().running)}</For>
        <Show when={turn().result} keyed>{m => row(m, false)}</Show>
      </div>;
    }}</For>
  </div>;
}
