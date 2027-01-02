import { describe, it, expect, afterEach, vi } from 'vitest';
import { goalRequest, previewGoalBatch, type GoalState, type BatchInput } from '../api/goalMode';
import { goalSummaryStatus, goalStatusLabel, goalLabels } from './goalStatus';
import { affectedBaselines, batchResult, jobLabel, jobProgress, readValues } from './goalResearch';
import { goalAnswerNotice, goalBudgetClock, goalBudgetExhausted, goalControlNotice } from './runBudget';
import { deriveTaskLifecyclePhase } from './taskLifecycle';
import { taskRuntimeSessionOutcomeBadge } from './sessionRuntimeNotices';

const base: GoalState = {id:'g', objective:'check', criteria:'report', status:'waiting_data', reason:'',
  rounds_used:2, max_rounds:3, deadline:305, data_wait_started_at:300, progress:'', next_step:''};
const draft: BatchInput = {label:'first', kind:'measurement', request_id:'abcdef_1', metric:'偏差', unit:'mm',
  min_repeats:2, conditions:'同一批', direction:'le', threshold:0, values:[-1,1]};

describe('research goal', () => {
  it('disables every dependent comparison while an upstream control is being corrected', () => {
    const rows = [{id:'A'}, {id:'B',baseline_id:'A'}, {id:'C',baseline_id:'B'}, {id:'D'}];
    expect([...affectedBaselines(rows, 'A')]).toEqual(['A','B','C']);
    expect([...affectedBaselines(rows)]).toEqual([]);
  });
  afterEach(() => vi.unstubAllGlobals());
  it.each([
    ['submission_unknown', '提交结果待核对'],
    ['verification_failed', '验收未通过'], ['verification_unavailable', '验收暂不可用'],
    ['stalled', '多轮无新进展'], ['waiting_review', '等待审核'], ['waiting_answer', '等待回答'],
  ])('explains why a goal paused without changing the resume state (%s)', (display_status, label) => {
    const goal = {...base, status: 'needs_input', display_status};
    expect(goalStatusLabel(goal)).toBe(label);
    const summary = goalSummaryStatus(goal);
    expect(summary.goal_status).toBe(display_status);
    expect(summary.goal_terminal_status).toBeNull();
    expect(taskRuntimeSessionOutcomeBadge(null, null, summary.goal_status)?.label).toBe(label);
    expect(goal.status).toBe('needs_input');
  });
  it('retains five seconds of budget after a day on hold, and does not imply an automatic step', () => {
    expect(goalBudgetClock(base,86700)).toBe(300);
    expect(goalBudgetExhausted(base,86700)).toBe(false);
    expect(goalBudgetExhausted({...base,rounds_used:3},86700)).toBe(true);
    expect(goalControlNotice(base,86700)).toContain('不会自动继续');
    expect(goalAnswerNotice(base,86700)).toContain('等待实验数据');
  });
  it.each(Object.keys(goalLabels))('keeps %s consistent even after the previous turn was marked complete', status => {
    const goal = {...base,status,display_status:status};
    const session = {...goalSummaryStatus(goal),messages:[],task_runtime:{
      session_id:'s',active_total:0,active_counts:{},counts:{},updated_at:1,session_outcome_status:'completed',
    }};
    expect(deriveTaskLifecyclePhase({session})).toBe(status);
    expect(taskRuntimeSessionOutcomeBadge(session.task_runtime,null,session.goal_status)?.label).toBe(goalStatusLabel(goal));
    expect(goalStatusLabel(goal)).not.toBe('已完成验收');
  });
  it('distinguishes queue acceptance, dispatch, delivery, and stale or failed synchronization', () => {
    const job = {identifier:'LOCAL-123', status:'waiting_external', accepted:true, created_at:100};
    expect(jobLabel(job)).toBe('本地已受理');
    expect(jobLabel({...job, dispatched:true})).toBe('执行端已接单');
    expect(jobLabel({...job, status:'completed', pending_receipt:true})).toBe('回执待同步');
    expect(jobProgress(job,1901).hint).toContain('30 分钟');
    expect(jobProgress({...job, heartbeat_at:1900},1901).hint).not.toContain('30 分钟');
    expect(jobProgress({...job, sync_error:true},1901).priority).toBeLessThan(jobProgress(job,100).priority);
    expect(jobProgress({...job, status:'completed', validated:true},1901).hint).toBe('');
  });
  it('does not translate missing verification or failed receipt delivery into acceptance', () => {
    expect(goalSummaryStatus({...base,status:'completed'}).goal_terminal_status).toBe('completed_unverified');
    const job = {status:'completed',identifier:'LOCAL-1'};
    expect(jobLabel(job)).toBe('待核对回执');
    expect(jobLabel({...job,validated:false})).toBe('回执未通过');
    expect(jobLabel({...job,validated:true})).toBe('回执已核验');
    expect(jobLabel({...job,status:'running',sync_error:true})).toBe('同步异常');
    expect(jobLabel({...job,status:'terminated'})).toBe('已终止');
    expect(batchResult({...draft,id:'one',values:[1,2],mean:1.5,issues:[],meets_threshold:false})).toBe('均值未达标');
  });
  it('keeps signed, zero, and fractional readings, rejecting gaps and non-finite values', () => {
    expect(readValues('0, -1.5，.2\n+3e-2 ; 10')).toEqual([0,-1.5,0.2,0.03,10]);
    for (const bad of ['', '1, ,2', '2,,3', '0xA', '1,', '1e999', 'NaN', '1 unreported', '1 '.repeat(1001)]) {
      expect(() => readValues(bad)).toThrow();
    }
  });
  it('requires a matching preview identity and sends no action to preview a file', async () => {
    const fetch = vi.fn(async () => ({ok:true,json:async () => ({batch:{id:'unrelated'}})}));
    vi.stubGlobal('fetch', fetch);
    await expect(previewGoalBatch('s/1','w','goal',draft)).rejects.toThrow('预览失败');
    expect(fetch).toHaveBeenCalledExactlyOnceWith('/api/sessions/s%2F1/goal/batch-preview',
      expect.objectContaining({method:'POST',body:JSON.stringify({workspace_id:'w',goal_id:'goal',batch:draft})}));
  });
  it('forwards sticky sources and surfaces validation messages without field contents', async () => {
    const fetch = vi.fn(async () => ({ok:false,json:async () => ({detail:[{msg:'无效的读数',input:'sensitive'}]})}));
    vi.stubGlobal('fetch',fetch);
    const body = {action:'guide',goal_id:'g',note:'n',file_refs:[{path:'upload/a.csv',name:'a.csv'}]};
    await expect(goalRequest('s','w',body,true)).rejects.toThrow(/^无效的读数$/);
    expect(fetch).toHaveBeenCalledWith('/api/sessions/s/goal/action',expect.objectContaining({
      body:JSON.stringify({...body,workspace_id:'w'}),
    }));
  });
});
