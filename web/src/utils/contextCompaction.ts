import type { PresentedChatTurn } from './chatPresentation';

export interface ContextUsage {
  estimated_tokens: number;
  model_context_limit: number;
  threshold_tokens: number;
  message_count: number;
  automatic: boolean;
  phase?: 'manual' | 'running';
}

export interface ContextReceipt {
  id: string;
  after_message_id: string;
  created_at: number;
  trigger: 'manual' | 'pressure';
  original_tokens: number;
  compressed_tokens: number;
  tokens_saved: number;
  fallback: boolean;
}

export interface CompactionResult {
  status: 'success' | 'skipped';
  context_generation?: number;
  receipt?: ContextReceipt;
  context_usage?: ContextUsage;
  original_tokens: number;
  compressed_tokens: number;
  tokens_saved: number;
}

export type ContextPhase = 'manual' | 'running' | 'retrying';
export type ContextNotice = { kind: 'skip' | 'failure' | 'overflow'; text: string; messageId?: string };

export function contextUsage(value: any): ContextUsage | undefined {
  if (!(value?.model_context_limit > 0) || !(value.threshold_tokens > 0)
      || ![value.estimated_tokens, value.model_context_limit, value.threshold_tokens, value.message_count]
        .every(n => Number.isFinite(n) && n >= 0)) return;
  const {estimated_tokens, model_context_limit, threshold_tokens, message_count, automatic, phase} = value;
  return {
    estimated_tokens, model_context_limit, threshold_tokens, message_count, automatic: automatic === true,
    ...(phase === 'manual' || phase === 'running' ? {phase} : {}),
  };
}

export function usagePercent(usage: ContextUsage): string {
  const percent = usage.estimated_tokens / usage.model_context_limit * 100;
  if (percent > 0 && percent < 1) return '<1%';
  return Math.round(percent) + '%';
}

export function contextThresholdHint(usage: ContextUsage, phase: ContextPhase | undefined = usage.phase): string {
  if (phase === 'retrying') return '输入超限，正在缩短本次请求并重试。';
  if (phase === 'running' || phase === 'manual') return '正在压缩上下文，完成后会更新用量。';
  if (!usage.automatic) return '自动压缩已关闭，可手动整理。';
  const threshold = usage.threshold_tokens.toLocaleString('zh-CN');
  return usage.estimated_tokens >= usage.threshold_tokens
    ? `已达到自动压缩阈值（约 ${threshold} tokens）。下次请求前会检查能否压缩。`
    : `自动压缩阈值约为 ${threshold} tokens，每次请求前检查。`;
}

export function contextReceipts(input: unknown): ContextReceipt[] {
  if (!Array.isArray(input)) return [];
  const rows = new Map<string, ContextReceipt>();
  for (const item of input) {
    if (typeof item?.id !== 'string' || !item.id || typeof item.after_message_id !== 'string'
      || ![item.created_at, item.original_tokens, item.compressed_tokens, item.tokens_saved]
        .every(n => Number.isFinite(n) && n >= 0) || item.tokens_saved <= 0
      || item.original_tokens - item.compressed_tokens !== item.tokens_saved
      || !['manual', 'pressure'].includes(item.trigger)) continue;
    rows.set(item.id, item);
  }
  return Array.from(rows.values()).slice(-100);
}

/** The row follows its source message even when tools are folded or a stream has a temporary ID. */
export function receiptAnchors(turns: PresentedChatTurn[], receipts: ContextReceipt[]) {
  const ids = new Map<string, string>();
  for (const turn of turns) {
    if (turn.user) ids.set(turn.user.id, turn.user.id);
    if (turn.user?.metadata?.model_call_user_id) ids.set(turn.user.metadata.model_call_user_id, turn.user.id);
    const end = turn.result?.id || turn.user?.id || turn.key;
    ids.set(end, end);
    for (const item of turn.processMessages) ids.set(item.id, end);
  }
  const groups = new Map<string, ContextReceipt[]>();
  for (const receipt of receipts) {
    const last = turns[turns.length - 1];
    const key = ids.get(receipt.after_message_id)
      || (receipt.trigger === 'pressure' && last?.user?.id) || last?.result?.id || last?.user?.id || '';
    const items = groups.get(key) || [];
    items.push(receipt);
    groups.set(key, items);
  }
  return groups;
}
