import type { SessionTaskRuntimeSummary, ToolCall } from '../api/generated/protocol';

type Outcome = NonNullable<SessionTaskRuntimeSummary['last_delegation_status']>;
export const delegationLabels = {
  delegation_failed: '委派失败', delegation_partial: '委派部分完成', delegation_cancelled: '委派已取消',
  delegation_blocked: '委派受阻', delegation_awaiting_input: '委派等待输入',
} as const satisfies Record<`delegation_${Outcome}`, string>;

export function delegationPhase(value: unknown) {
  if (value === 'waiting_for_user') return 'delegation_awaiting_input';
  if (value === 'failed' || value === 'partial' || value === 'cancelled'
    || value === 'blocked' || value === 'awaiting_input') return `delegation_${value}` as const;
}

export function isDelegationTool(name: string) {
  return name === 'task' || name === 'task_wait';
}

export function processStepState(tool: Pick<ToolCall, 'tool_name' | 'metadata' | 'state'>) {
  if (!isDelegationTool(tool.tool_name) || tool.state === 'interrupted') return tool.state;
  const phase = delegationPhase(tool.metadata?.result_status || tool.metadata?.status);
  if (phase === 'delegation_failed' || phase === 'delegation_blocked') return 'error';
  if (phase === 'delegation_cancelled') return 'interrupted';
  return phase ? 'attention' : tool.state;
}
