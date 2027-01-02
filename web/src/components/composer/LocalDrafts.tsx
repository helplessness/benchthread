import { For, Show, createEffect, createSignal, on, onCleanup } from 'solid-js';
import './LocalDrafts.css';
import { DesktopEditor } from '../../stores/desktopDraft';
import { confirmAction } from '../FeedbackDialog';
import { readDesktopDraft } from './findingDraft';

function draftPreview(editor: DesktopEditor, raw = '') {
  if (editor.id || !editor.session) return raw;
  const { text, file } = readDesktopDraft(raw, editor.workspace, editor.session);
  return file ? [text, file.name, file.selectionSummary].filter(Boolean).join('\n') : text;
}

export function SaveState(props: { editor: DesktopEditor }) {
  const editor = props.editor;
  return <>
    <span data-draft-status role="status">{editor.status()}</span>
    <Show when={editor.notice()} fallback={
      <Show when={/未保存|待核实/.test(editor.status())}>
        <button type="button" onClick={() => void editor.retry()}>重试保存</button>
      </Show>
    }>
      <details><summary>{editor.notice()}</summary>
        <p class="whitespace-pre-wrap break-words">{draftPreview(editor, editor.snapshot()?.text)}</p>
        <button type="button" onClick={async () => {
          if (await confirmAction('用已保存的本机文字替换当前编辑？')) editor.useSaved();
        }}>换回已保存的文字</button>
      </details>
    </Show>
  </>;
}

export function PendingDrafts(props: { editor: DesktopEditor; hidden?: string[] }) {
  const editor = props.editor;
  const [hint, setHint] = createSignal('');
  return <>
    <For each={editor.snapshot()?.pending.filter(p => !props.hidden?.includes(p.request_id))}>{item =>
      <details class="my-1 rounded-lg border p-2" style={{ 'border-color': 'var(--tcode-border)' }}>
        <summary class="cursor-pointer">发送待核实 · 仅保留原文，不会自动重发</summary>
        <p class="my-2 max-h-24 overflow-auto whitespace-pre-wrap break-words">{draftPreview(editor, item.text) || '仅附件或引用，需重新选择'}</p>
        <div class="flex gap-3">
          <button type="button" onClick={async () => setHint(await editor.settle(item) ? '' : '尚未查到受理记录，请核对会话历史。')}>核对历史</button>
          <button type="button" onClick={async () => {
            if (await confirmAction('放弃这份待核实的原稿？已发送的消息与任务不受影响。')
                && !await editor.settle(item, 'discard')) setHint('无法确认放弃，已保留原稿。');
          }}>放弃原稿</button>
          <span role="status">{hint()}</span>
        </div>
      </details>
    }</For>
  </>;
}


export function DraftBoxButton(props: {
  id: string; open: boolean; count: number; toggle: () => void;
}) {
  return <button type="button" class="draft-box-trigger" aria-expanded={props.open}
    aria-controls={props.id} title={props.open ? '收起草稿箱' : '草稿箱'}
    aria-label={props.count ? '草稿箱，' + props.count + ' 份草稿' : '草稿箱'} onClick={props.toggle}>
    <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor"
      stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
      <path d="M6 5h12M8 2h8M5 8h14l3 7v5a1 1 0 0 1-1 1H3a1 1 0 0 1-1-1v-5z"/>
      <path d="M2 15h6l2 3h4l2-3h6"/>
    </svg>
    <span>草稿箱</span>
    <Show when={props.count > 0}><b>{props.count}</b></Show>
  </button>;
}

export default function LocalDrafts(props: {
  editor: DesktopEditor; append: (text: string) => void; hidden: string[];
  id: string; open: boolean; close: () => void; count: (n: number) => void;
}) {
  const editor = props.editor;
  const [note, setNote] = createSignal<DesktopEditor>();
  const [text, setText] = createSignal('');
  const [switching, setSwitching] = createSignal(false);
  const ids = () => note()?.snapshot()?.drafts ?? editor.snapshot()?.drafts ?? [];
  let field: HTMLTextAreaElement | undefined;
  let disposed = false;
  const switchTo = async (id = '') => {
    if (switching()) return;
    const old = note();
    if (old) {
      setSwitching(true);
      try { await old.flush(); } catch { return; } finally { setSwitching(false); }
      if (disposed || old !== note()) return;
      old.dispose();
    }
    setText('');
    setNote(new DesktopEditor(editor.workspace, '', setText, id));
    queueMicrotask(() => field?.focus());
  };
  createEffect(() => props.count(ids().length));
  createEffect(on(() => props.open, open => {
    if (open && !note()) void switchTo(ids()[0]);
    if (!open && note()) void note()!.flush().catch(() => {});
  }));
  onCleanup(() => {
    disposed = true;
    const old = note();
    if (old) void old.flush().catch(() => {}).finally(() => old.dispose());
  });
  return <div data-local-drafts class="text-xs" style={{ color: 'var(--tcode-text-muted)' }}>
    <PendingDrafts editor={editor} hidden={props.hidden}/>
    <Show when={!props.open || editor.notice() || /未保存|待核实/.test(editor.status())}>
      <div class="flex flex-wrap items-center justify-end gap-2"><SaveState editor={editor}/></div>
    </Show>
    <section id={props.id} class="draft-box" aria-label="草稿箱" hidden={!props.open}
      onKeyDown={event => {
        if (event.key === 'Escape' && !event.isComposing) { event.stopPropagation(); props.close(); }
      }}>
      <Show when={note()} keyed>{active => <>
        <div class="draft-box-row">
          <Show when={ids().length}>
            <select aria-label="选择草稿" disabled={switching()} value={active.snapshot()?.draft_id ?? ''}
              onChange={e => { const id = e.currentTarget.value; e.currentTarget.value = active.snapshot()?.draft_id ?? ''; void switchTo(id); }}>
              <Show when={!ids().includes(active.snapshot()?.draft_id ?? '')}>
                <option value={active.snapshot()?.draft_id ?? ''} disabled>新草稿</option>
              </Show>
              <For each={ids()}>{(id, i) => <option value={id}
                selected={active.snapshot()?.draft_id === id}>草稿 {ids().length - i()}</option>}</For>
            </select>
          </Show>
          <button type="button" disabled={switching()} onClick={() => void switchTo()}>＋ 新建</button>
          <div class="draft-box-state"><SaveState editor={active}/></div>
          <button type="button" aria-label="收起草稿箱" onClick={props.close}>收起</button>
        </div>
        <textarea ref={field} rows="3" aria-label="草稿正文" value={text()} disabled={switching()}
          placeholder="写下想法，自动保存到本机当前项目"
          onInput={event => { setText(event.currentTarget.value); active.edit(text()); }}/>
        <div class="draft-box-row">
          <span>仅本机 · 自动保存</span>
          <button type="button" disabled={!text() || switching()} onClick={() => {
            props.append(text()); props.close();
          }}>复制到输入框</button>
        </div>
      </>}</Show>
    </section>
  </div>;
}
