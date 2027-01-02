import {renderToString} from 'solid-js/web';
import {afterEach, expect, it} from 'vitest';
import {sanitizeVisibleMessages, sessionStore} from '../stores/session';
import {
  contextReceipts, contextThresholdHint, contextUsage, receiptAnchors, usagePercent, type ContextReceipt,
} from '../utils/contextCompaction';
import {ContextMeter, ContextProgress, ContextReceipts} from './ContextCompaction';

const usage = {
  estimated_tokens: 101000, model_context_limit: 125000, threshold_tokens: 101000,
  automatic: true, message_count: 18,
};
const receipt: ContextReceipt = {
  id: 'one', after_message_id: 'u', trigger: 'pressure', created_at: 1700000000,
  original_tokens: 101000, compressed_tokens: 8000, tokens_saved: 93000, fallback: false,
};

it('shows an estimate and suppresses incomplete usage and invalid receipts', () => {
  expect(contextUsage({...usage, raw: 'private'})).toEqual(usage);
  expect(contextUsage({...usage, estimated_tokens: NaN})).toBeUndefined();
  expect(contextUsage({...usage, model_context_limit: 0})).toBeUndefined();
  expect(contextUsage(undefined)).toBeUndefined();
  expect(usagePercent({...usage, estimated_tokens: 3})).toBe('<1%');
  expect(usagePercent({...usage, estimated_tokens: 0})).toBe('0%');
  expect(contextReceipts([receipt, receipt, {...receipt, id: 'invalid', tokens_saved: 78}])).toEqual([receipt]);
  const html = renderToString(() => <ContextMeter usage={usage} onCompact={() => {}}/>);
  expect(html).toContain('当前上下文估算占用 81%');
  expect(html).toContain('aria-expanded="false"');
  expect(html).toContain('aria-haspopup="dialog"');
});

it('distinguishes waiting for the next request from active compaction or retry', () => {
  expect(contextThresholdHint({...usage, estimated_tokens: 100999})).toContain('每次请求前检查');
  expect(contextThresholdHint(usage)).toContain('下次请求前会检查能否压缩');
  expect(contextThresholdHint({...usage, estimated_tokens: 117119})).toContain('101,000');
  expect(contextThresholdHint({...usage, automatic: false})).toContain('自动压缩已关闭');
  expect(contextThresholdHint({...usage, phase: 'manual'})).toContain('正在压缩上下文');
  expect(contextThresholdHint(usage, 'running')).not.toContain('下次请求前');
  expect(contextThresholdHint(usage, 'retrying')).toContain('重试');
});

it('keeps one collapsed receipt after the correct visible message and never renders summary text', () => {
  const manual = {...receipt, id: 'two', after_message_id: 'a', trigger: 'manual' as const, fallback: true};
  const turns = [
    {key: 'turn-1', running: false, user: {role: 'user' as const, content: '请核对', id: 'tmp', metadata: {model_call_user_id: 'u'}},
      processMessages: [], result: {role: 'assistant' as const, content: '已核对', id: 'a'}},
    {key: 'turn-2', running: true, user: {role: 'user' as const, content: '继续', id: 'new'}, processMessages: []},
  ];
  const groups = receiptAnchors(turns, [receipt, manual]);
  expect(groups.get('tmp')).toEqual([receipt]);
  expect(groups.get('a')).toEqual([manual]);
  expect(groups.has('new')).toBe(false);
  const html = renderToString(() => <ContextReceipts items={contextReceipts([{...receipt, summary: 'private'}, manual])}/>);
  expect(html.match(/<details/g)).toHaveLength(2);
  expect(html).not.toMatch(/<details[^>]* open|private|SESSION SUMMARY/);
  expect(html).toContain('上下文已压缩，聊天记录已保留');
  expect(html).toContain('已用原文节选继续');
  expect(html).toContain('93,000');
});

it('groups consecutive automatic receipts on one request and keeps the individual numbers', () => {
  const items = Array.from({length: 4}, (_, n) => ({...receipt, id: 'r' + n, fallback: n === 1,
    original_tokens: 101000 + n, tokens_saved: 93000 + n}));
  const html = renderToString(() => <ContextReceipts items={items} expanded={new Set(['r0'])}/>);
  expect(html.match(/<details/g)).toHaveLength(1);
  expect(html).toMatch(/<details[^>]* open/);
  expect(html).toContain('本轮上下文已压缩 4 次，含原文节选，聊天记录已保留');
  expect(html.match(/估算用量从/g)).toHaveLength(4);
  expect(html).toContain('93,003');
  const separate = renderToString(() => <ContextReceipts items={[
    ...items, {...receipt, id:'u2', after_message_id:'other'},
    {...receipt, id:'manual', trigger:'manual'}, {...receipt, id:'u3'},
  ]}/>);
  expect(separate.match(/<details/g)).toHaveLength(4);
});

it.each([
  ['retrying', '已完成的操作不会重新执行'],
  ['manual', '聊天记录和草稿会保留'],
  ['running', '整理后任务自动继续'],
] as const)('announces %s without moving focus', (phase, expected) => {
  const html = renderToString(() => <ContextProgress phase={phase}/>);
  expect(html).toContain('role="status"');
  expect(html).toContain(expected);
});

it('hides legacy markers without swallowing a user question that quotes one', () => {
  const shown = sanitizeVisibleMessages([
    {role: 'user', id: 'real', content: '[SESSION SUMMARY] 是什么意思？'},
    {role: 'assistant', id: 'summary', content: '[SESSION SUMMARY] 内部'},
    {role: 'user', id: 'marker-x', content: '[COMPACTION MARKER]'},
    {role: 'assistant', id: 'internal', content: '压缩数据', metadata: {internal: true}},
    {role: 'assistant', id: 'reply', content: '原始答复'},
  ]);
  expect(shown.map(m => m.id)).toEqual(['real', 'reply']);
});

afterEach(() => {
  sessionStore.setContextPhase('first');
  sessionStore.setContextNotice('first');
  sessionStore.setSessions([]);
});

it('isolates progress by session and ignores stale receipts after an edit', () => {
  sessionStore.setSessions(['first', 'second'].map(session_id => ({session_id, metadata: {}} as any)));
  sessionStore.setContextPhase('first', 'manual');
  sessionStore.setSessionIsRunning('first', false);
  expect(sessionStore.getSessionRuntimeState('first').contextPhase).toBe('manual');
  expect(sessionStore.getSessionRuntimeState('second').contextPhase).toBeUndefined();
  sessionStore.setContextPhase('first', 'running');
  sessionStore.setSessionIsRunning('first', false);
  expect(sessionStore.getSessionRuntimeState('first').contextPhase).toBeUndefined();
  const metadata = () => sessionStore.sessions().find(s => s.session_id === 'first')!.metadata!;
  sessionStore.updateContext('first', {context_usage: usage, receipt, context_generation: 1});
  expect(metadata().context_compactions).toEqual([receipt]);
  const empty = {...usage, message_count: 0, estimated_tokens: 0};
  sessionStore.updateContext('first', {context_generation: 2, context_usage: empty}, true);
  sessionStore.updateContext('first', {context_generation: 1, context_usage: usage, context_compactions: [receipt]}, true);
  sessionStore.updateContext('first', {context_generation: 1, context_usage: usage, receipt});
  expect(metadata().context_compactions).toEqual([]);
  expect(metadata().context_usage).toEqual(empty);
  expect(metadata().context_generation).toBe(2);
  expect(sessionStore.sessions()[1].metadata).toEqual({});
});


it('updates the meter with the confirmed model before a stale poll completes', () => {
  sessionStore.setSessions([{session_id: 'first', metadata: {context_usage: usage}} as any]);
  const small = {...usage, estimated_tokens: 3200, threshold_tokens: 16000, model_context_limit: 24000};
  sessionStore.applyServerHarnessState('first', {
    session_id: 'first', previous_runtime_id: 'tcode-native', current_runtime_id: 'tcode-native',
    model_id: 'local/small', switch_version: 2, switched: true, mid_session: false,
    handoff: null, notice: null, context_usage: small,
  });
  sessionStore.updateContext('first', {harness: {switch_version: 1}, context_usage: usage}, true);
  expect(sessionStore.sessions()[0].metadata?.context_usage).toEqual(small);
});
