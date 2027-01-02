import { createEffect, createSignal, For, on, onCleanup, onMount, Show, untrack } from 'solid-js';
import { BenchThreadMark, StudioGlyph } from '../components/StudioGlyph';
import { preserveRows } from '../utils/preserveRows';
import { continuationLabel, hideTargetId } from '../utils/asyncResultSummary';
import { jobName, jobSummary, status } from './jobPresentation';
import type { PhoneFile, PhoneLink, PhoneMessage, PhoneView } from './connection';
import { PhoneAnswer } from './PhoneMarkdown';

export function PhoneConversation(props: {
  view: PhoneView; visible: boolean; history: (before: string) => Promise<PhoneView>;
  link: PhoneLink; openFile: (item?:PhoneFile)=>void; sent?: number; openTask: (id: string) => void;
}) {
  const [messages, setMessages] = createSignal<PhoneMessage[]>([]);
  const draftAnswer = () => {
    const list = messages();
    const last = list[list.length - 1];
    return last?.role === 'assistant' && last.text === props.view.preview ? '' : props.view.preview;
  };
  const [older, setOlder] = createSignal(false);
  const [loading, setLoading] = createSignal(false);
  const [locating, setLocating] = createSignal(false);
  const [hint, setHint] = createSignal('');
  const [unread, setUnread] = createSignal(false);
  let list!: HTMLDivElement;
  let follow = true, revision = -1, disposed = false;
  let anchor: { id: string; offset: number } | undefined;
  let frame = 0;
  let lookup = 0;
  let width = 0, height = 0;

  const topMessage = () => {
    const top = list.getBoundingClientRect().top;
    for (const el of list.querySelectorAll<HTMLElement>('[data-phone-message]')) {
      const rect = el.getBoundingClientRect();
      if (rect.bottom > top) return { id: el.dataset.phoneMessage!, offset: rect.top - top };
    }
  };
  function position() {
    if (locating() || !props.visible || !list.clientHeight) return;
    // Resizing and rotating can dispatch a scroll before ResizeObserver.
    // Keep the pre-resize reading anchor until the new bounds are applied.
    if (width !== list.clientWidth || height !== list.clientHeight) return;
    follow = list.scrollHeight - list.scrollTop - list.clientHeight < 44;
    if (follow) setUnread(false);
    anchor = follow ? undefined : topMessage();
  }
  function restore() {
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(() => {
      if (locating() || !props.visible || !list.clientHeight) return;
      width = list.clientWidth; height = list.clientHeight;
      if (follow) list.scrollTop = list.scrollHeight;
      else if (anchor) {
        const element = Array.from(list.querySelectorAll<HTMLElement>('[data-phone-message]'))
          .find(el => el.dataset.phoneMessage === anchor!.id);
        if (element) list.scrollTop += element.getBoundingClientRect().top - list.getBoundingClientRect().top - anchor.offset;
      }
      position();
    });
  }
  function latest() {
    lookup++; setLocating(false); anchor = undefined; follow = true;
    setUnread(false); setHint(''); restore();
  }

  // On edit or reconnect, old pages may now contain removed text. Re-read only
  // what we need to restore the visible row, with a bound on background reads.
  async function locate(next: PhoneView, row: string, neighbors: string[]) {
    const id = ++lookup;
    setLocating(true);
    let page = next;
    let fresh = next.messages;
    try {
      for (let n = 0; n < 4 && page.older && fresh.length; n++) {
        page = await props.history(fresh[0].id);
        if (disposed || id !== lookup) return;
        if (page.device !== next.device || page.session !== next.session ||
            page.revision !== next.revision || !page.messages.length) break;
        fresh = [...page.messages, ...fresh];
        if (page.messages.some(msg => msg.id === row)) {
          setMessages(fresh); setOlder(page.older);
          return;
        }
        const near = neighbors.find(key => page.messages.some(msg => msg.id === key));
        if (near && anchor) {
          anchor = { ...anchor, id: near };
          setMessages(fresh); setOlder(page.older);
          setHint('原位置已变化，可重新查看更早的消息。');
          return;
        }
      }
      setHint('原位置已变化，可重新查看更早的消息。');
    } catch {
      if (!disposed && id === lookup) setHint('未能恢复原位置，请重新查看更早的消息。');
    } finally {
      if (!disposed && id === lookup) {
        setLocating(false);
        restore();
      }
    }
  }

  createEffect(() => {
    const next = props.view;
    const previous = untrack(messages);
    if (!follow && previous.length && previous[previous.length - 1]?.id !== next.messages[next.messages.length - 1]?.id) setUnread(true);
    // Earlier pages are held in RAM only, and never across a changed record revision.
    const changed = next.revision !== revision;
    const start = changed ? -1 : previous.findIndex(m => m.id === next.messages[0]?.id);
    const merged = start > 0 ? [...previous.slice(0, start), ...next.messages] : next.messages;
    if (start <= 0) setOlder(next.older);
    setMessages(preserveRows(previous, merged));
    revision = next.revision;
    if (changed) {
      lookup++; setHint(''); setLocating(false);
      if (!follow && anchor && !merged.some(msg => msg.id === anchor?.id)) {
        if (next.older) {
          const i = previous.findIndex(m => m.id === anchor?.id);
          const nearby = [previous[i + 1], previous[i - 1]].filter(Boolean).map(msg => msg.id);
          void locate(next, anchor.id, nearby);
          return;
        }
        setHint('原消息已变化，正在显示最新记录。');
      }
    }
    restore();
  });
  createEffect(() => { if (props.visible) restore(); });
  createEffect(on(() => props.sent, latest, { defer: true }));
  onMount(() => {
    const observer = new ResizeObserver(restore);
    observer.observe(list);
    onCleanup(() => { observer.disconnect(); disposed = true; cancelAnimationFrame(frame); });
  });

  async function earlier() {
    const first = messages()[0];
    if (!first || loading() || locating()) return;
    setLoading(true); setHint('');
    try {
      const page = await props.history(first.id);
      if (disposed) return;
      if (page.revision !== revision || page.device !== props.view.device || page.session !== props.view.session ||
          messages()[0]?.id !== first.id) {
        setHint('会话刚刚更新，请再试一次');
        return;
      }
      anchor = topMessage(); follow = false;
      setMessages([...page.messages, ...messages()]);
      setOlder(page.older);
      restore();
    } catch { if (!disposed) setHint('暂时无法加载更早的消息'); }
    finally { if (!disposed) setLoading(false); }
  }

  return <section class="pm-conversation" hidden={!props.visible} aria-label="会话消息">
    <Show when={locating()}><p class="pm-muted" role="status">正在定位原消息…</p></Show>
    <div class="pm-scroller" ref={list} hidden={locating()} onScroll={position}>
      <Show when={older()}><button class="pm-earlier" disabled={loading()} onClick={earlier}>
        {loading() ? '正在加载…' : '查看更早的消息'}</button></Show>
      <Show when={hint()}><p class="pm-muted" role="status">{hint()}</p></Show>
      <Show when={messages().length} fallback={<p class="pm-empty">此会话还没有可查看的消息。</p>}>
        <For each={messages()}>{msg =>
          <article class="pm-bubble" data-phone-message={msg.id} data-role={msg.role}>
            <div class="pm-byline">
              <Show when={msg.role === 'assistant'}><BenchThreadMark size={19}/></Show>
              <b>{msg.role === 'assistant' ? 'BenchThread' : msg.steer ? '你 · 追加' : msg.queued ? '你 · 排队' : '你'}</b>
              <time>{new Date(msg.time * 1000).toLocaleString('zh-CN', {
                month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit',
              })}</time>
            </div>
            <Show when={!!msg.task && props.view.tasks.find(t => t.identifier === msg.task)}
              fallback={<div class="pm-text">{msg.role === 'user' ? continuationLabel(msg.text, props.view.tasks)
                : <PhoneAnswer link={props.link} openFile={props.openFile} text={msg.text} view={props.view} openTask={props.openTask}/>}</div>}>
              {job => <button type="button" class="pm-card" onClick={() => props.openTask(job().identifier)}>
                <span><b>{jobName(job())}</b><span class="pm-status" data-state={job().status}>{status(job())}</span></span>
                <Show when={jobSummary(job().summary)}>{text => <span class="pm-highlight">{text()}</span>}</Show>
                <span class="pm-next">{job().version ? '查看结果并继续' : '查看任务详情'} <StudioGlyph name="next" size={16}/></span>
              </button>}
            </Show>
            <Show when={msg.stopped}><small class="pm-ended">已停止回复</small></Show>
          </article>
        }</For>
      </Show>
      <Show when={props.view.active}>
        <Show when={draftAnswer()} fallback={<p class="pm-writing" role="status">
          {props.view.approval ? '等待确认' : props.view.paused ? '等待继续' : props.view.step ? '正在使用工具…' : '电脑正在处理…'}</p>}>
          <article class="pm-bubble pm-stream" aria-busy="true">
            <div class="pm-byline"><BenchThreadMark size={19}/><b>BenchThread</b></div>
            <div class="pm-text">{hideTargetId(props.view.preview || '')}</div>
          </article>
        </Show>
      </Show>
    </div>
    <Show when={unread()}><button class="pm-latest" onClick={latest}>新消息 <StudioGlyph name="down" size={16}/></button></Show>
  </section>;
}
