import { createSignal, For, Show } from 'solid-js';
import type { Note, Target } from './turnReceipts';
import './TurnReview.css';

/** Share the per-target editor between turn receipts and an explicit finding review. */
export function createReviewNotes() {
  const [notes, setNotes] = createSignal<Note[]>([]);
  const [target, setTarget] = createSignal<Target>();
  const [text, setText] = createSignal('');
  let editor: HTMLTextAreaElement | undefined;
  const annotate = (next: Target) => {
    if (text().trim() && target()) saveNote();
    setTarget(next);
    queueMicrotask(() => {
      editor?.scrollIntoView({ block: 'nearest' });
      editor?.focus();
    });
  };
  const saveNote = () => {
    const item = target();
    if (!item || !text().trim()) return;
    setNotes((old) => [...old, { target: item, text: text().trim() }]);
    setTarget(undefined);
    setText('');
  };
  const Editor = (props: { send: () => void; disabled?: boolean }) => (
    <>
      <For each={notes()}>
        {(note, i) => (
          <div class="tr-row">
            <small>{i() + 1}</small>
            <div>
              {note.target.title} · {note.text}
            </div>
            <button onClick={() => setNotes((old) => old.filter((n) => n !== note))}>移除</button>
          </div>
        )}
      </For>
      <Show when={target()}>
        {(item) => (
          <div class="tr-note">
            <label>
              {item().title}
              <textarea
                ref={editor}
                rows={3}
                placeholder="写下批注"
                maxLength={2000}
                value={text()}
                onInput={(e) => setText(e.currentTarget.value)}
              />
            </label>
            <button onClick={saveNote} disabled={!text().trim()}>
              添加批注
            </button>
            <button
              onClick={() => {
                setText('');
                setTarget(undefined);
              }}
            >
              取消
            </button>
          </div>
        )}
      </Show>
      <Show when={notes().length || text().trim()}>
        <button class="feedback-primary" disabled={props.disabled} onClick={props.send}>
          汇总到输入框，核对后发送
        </button>
      </Show>
    </>
  );
  return { notes, text, saveNote, annotate, Editor };
}
