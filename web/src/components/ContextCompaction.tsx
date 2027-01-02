import { For, Show, createEffect, createSignal, createUniqueId, onCleanup } from 'solid-js';
import { Portal } from 'solid-js/web';
import { contextThresholdHint, usagePercent, type ContextPhase, type ContextReceipt, type ContextUsage } from '../utils/contextCompaction';
import './ContextCompaction.css';

const number = (n: number) => n.toLocaleString('zh-CN');

export function ContextMeter(props: {
  usage: ContextUsage;
  phase?: ContextPhase;
  disabledReason?: string;
  onCompact: () => void;
}) {
  const [open, setOpen] = createSignal(false);
  const id = createUniqueId();
  let button!: HTMLButtonElement;
  let panel!: HTMLDivElement;
  const percent = () => usagePercent(props.usage);
  const high = () => props.usage.estimated_tokens >= props.usage.threshold_tokens;
  const label = () => '当前上下文估算占用 ' + percent();
  const close = () => { setOpen(false); button.focus({preventScroll: true}); };
  createEffect(() => {
    if (!open()) return;
    const place = () => {
      if (!panel || !button.isConnected) return;
      const box = button.getBoundingClientRect();
      const left = Math.max(12, Math.min(box.right - panel.offsetWidth, window.innerWidth - panel.offsetWidth - 12));
      panel.style.left = left + 'px';
      panel.style.bottom = Math.max(12, window.innerHeight - box.top + 8) + 'px';
      panel.style.maxHeight = Math.max(90, box.top - 20) + 'px';
    };
    const outside = (event: Event) => {
      if (!button.contains(event.target as Node) && !panel?.contains(event.target as Node)) setOpen(false);
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key === 'Escape') { event.preventDefault(); close(); }
    };
    const observer = new ResizeObserver(place);
    observer.observe(button);
    queueMicrotask(() => { if (open()) { place(); panel?.focus({preventScroll: true}); } });
    window.addEventListener('resize', place);
    document.addEventListener('pointerdown', outside, true);
    document.addEventListener('focusin', outside);
    document.addEventListener('keydown', escape);
    onCleanup(() => {
      observer.disconnect();
      window.removeEventListener('resize', place);
      document.removeEventListener('pointerdown', outside, true);
      document.removeEventListener('focusin', outside);
      document.removeEventListener('keydown', escape);
    });
  });
  return <>
    <button ref={button} type="button" class="context-meter" data-pressure={high()}
      aria-label={label()} title={label() + '，点击查看详情'} aria-expanded={open()}
      aria-haspopup="dialog" aria-controls={open() ? id : undefined} onClick={() => setOpen(value => !value)}>
      <svg viewBox="0 0 20 20" width="18" height="18" fill="none" stroke-width="2.6" aria-hidden="true">
        <circle cx="10" cy="10" r="7.5" stroke="var(--tcode-border-strong)" />
        <circle cx="10" cy="10" r="7.5" pathLength="100" transform="rotate(-90 10 10)" stroke="currentColor"
          stroke-dasharray={Math.min(100, props.usage.estimated_tokens / props.usage.model_context_limit * 100) + ' 100'} />
      </svg>
      <span>{percent()}</span>
    </button>
    <Show when={open()}><Portal>
      <div ref={panel} id={id} class="context-popover" role="dialog" aria-label="上下文用量" tabindex="-1">
        <div class="context-heading"><strong>当前上下文</strong>
          <button type="button" aria-label="关闭上下文详情" onClick={close}>×</button>
        </div>
        <div class="context-figures"><b>{number(props.usage.estimated_tokens)}</b> / {number(props.usage.model_context_limit)} tokens <span>估算</span></div>
        <div class="context-bar" aria-hidden="true"><span style={{width: Math.min(100, props.usage.estimated_tokens / props.usage.model_context_limit * 100) + '%'}} /></div>
        <p>{contextThresholdHint(props.usage, props.phase)}</p>
        <p>用量不含工具定义和系统提示。压缩后仍可查看聊天原文。</p>
        <button type="button" class="context-action" disabled={!!props.disabledReason}
          onClick={() => { close(); props.onCompact(); }}>立即压缩</button>
        <Show when={props.disabledReason}><small>{props.disabledReason}</small></Show>
      </div>
    </Portal></Show>
  </>;
}

export function ContextProgress(props: {phase: ContextPhase}) {
  return <div class="context-progress" role="status" aria-live="polite">
    <span class="context-spinner" aria-hidden="true" />
    <div><strong>{props.phase === 'retrying' ? '输入超限，正在缩短请求并重试' : '正在压缩上下文'}</strong>
      <p>{props.phase === 'manual' ? '正在整理较早的对话，聊天记录和草稿会保留。'
        : props.phase === 'retrying' ? '只重试本次模型请求，已完成的操作不会重新执行。'
        : '聊天记录会保留，整理后任务自动继续。'}</p>
    </div>
  </div>;
}

function receiptGroups(items: ContextReceipt[]) {
  const groups: ContextReceipt[][] = [];
  for (const item of items) {
    const last = groups[groups.length - 1];
    if (item.trigger === 'pressure' && last?.[0].trigger === 'pressure'
      && item.after_message_id && item.after_message_id === last[0].after_message_id) {
      last.push(item);
    } else {
      groups.push([item]);
    }
  }
  return groups;
}

export function ContextReceipts(props: {items?: ContextReceipt[]; expanded?: Set<string>}) {
  return <For each={receiptGroups(props.items || [])}>{group => {
    const id = group[0].id;
    const fallback = group.some(item => item.fallback);
    return <details class="context-receipt" open={props.expanded?.has(id)}
      onToggle={event => {
        if (event.currentTarget.open) props.expanded?.add(id);
        else props.expanded?.delete(id);
      }}>
      <summary>
        <svg aria-hidden="true" width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">
          <path d="M6 3l5 5-5 5"/>
        </svg>
        {group.length > 1
          ? `本轮上下文已压缩 ${group.length} 次${fallback ? '，含原文节选' : ''}，聊天记录已保留`
          : fallback ? '已用原文节选继续，聊天记录已保留' : '上下文已压缩，聊天记录已保留'}
      </summary>
      <div>
        <For each={group}>{(receipt, i) =>
          <div class="context-receipt-entry">
            <p>{group.length > 1 ? `第 ${i() + 1} 次 · ` : ''}{receipt.trigger === 'manual' ? '手动压缩' : '自动压缩'}{receipt.fallback ? ' · 原文节选' : ''} · {new Date(receipt.created_at * 1000).toLocaleString('zh-CN', {month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit'})}</p>
            <p>估算用量从 {number(receipt.original_tokens)} 降至 {number(receipt.compressed_tokens)}，节省约 {number(receipt.tokens_saved)} tokens。</p>
          </div>
        }</For>
        <p>{fallback ? '标记为原文节选的记录未取得模型摘要，已保留部分原文。重要细节可在原消息中核对。'
          : '模型会使用摘要和最近消息。你仍可查看原文、编辑消息或从回复另开对话。'}</p>
      </div>
    </details>;
  }}</For>;
}
