import { describe, expect, it } from 'vitest';

import { applyAssistantToolEvent, mergeToolCalls } from './chat';
import type { ToolCall } from '../stores/session';
import { collectProcessTools, presentChatTurns } from '../utils/chatPresentation';

it('keeps silent tool batches separate from narration and the final answer, even with late results', () => {
  const tool: ToolCall = { tool_name: 'read', call_id: 'a', arguments: {}, state: 'running' };
  const opening = { id: 'start', role: 'assistant' as const, content: '先看两版数据的差异。', presentation: 'commentary' };
  let messages = applyAssistantToolEvent([opening], 'one', tool);
  messages = applyAssistantToolEvent(messages, 'two', { ...tool, call_id: 'b' });
  messages.push({ id: 'next', role: 'assistant', content: '差异集中在月底，接下来核对日期范围。', presentation: 'commentary' });
  messages = applyAssistantToolEvent(messages, 'one', { ...tool, state: 'completed', output: 'A' });
  messages = applyAssistantToolEvent(messages, 'two', { ...tool, call_id: 'b', state: 'completed', output: 'B' });
  messages.push({ id: 'answer', role: 'assistant', content: '结果一致。' });
  const [turn] = presentChatTurns(messages, false);
  expect(turn.processMessages.filter(m => m.content).map(m => m.id)).toEqual(['start', 'next']);
  expect(collectProcessTools(turn.processMessages).map(t => [t.messageId, t.tool.output]))
    .toEqual([['one', 'A'], ['two', 'B']]);
  expect(turn.result?.content).toBe('结果一致。');
  expect(messages[0]).toBe(opening);
});

it('reuses only the empty optimistic assistant and supports legacy events without a message ID', () => {
  const tool: ToolCall = { tool_name: 'read', call_id: 'a', arguments: {}, state: 'running' };
  const first = applyAssistantToolEvent([{id: 'tmp', role: 'assistant', content: ''}], 'one', tool);
  first.push({id: 'next', role: 'assistant', content: '正在对照日期范围。', presentation: 'commentary'});
  const next = applyAssistantToolEvent(first, '', { ...tool, state: 'completed' });
  expect(next).toHaveLength(2);
  expect(next[0].id).toBe('one');
  expect(next[0].tool_calls?.[0].state).toBe('completed');
  expect(next[1].tool_calls).toBeUndefined();
});

it('reconciles a preload result with a user parent and accepts a result before tool start', () => {
  const user = { id: 'request', role: 'user' as const, content: '请检查' };
  const tool: ToolCall = { tool_name: 'skill', call_id: 'pre', arguments: {}, state: 'completed' };
  let items = applyAssistantToolEvent([user, { id: 'tmp', role: 'assistant', content: '' }],
    'preload', { ...tool, state: 'running' });
  items = applyAssistantToolEvent(items, 'request', tool);
  expect(items.map(m => m.id)).toEqual(['request', 'preload']);
  expect(items[0]).toBe(user);
  expect(items[1].tool_calls?.[0].state).toBe('completed');
  items = applyAssistantToolEvent(items, 'new', { ...tool, call_id: 'r', output: 'result' });
  items = applyAssistantToolEvent(items, 'new', { ...tool, call_id: 'r', state: 'running' });
  expect(items).toHaveLength(3);
  expect(items[2].tool_calls?.[0]).toMatchObject({ state: 'completed', output: 'result' });
});

describe('mergeToolCalls', () => {
  it('does not regress a completed tool call to running', () => {
    const [toolCall] = mergeToolCalls(
      [{
        tool_name: 'task',
        call_id: 'call-1',
        arguments: { wait: false },
        state: 'completed',
        output: 'Background subagent started',
      }],
      [{
        tool_name: 'task',
        call_id: 'call-1',
        arguments: { wait: false },
        state: 'running',
      }],
    );

    expect(toolCall.state).toBe('completed');
    expect(toolCall.output).toBe('Background subagent started');
  });

  it('still advances a running tool call to completed', () => {
    const [toolCall] = mergeToolCalls(
      [{ tool_name: 'task', call_id: 'call-1', arguments: {}, state: 'running' }],
      [{ tool_name: 'task', call_id: 'call-1', arguments: {}, state: 'completed', output: 'done' }],
    );

    expect(toolCall.state).toBe('completed');
    expect(toolCall.output).toBe('done');
  });
});
