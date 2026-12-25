import { createEffect, createMemo, createSignal, For, Show } from 'solid-js';
import type { DeletedWorkdirItem, WorkdirItem } from '../api/workdirs';
import { batchActions, batchCandidates, runWorkspaceBatch, type BatchAction, type BatchItem } from '../utils/workspaceBatch';
import FeedbackDialog from './FeedbackDialog';
import { namedSite } from '../siteSession';

const hints = {
  trash: '将停止运行中的任务并移除沙盒容器。文件和会话历史保留，可从回收站恢复。',
  restore: '恢复所选工作区及保留的文件和会话历史，不会自动重启任务。',
  purge: '永久清除所选工作区的托管文件、记忆、会话历史和关联任务，无法恢复。',
  cleanup: '只清理已永久删除工作区的残留文件，无法恢复。不会处理可恢复的工作区。',
};

export default function WorkspaceBatchDialog(props: {
  active: WorkdirItem[];
  deleted: DeletedWorkdirItem[];
  onClose: () => void;
  onRefresh: () => Promise<void>;
}) {
  const [action, setAction] = createSignal<BatchAction>('trash');
  const [query, setQuery] = createSignal('');
  const [selected, setSelected] = createSignal(new Set<string>());
  const [review, setReview] = createSignal<BatchItem[]>([]);
  const [typed, setTyped] = createSignal('');
  const [busy, setBusy] = createSignal(false);
  const [progress, setProgress] = createSignal(0);
  const [result, setResult] = createSignal<Awaited<ReturnType<typeof runWorkspaceBatch>>>();
  const [refreshFailed, setRefreshFailed] = createSignal(false);
  // Named sites support moving to trash and restoring. Purge remains local.
  const actions: BatchAction[] = namedSite ? ['trash', 'restore'] : Object.keys(batchActions) as BatchAction[];
  const options = createMemo(() => actions.map(key => ({
    key, items: batchCandidates(key, props.active, namedSite ? props.deleted.filter(d => d.status === 'deleted') : props.deleted),
  })));
  const rows = createMemo(() => {
    const term = query().trim().toLowerCase();
    return options().find(o => o.key === action())!.items.filter(item => item.label.toLowerCase().includes(term));
  });
  const chosen = createMemo(() => rows().filter(item => selected().has(item.id)));
  const irreversible = () => action() === 'purge' || action() === 'cleanup';
  const confirmation = () => batchActions[action()] + ' ' + review().length;
  const canSubmit = () => !busy() && review().length > 0 && (!irreversible() || typed() === confirmation());
  const resetFilter = (value: string) => {
    setQuery(value);
    setSelected(new Set<string>());
  };
  const submit = async () => {
    if (!canSubmit()) return;
    setBusy(true);
    setProgress(0);
    try {
      const outcome = await runWorkspaceBatch(action(), review(), count => setProgress(count));
      try { await props.onRefresh(); } catch { setRefreshFailed(true); }
      setResult(outcome);
      setReview([]);
    } finally {
      setBusy(false);
    }
  };

  return <FeedbackDialog title={result() ? '批量处理结果' : review().length ? '确认' + batchActions[action()] : '批量管理工作区'}
    eyebrow="工作区管理" closeButton busy={busy()} onClose={() => !busy() && props.onClose()}
    tone={result() ? (result()!.errors.length || result()!.pending.length || refreshFailed() ? 'warning' : 'success')
      : irreversible() ? 'danger' : 'info'}>
    <Show when={!result()}>
      <Show when={!review().length}>
        <div class="mb-3 flex flex-wrap items-center gap-2">
          <select aria-label="批量操作" class="min-h-11 rounded-lg border border-[var(--tcode-border)] bg-[var(--tcode-surface)] px-2 text-sm"
            onChange={e => { setAction(e.currentTarget.value as BatchAction); resetFilter(''); }}>
            <For each={options()}>{option =>
              <option value={option.key} selected={option.key === action()}>{batchActions[option.key]}（{option.items.length}）</option>
            }</For>
          </select>
          <div class="min-w-32 flex-1">
            <input type="search" aria-label="搜索工作区" placeholder="搜索工作区" value={query()}
              onInput={e => resetFilter(e.currentTarget.value)} />
          </div>
        </div>
        <label class="flex min-h-11 cursor-pointer items-center gap-3 px-3 text-sm">
          <input type="checkbox" disabled={!rows().length} checked={!!rows().length && chosen().length === rows().length}
            ref={el => createEffect(() => { el.indeterminate = chosen().length > 0 && chosen().length < rows().length; })}
            onChange={e => setSelected(new Set(e.currentTarget.checked ? rows().map(item => item.id) : []))} />
          全选当前结果
          <span class="ml-auto text-[var(--tcode-text-muted)]" aria-live="polite">已选 {chosen().length} / {rows().length}</span>
        </label>
        <div class="max-h-[35dvh] overflow-auto rounded-xl border border-[var(--tcode-border)]">
          <For each={rows()} fallback={<div class="p-5 text-center text-sm">没有符合条件的工作区</div>}>
            {item => <label class="flex min-h-11 cursor-pointer items-center gap-3 border-b border-[var(--tcode-border)] px-3 py-2 last:border-0 hover:bg-[var(--tcode-surface-soft)] has-checked:bg-[var(--tcode-surface-soft)]">
              <input type="checkbox" checked={selected().has(item.id)} onChange={e => {
                const next = new Set(selected());
                if (e.currentTarget.checked) next.add(item.id);
                else next.delete(item.id);
                setSelected(next);
              }}/>
              <span class="break-all">{item.label}</span>
            </label>}
          </For>
        </div>
      </Show>
      <Show when={review().length}>
        <div class="max-h-[30dvh] overflow-auto rounded-xl bg-[var(--tcode-surface-soft)] p-3">
          <For each={review()}>{item => <div class="break-all py-1">{item.label}</div>}</For>
        </div>
      </Show>
      <div class="my-3 text-sm leading-6">{namedSite && action() === 'trash' ? '文件和会话会保留。运行中或已锁定的工作区不能删除。' : hints[action()]}</div>
      <Show when={review().length && irreversible()}>
        <label class="grid gap-2 text-sm"><span>输入「<strong>{confirmation()}</strong>」以确认</span>
          <input autocomplete="off" aria-label="批量操作确认" disabled={busy()} value={typed()} onInput={e => setTyped(e.currentTarget.value)} />
        </label>
      </Show>
      <footer class="feedback-dialog-actions">
        <Show when={review().length} fallback={<>
          <button type="button" onClick={props.onClose}>取消</button>
          <button type="button" class="feedback-primary" disabled={!chosen().length} onClick={() => { setTyped(''); setReview(chosen()); }}>下一步</button>
        </>}>
          <button type="button" disabled={busy()} onClick={() => setReview([])}>返回</button>
          <button type="button" class="feedback-primary" disabled={!canSubmit()} onClick={submit} aria-live="polite">
            {busy() ? '处理中 ' + progress() + ' / ' + review().length : '确认' + batchActions[action()] + '（' + review().length + '）'}
          </button>
        </Show>
      </footer>
    </Show>
    <Show when={result()}>{outcome => <>
      <div role="status">{batchActions[action()]}：已完成 {outcome().completed} 个，后台处理中 {outcome().pending.length} 个，未确认完成 {outcome().errors.length} 个。</div>
      <div class="max-h-[35dvh] overflow-auto break-all text-sm">
        <For each={outcome().errors}>{message => <div class="mt-2">{message}</div>}</For>
        <For each={outcome().pending}>{name => <div class="mt-2">{name}：稍后重新打开回收站查看。</div>}</For>
      </div>
      <Show when={refreshFailed()}><div role="alert">列表刷新失败，请重新打开工作区管理核对，勿重复提交。</div></Show>
      <footer class="feedback-dialog-actions"><button type="button" class="feedback-primary" onClick={props.onClose}>完成</button></footer>
    </>}</Show>
  </FeedbackDialog>;
}
