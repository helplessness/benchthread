import { For, Show, createSignal, onCleanup } from 'solid-js';
import { DesktopEditor } from '../../stores/desktopDraft';
import { confirmAction } from '../FeedbackDialog';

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
        <p class="whitespace-pre-wrap break-words">{editor.snapshot()?.text}</p>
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
        <p class="my-2 max-h-24 overflow-auto whitespace-pre-wrap break-words">{item.text || '仅附件或引用，需重新选择'}</p>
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

export default function LocalDrafts(props: {
  editor: DesktopEditor; append: (text: string) => void; hidden: string[];
}) {
  const editor = props.editor;
  const [note, setNote] = createSignal<DesktopEditor>();
  const [text, setText] = createSignal('');
  const switchTo = async (id = '') => {
    const old = note();
    if (old) {
      try { await old.flush(); } catch { return; }
      if (old !== note()) return;
      old.dispose();
    }
    setText('');
    setNote(new DesktopEditor(editor.workspace, '', setText, id));
  };
  onCleanup(() => {
    const old = note();
    if (old) void old.flush().catch(() => {}).finally(() => old.dispose());
  });
  const ids = () => note()?.snapshot()?.drafts ?? editor.snapshot()?.drafts ?? [];
  return <div data-local-drafts class="mx-auto max-w-6xl text-xs" style={{ color: 'var(--tcode-text-muted)' }}>
    <PendingDrafts editor={editor} hidden={props.hidden}/>
    <div class="flex flex-wrap items-center justify-end gap-2">
      <SaveState editor={editor}/>
      <details class="group min-w-0 open:w-full" onToggle={event => {
        if (event.currentTarget.open && !note()) void switchTo();
      }}>
        <summary class="cursor-pointer text-right">项目草稿{ids().length ? ' · ' + ids().length : ''}</summary>
        <Show when={note()} keyed>{active => <div class="my-2 grid gap-2">
          <div class="flex flex-wrap items-center gap-3">
            <button type="button" onClick={() => void switchTo()}>新建文字稿</button>
            <For each={ids()}>{id =>
              <button type="button" aria-pressed={active.snapshot()?.draft_id === id}
                class="aria-pressed:underline" onClick={() => void switchTo(id)}>稿件 {id.slice(0, 6)}</button>
            }</For>
            <SaveState editor={active}/>
          </div>
          <textarea rows="3" aria-label="本机项目文字稿" value={text()}
            class="w-full resize-y rounded-lg border bg-transparent p-2" style={{ 'border-color':'var(--tcode-border)', color:'var(--tcode-text)' }}
            placeholder="仅保存文字，不创建会话或上传附件"
            onInput={event => { setText(event.currentTarget.value); active.edit(text()); }}/>
          <button type="button" disabled={!text()} onClick={() => props.append(text())}>复制到当前输入框</button>
        </div>}</Show>
      </details>
    </div>
  </div>;
}
