import { createSignal, For, Show } from 'solid-js';
import { changeChatQueue, type ChatGuidanceQueueItem as Item } from '../../api/chat';
import FeedbackDialog, { confirmAction } from '../FeedbackDialog';
import { sessionStore } from '../../stores/session';

export default function QueueEditor(props: {
  session: string;
  items: Item[];
  turn: string;
  close: () => void;
  refresh: () => Promise<unknown>;
  cancel: (id: string) => Promise<void>;
}) {
  const [editing, setEditing] = createSignal<Item>();
  const [text, setText] = createSignal('');
  const [busy, setBusy] = createSignal(false);
  const [notice, setNotice] = createSignal('');
  const latest = () => props.items.find((item) => item.id === editing()?.id && item.editable);
  const stale = () => !!editing() && (!latest() || latest()?.version !== editing()?.version);
  const paused = (item: Item) => item.deferred_reason === 'user_paused';
  const selectable = (held: boolean) => props.items.filter((i) => i.editable && paused(i) === held);
  async function change(action: 'edit' | 'pause' | 'resume' | 'steer', items: Item[]) {
    if (busy() || !items.length || props.session !== sessionStore.currentSessionId()) return;
    setBusy(true);
    setNotice('');
    try {
      await changeChatQueue(
        props.session,
        action,
        items,
        action === 'edit' ? text() : action === 'steer' ? items[0].message : undefined,
        action === 'steer' ? props.turn : undefined
      );
      setEditing(undefined);
      setNotice(
        {
          edit: '修改已保存，排队顺序不变',
          pause: '已暂停所选消息，新消息仍可发送',
          resume: '已恢复排队',
          steer: '已提交到当前轮',
        }[action]
      );
    } catch (e) {
      setNotice(e instanceof Error ? e.message : '修改失败');
    } finally {
      if (props.session === sessionStore.currentSessionId()) await props.refresh();
      setBusy(false);
    }
  }
  async function close() {
    if (busy()) return;
    if (editing() && text() !== editing()?.message && !(await confirmAction('放弃还没有保存的队列修改？')))
      return;
    props.close();
  }
  return (
    <FeedbackDialog
      title="消息队列"
      eyebrow="暂停只影响已选消息，当前任务继续运行"
      closeButton
      busy={busy()}
      onClose={() => void close()}
    >
      <div class="grid gap-3">
        <div class="flex flex-wrap gap-2">
          <For each={[false, true]}>
            {(held) => (
              <Show when={selectable(held).length}>
                <button
                  class="btn btn-sm"
                  disabled={busy() || !!editing()}
                  onClick={() => void change(held ? 'resume' : 'pause', selectable(held))}
                >
                  {held ? '恢复' : '暂停'} {selectable(held).length} 条排队消息
                </button>
              </Show>
            )}
          </For>
        </div>
        <Show when={editing()}>
          {(item) => (
            <div class="grid gap-2">
              <textarea
                autofocus
                aria-label="编辑排队消息"
                rows={5}
                class="rounded-lg border p-2 bg-transparent"
                value={text()}
                onInput={(e) => setText(e.currentTarget.value)}
              />
              <Show when={stale() && !busy()}>
                <div role="alert" class="text-sm grid gap-2">
                  <Show when={latest()} fallback={<span>这条消息已无法修改，可先复制上方草稿。</span>}>
                    {(updated) => (
                      <>
                        <span>这条消息有更新，请核对最新内容。上方保留了你的草稿。</span>
                        <blockquote class="whitespace-pre-wrap max-h-32 overflow-auto [overflow-wrap:anywhere]">
                          {updated().message}
                        </blockquote>
                        <button
                          class="btn btn-sm"
                          onClick={() => {
                            setEditing(updated());
                            setNotice('已对照最新版本，保存前仍可修改草稿');
                          }}
                        >
                          保留草稿，基于最新版本编辑
                        </button>
                      </>
                    )}
                  </Show>
                </div>
              </Show>
              <div class="flex gap-2">
                <button
                  class="btn btn-sm"
                  disabled={busy() || stale() || !text().trim()}
                  onClick={() => void change('edit', [item()])}
                >
                  保存修改
                </button>
                <button
                  class="btn btn-sm"
                  disabled={busy()}
                  onClick={() => {
                    setEditing(undefined);
                    setNotice('');
                  }}
                >
                  放弃修改
                </button>
              </div>
            </div>
          )}
        </Show>
        <div role="status" class="text-sm">
          {notice()}
        </div>
        <div class="max-h-[42vh] overflow-y-auto">
          <For each={props.items} fallback={<p>暂无待发送消息</p>}>
            {(item) => (
              <article class="grid gap-2 border-t border-[var(--tcode-border)] py-3">
                <small>
                  {paused(item)
                    ? '已暂停'
                    : item.mode === 'steer'
                      ? '当前指导'
                      : item.status === 'pending'
                        ? '等待下一轮'
                        : '正在接入'}
                </small>
                <p class="whitespace-pre-wrap [overflow-wrap:anywhere]">{item.message}</p>
                <Show when={!editing()}>
                  <div class="flex flex-wrap gap-2">
                    <Show when={item.editable}>
                      <button
                        class="btn btn-sm"
                        disabled={busy()}
                        onClick={() => {
                          setEditing(item);
                          setText(item.message);
                          setNotice('');
                        }}
                      >
                        编辑
                      </button>
                      <button
                        class="btn btn-sm"
                        disabled={busy()}
                        onClick={() => void change(paused(item) ? 'resume' : 'pause', [item])}
                      >
                        {paused(item) ? '恢复' : '暂停'}
                      </button>
                      <Show when={props.turn}>
                        <button
                          class="btn btn-sm"
                          disabled={busy()}
                          onClick={() => void change('steer', [item])}
                        >
                          立即追加到本轮
                        </button>
                      </Show>
                    </Show>
                    <Show when={['pending', 'classifying', 'deferred'].includes(item.status || '')}>
                      <button
                        class="btn btn-sm"
                        disabled={busy()}
                        onClick={async () => {
                          setBusy(true);
                          try {
                            await props.cancel(item.id);
                          } finally {
                            setBusy(false);
                          }
                        }}
                      >
                        取消发送
                      </button>
                    </Show>
                  </div>
                </Show>
              </article>
            )}
          </For>
        </div>
      </div>
    </FeedbackDialog>
  );
}
