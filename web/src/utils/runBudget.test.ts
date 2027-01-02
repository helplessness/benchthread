import { expect, it } from 'vitest';
import type { GoalState } from '../api/goalMode';
import type { ResearchContinuation } from '../api/research';
import { formatKnownCost, goalAnswerNotice, goalBudgetClock, goalBudgetExhausted, goalControlNotice, goalExtensionHint, externalRuntimeNotice, continuationNotice, continuationBudgetExhausted, collaborationBudgetNotice } from './runBudget';

const goal = {status:'paused', deadline:200, rounds_used:2, max_rounds:4} as GoalState;

it('does not ask users to cancel completed jobs, or call a missing receipt verified', () => {
  const closed = {...goal, status:'completed', completion_verified:true};
  const jobs = ['A','B'].map(identifier => ({identifier, status:'completed', validated:true}));
  const runtime = {source:'local_snapshot' as const, jobs};
  const notice = goalControlNotice({...closed, external_runtime:runtime});
  expect(notice).toContain('2 项计算的回执均已核验');
  expect(notice).not.toContain('取消');
  for (const change of [{unconfirmed:1}, {active:1}, {collecting:1},
    {jobs:[jobs[0], {...jobs[1], validated:false}]}, {jobs:[{...jobs[0], sync_error:true}]}]) {
    expect(goalControlNotice({...closed, external_runtime:{...runtime,...change}})).toContain('需要核对');
  }
  expect(goalControlNotice({...closed, external_runtime:{...runtime, source:'unavailable'}})).toContain('暂时无法读取');
  expect(goalControlNotice(closed)).not.toContain('计算的回执');
});

it('distinguishes an uncertain submission from an unanswered review or interrupted storage', () => {
  const uncertain = {...goal, status:'needs_input', display_status:'submission_unknown', reason:'等待审批'};
  expect(goalControlNotice(uncertain, 100)).toContain('不会重新提交');
  expect(goalControlNotice(uncertain, 100)).toContain('核对原作业');
  expect(goalControlNotice(uncertain, 100)).not.toContain('等待审批');
  const offline = {...goal, status:'waiting_external', external_runtime:{source:'unavailable' as const}};
  expect(goalControlNotice(offline, 100)).toContain('自动重试');
  expect(goalControlNotice({...offline, status:'waiting_data'}, 100)).toContain('由你确认');
});

it('points to only the missing budget and accepts explicit grants above 100 total rounds', () => {
  const exhausted = {...goal, status:'budget_exhausted', rounds_used:100, max_rounds:100};
  expect(goalExtensionHint(exhausted, 0, 0, 201)).toContain('轮次和时间');
  expect(goalExtensionHint(exhausted, 0, 15, 201)).toContain('增加轮次后');
  expect(goalExtensionHint(exhausted, 4, 0, 201)).toContain('增加时间后');
  expect(goalExtensionHint(exhausted, 4, 0, 100)).toBe('');
  expect(goalExtensionHint(exhausted, 4, 15, 201)).toBe('');
});

it('distinguishes a closed unverified goal and pending answers from verified completion', () => {
  const closed = {...goal, status:'completed'};
  expect(goalControlNotice(closed)).toContain('没有可确认');
  expect(goalControlNotice({...closed, validation:{validator:'disabled'}})).toContain('未经独立核对');
  expect(goalControlNotice({...closed, completion_verified:true})).not.toContain('未经独立核对');
  const pending = {...goal, status:'waiting_external', waiting_questions:true, questions:[{status:'pending'}] as GoalState['questions']};
  expect(goalControlNotice(pending, 100)).toContain('两项齐备');
  expect(goalControlNotice({...pending, status:'needs_input'}, 100)).toContain('回答后会自动继续');
});

it('explains whether a saved answer will continue or still needs attention', () => {
  expect(goalAnswerNotice({...goal, status:'ready'}, 100)).toContain('将继续处理');
  expect(goalAnswerNotice({...goal, status:'ready', deadline:99}, 100)).toContain('增加预算');
  expect(goalAnswerNotice(goal, 100)).toContain('仍处于暂停');
  expect(goalAnswerNotice({...goal, status:'needs_input', reason:'等待人工审核'}, 100)).toContain('等待人工审核');
  expect(goalAnswerNotice({...goal, status:'needs_input', questions:[{status:'pending'}] as GoalState['questions']}, 100)).toContain('1 个问题待回答');
});

it('distinguishes missing prices, explicit zero and a partial subtotal', () => {
  for (const value of [undefined, null, NaN, Infinity, -1]) expect(formatKnownCost(value)).toContain('未知');
  expect(formatKnownCost(0, 'unknown')).not.toContain('$0');
  expect(formatKnownCost(0, 'known')).toBe('$0.0000');
  expect(formatKnownCost(1.5, 'partial')).toBe('已知部分 $1.5000（总额未知）');
});

it('separates local pause, submission prohibition and remote cancellation', () => {
  expect(goalControlNotice(goal, 100)).toContain('本地目标推进已暂停');
  expect(goalControlNotice(goal, 100)).toContain('暂停不会取消');
  expect(goalControlNotice({...goal, status:'running', deadline:99}, 100)).toContain('禁止该目标新提交');
  expect(goalControlNotice({...goal, status:'running', rounds_used:4}, 100)).toContain('当前轮内已授权');
  expect(goalControlNotice({...goal, status:'waiting_external'}, 100)).toContain('无需重复提交');
  expect(goalControlNotice({...goal, status:'stopped'}, 100)).toContain('单独确认或取消');
});

it('allows resume only with remaining round and time budgets', () => {
  expect(goalBudgetExhausted(goal, 100)).toBe(false);
  expect(goalBudgetExhausted({...goal, deadline:100}, 100)).toBe(true);
  expect(goalBudgetExhausted({...goal, rounds_used:4}, 100)).toBe(true);
  expect(goalBudgetExhausted({...goal, status:'budget_exhausted'}, 100)).toBe(true);
});

it('keeps the execution budget for a goal-owned MCP result without lifting round limits', () => {
  const waiting = {...goal, status:'waiting_external', mcp_wait_started_at:150};
  const now = 150 + 12 * 3600;
  expect(waiting.deadline - goalBudgetClock(waiting, now)).toBe(50);
  expect(goalBudgetExhausted(waiting, now)).toBe(false);
  expect(goalExtensionHint(waiting, 0, 0, now)).toBe('');
  expect(goalControlNotice(waiting, now)).toContain('预留一轮');
  expect(goalControlNotice({...waiting, questions:[{status:'pending'}] as GoalState['questions']}, now)).toContain('两项齐备');
  expect(goalBudgetExhausted({...waiting, rounds_used:4}, now)).toBe(true);
  expect(goalBudgetExhausted({...waiting, mcp_wait_started_at:undefined}, now)).toBe(true);
});

it('only suspends the clock, not round limits, while waiting for review', () => {
  const waiting = {...goal, status:'needs_input', review_wait_started_at:150};
  expect(goalBudgetExhausted(waiting, 86400)).toBe(false);
  expect(goalBudgetExhausted({...waiting, rounds_used:4}, 86400)).toBe(true);
  expect(goalControlNotice(waiting, 86400)).toContain('不扣执行时间');
  expect(goalBudgetExhausted({...waiting, review_wait_started_at:undefined}, 86400)).toBe(true);
});

it('does not turn absent or stale local records into live remote claims', () => {
  expect(externalRuntimeNotice(undefined)).toContain('远端状态未知');
  expect(externalRuntimeNotice({source:'unavailable'})).toContain('不能据此判断远端已停止');
  expect(externalRuntimeNotice({source:'local_snapshot',active:0,collecting:0,observed_at:null})).toContain('本地暂无作业记录');
  const text = externalRuntimeNotice({source:'local_snapshot',active:2,collecting:1,observed_at:100});
  expect(text).toContain('2 项排队');
  expect(text).toContain('1 项结果收集');
  expect(text).toContain('未经实时远端确认');
});

it('keeps existing workflows independent of continuation limits', () => {
  const item = {status:'stopped', active_runs:1} as ResearchContinuation;
  expect(continuationNotice(item)).toContain('禁止自动创建下一轮');
  expect(continuationNotice(item)).toContain('已有 1 项流程仍未结束');
  expect(continuationNotice({...item, status:'paused', active_runs:null})).toContain('已有运行状态未知');
  expect(continuationNotice({...item, status:'running'})).toContain('允许自动创建下一轮');
});

it('disables budget-exhausted continuation without treating a manual pause as exhaustion', () => {
  for (const reason of ['run','time','token','tool_call','failure','cost'].map(key=>`${key}_limit_reached`)) {
    expect(continuationBudgetExhausted({stop_reason:reason} as ResearchContinuation)).toBe(true);
  }
  expect(continuationBudgetExhausted({status:'paused',stop_reason:''} as ResearchContinuation)).toBe(false);
});

it('shows collaboration usage without claiming its warning cancelled work', () => {
  const text = collaborationBudgetNotice({state:'exhausted', limits:{tokens:100}, usage:{tokens:120}});
  expect(text).toContain('120/100');
  expect(text).toContain('工具调用 未知/未记录');
  expect(text).toContain('不代表本地或远端已中止');
  expect(text).toContain('禁止新的模型和工具调用');
  expect(text).toContain('明确增加额度后可恢复');
});
