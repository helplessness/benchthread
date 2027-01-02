import type { GoalState } from '../api/goalMode';
import type { ResearchContinuation } from '../api/research';
import type { SubagentItem } from '../api/subagents';

export function formatKnownCost(value: number | null | undefined, status?: string): string {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0 || status === 'unknown') return '未知（尚未计价）';
  const amount = `$${value.toFixed(4)}`;
  return status === 'partial' ? `已知部分 ${amount}（总额未知）` : amount;
}

export function goalBudgetClock(goal: GoalState, now = Date.now() / 1000): number {
  return Math.min(now, goal.review_wait_started_at ?? goal.mcp_wait_started_at ?? goal.data_wait_started_at ?? now);
}

export function goalBudgetExhausted(goal: GoalState, now = Date.now() / 1000): boolean {
  return goal.status === 'budget_exhausted' || goal.deadline <= goalBudgetClock(goal, now) || goal.rounds_used >= goal.max_rounds;
}

export function goalExtensionHint(goal: GoalState, rounds: number, minutes: number, now = Date.now() / 1000): string {
  const missing = [];
  if (goal.rounds_used >= goal.max_rounds && !(rounds > 0)) missing.push('轮次');
  if (goal.deadline <= goalBudgetClock(goal, now) && !(minutes > 0)) missing.push('时间');
  return missing.length ? `请增加${missing.join('和')}后继续` : '';
}

export function goalAnswerNotice(goal: GoalState, now = Date.now() / 1000): string {
  const prefix = '回答已保存。';
  if (goal.status === 'waiting_data') return prefix + '仍在等待实验数据，请在数据到齐后确认继续。';
  if (goal.status === 'paused') return prefix + '目标仍处于暂停状态，点击继续后处理。';
  if (['completed', 'stopped'].includes(goal.status)) return prefix + '目标已结束，未自动继续。';
  if (goal.status !== 'running' && goalBudgetExhausted(goal, now)) return prefix + '轮次或时间预算已耗尽，请增加预算后继续。';
  const pending = goal.questions?.filter(question => question.status === 'pending').length || 0;
  if (pending) return prefix + `仍有 ${pending} 个问题待回答。`;
  if (goal.status === 'ready') return prefix + '将继续处理后续步骤，计算提交仍按当前审核设置执行。';
  if (goal.status === 'running') return prefix + '将在当前轮次结束后接收此回答。';
  if (goal.status === 'waiting_external') return prefix + '正在等待已有计算结果，无需重新提交。';
  return prefix + (goal.reason || '目标仍有其他阻塞，请查看目标详情后继续。');
}

export function goalControlNotice(goal: GoalState, now = Date.now() / 1000): string {
  if (goal.display_status === 'submission_unknown')
    return '审批已记录。系统会核对原作业，确认前暂停推进，不会重新提交。';
  if (goal.external_runtime?.source === 'unavailable' && ['ready','waiting_external','recovering'].includes(goal.status))
    return '暂时无法读取作业记录，系统会自动重试。已提交的作业可能仍在运行，请勿重复提交。';
  if (goal.status === 'waiting_data') return (goalBudgetExhausted(goal,now) ? '可以先保存数据，继续前需增加预算。' : '已停表。') +
    '收到计算结果或到达预期日期都不会自动继续，数据到齐后由你确认。';
  if (['needs_input', 'blocked'].includes(goal.status) && goal.review_wait_started_at == null && !goal.waiting_questions && goal.reason) return goal.reason;
  if (goal.status === 'completed' && !goal.completion_verified)
    return goal.validation?.validator === 'disabled' ? '本次已关闭结果验收，答复未经独立核对。' : '本次目标已结束，没有可确认的验收通过记录。';
  if (goal.status === 'completed') {
    const runtime = goal.external_runtime;
    if (runtime?.source === 'unavailable') return '目标已通过验收。暂时无法读取作业记录，请稍后核对。';
    if (runtime?.active || runtime?.collecting || runtime?.unconfirmed || runtime?.jobs?.some(job =>
      job.status !== 'completed' || !job.validated || job.pending_receipt || job.sync_error))
      return '目标已通过验收。仍有作业状态或回执需要核对，请查看原作业。';
    return runtime?.jobs?.length
      ? `目标已通过验收，${runtime.jobs.length} 项计算的回执均已核验。可在聊天中查看结果。`
      : '目标已通过验收。可在聊天中查看结果。';
  }
  if (goal.status === 'paused') return '本地目标推进已暂停，禁止该目标新提交计算；暂停不会取消已提交的远端作业。';
  if (goal.status === 'stopped') return '目标已停止，不会再提交计算。仍在运行的远端作业需要单独确认或取消。';
  if (goal.status === 'budget_exhausted' || goal.deadline <= goalBudgetClock(goal, now) || goal.rounds_used > goal.max_rounds) return '目标预算已耗尽，禁止该目标新提交计算。增加预算后才可继续。远端已有作业不会因此取消。';
  if (goal.review_wait_started_at != null) return '等待人工审核，不扣执行时间。通过后会自动安排恢复；已提交的远端作业不受影响。';
  if (goal.rounds_used >= goal.max_rounds) return '轮次已用满。当前轮内已授权但尚未提交的计算需要预留一轮处理结果，请增加轮次后继续。';
  if (goal.status === 'waiting_external' && goal.external_runtime?.jobs?.some(job => job.sync_error))
    return '部分结果尚未同步。请核对下方异常作业，无需重复提交。';
  if (goal.status === 'waiting_external' && goal.external_runtime?.jobs?.some(job => job.pending_receipt))
    return '作业已受理，回执尚未同步。请在原作业核对进度和取回状态，无需重复提交。';
  if (goal.status === 'waiting_external' && goal.mcp_wait_started_at != null)
    return '已预留一轮处理计算结果。' + (goal.questions?.some(q => q.status === 'pending')
      ? '回答和结果两项齐备后会自动继续。' : '结果回传后自动继续，无需重复提交。');
  if (goal.waiting_questions && goal.questions?.some(q => q.status === 'pending'))
    return goal.status === 'waiting_external' ? '正在等待回答和已有计算结果。两项齐备后会自动继续。' : '请在聊天框上方回答问题。回答后会自动继续，等待期间不消耗轮次。';
  if (goal.status === 'waiting_external') return '本地正在等待已有计算结果；无需重复提交。远端状态以作业记录为准。';
  return '本地可按授权推进；每次计算提交仍需通过权限、预算和一次性授权检查。';
}

export function externalRuntimeNotice(runtime: GoalState['external_runtime']): string {
  if (!runtime || runtime.source !== 'local_snapshot') return '远端状态未知：没有可用的本地作业记录，不能据此判断远端已停止。';
  if (runtime.observed_at == null) return '远端状态未知：本地暂无作业记录，不能据此判断远端已停止。';
  const stamp = runtime.observed_at ? `，最近记录 ${new Date(runtime.observed_at * 1000).toLocaleString()}` : '';
  return `本目标作业最近记录：${runtime.active ?? 0} 项排队／运行／等待远端，${runtime.collecting ?? 0} 项结果收集中${stamp}。这是本地快照，未经实时远端确认。`;
}

export function continuationBudgetExhausted(item: ResearchContinuation): boolean {
  return Boolean(item.stop_reason?.endsWith('_limit_reached'));
}

export function continuationNotice(item: ResearchContinuation): string {
  const control = item.status === 'running' ? '允许自动创建下一轮（仍受预算检查）' : '禁止自动创建下一轮';
  const existing = item.active_runs == null ? '已有运行状态未知' : `已有 ${item.active_runs} 项流程仍未结束`;
  const limit = continuationBudgetExhausted(item) ? '预算已达上限，恢复操作不会追加预算。' : '';
  return `${control}；${existing}。${limit}此处暂停或预算停止只限制续跑，不暂停当前流程，也不取消远端作业。`;
}

export function collaborationBudgetNotice(budget: SubagentItem['budget']): string {
  if (!budget) return '';
  const values = (['tokens', 'tool_calls', 'retries'] as const).map((key, i) => {
    const used = budget.usage?.[key];
    const limit = budget.limits?.[key];
    return `${['模型令牌', '工具调用', '重试'][i]} ${used == null ? '未知' : used}/${limit == null ? '未记录' : limit > 0 ? limit : '不限'}`;
  });
  const state = budget.state === 'exhausted' ? '预算用量已达上限' : budget.state === 'warning' ? '预算用量接近上限' : '预算用量';
  return `${state}：${values.join(' · ')}。按已收到的模型用量更新，未回报部分未知；耗尽后禁止新的模型和工具调用，明确增加额度后可恢复。已发出的请求可返回；不代表本地或远端已中止。`;
}
