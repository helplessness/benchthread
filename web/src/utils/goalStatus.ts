import type { SessionSummary } from '../api/generated/protocol';
import type { GoalState } from '../api/goalMode';

export const goalLabels: Record<NonNullable<SessionSummary['goal_status']>, string> = {
  ready: '准备推进', running: '正在推进', waiting_external: '等待已有计算',
  waiting_data: '等待实验数据', waiting_review: '等待审核', waiting_answer: '等待回答',
  submission_unknown: '提交结果待核对',
  verification_failed: '验收未通过', verification_unavailable: '验收暂不可用', stalled: '多轮无新进展',
  recovering: '检查恢复状态', needs_input: '需要你处理', paused: '本地已暂停',
  stopped: '目标已停止', budget_exhausted: '等待增加预算',
};

export function goalDisplayStatus(goal: GoalState) {
  if (goal.display_status) return goal.display_status;
  if (goal.status === 'completed' && !goal.completion_verified) return 'completed_unverified';
  if (goal.status === 'needs_input' && goal.review_wait_started_at != null) return 'waiting_review';
  if (goal.status === 'needs_input' && goal.waiting_questions && goal.questions?.some(q => q.status === 'pending')) return 'waiting_answer';
  return goal.status;
}

export function goalStatusLabel(goal: GoalState) {
  const key = goalDisplayStatus(goal);
  if (key === 'completed') return '已完成验收';
  if (key === 'completed_unverified') return '已结束 · 未验收';
  if (key === 'blocked') return '证据获取受阻';
  return goalLabels[key as keyof typeof goalLabels] || '状态更新中';
}

export function goalWaitLabel(goal: GoalState, now: number) {
  const start = goal.data_wait_started_at ?? goal.mcp_wait_started_at ?? goal.review_wait_started_at;
  if (start == null) return '';
  const minutes = Math.floor(Math.max(0, now - start) / 60);
  if (minutes < 1) return '刚开始等待';
  if (minutes < 60) return '已等 ' + minutes + ' 分钟';
  if (minutes < 1440) return '已等 ' + Math.floor(minutes / 60) + ' 小时 ' + minutes % 60 + ' 分钟';
  return '已等 ' + Math.floor(minutes / 1440) + ' 天 ' + Math.floor(minutes % 1440 / 60) + ' 小时';
}

export function goalSummaryStatus(goal: GoalState): Pick<SessionSummary, 'goal_status' | 'goal_terminal_status'> {
  const status = goalDisplayStatus(goal);
  return status === 'completed' || status === 'completed_unverified' || status === 'blocked'
    ? {goal_status:null, goal_terminal_status:status}
    : {goal_status: Object.prototype.hasOwnProperty.call(goalLabels, status) ? status as keyof typeof goalLabels : null, goal_terminal_status:null};
}
