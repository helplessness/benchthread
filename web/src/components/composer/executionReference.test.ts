import { describe, expect, it } from 'vitest';
import type { RuntimeJob } from '../../api/jobs';
import type { WorkflowRun, WorkflowDraft } from '../../api/workflow';
import { questionRestriction, taskQuestion, workflowQuestion } from './executionReference';

const task = { id:'j', title:'导入', sessionId:'s', workspaceId:'w', updatedAt:'2026-01-01', status:'failed' };

describe('explicit execution references', () => {
  it('quotes only the selected stage, run version and the displayed reason', () => {
    const run = {run_id:'r', version:7, session_id:'s', status:'failed', metadata:{
      workspace_id:'w', plan:{ revision:3 }, template_snapshot:{ note:'secret input' },
    }, input_payload:{ name:'secret input' }, stage_states:[
      {stage_id:'sibling', last_error:'unrelated failure'},
      {stage_id:'parse', status:'failed', attempt:2, last_error:'没有找到文件 /Users/user/secret.csv\nAuthorization: Bearer abc123',
        diagnostic:{category:'unknown',message:'原因未确认'}, draft_result:{password:'hidden'}},
    ]} as unknown as WorkflowRun;
    const q = workflowQuestion({stage_id:'parse',label:'读取',input_contract:{required:[{field:'table'}]}},{run});
    expect(q.data).toMatchObject({stage_id:'parse',status:'failed',attempt:2,required_inputs:['table'],revision:3,run_version:7,run_id:'r'});
    expect(JSON.stringify(q)).toContain('没有找到文件');
    expect(JSON.stringify(q)).not.toMatch(/secret|abc123|unrelated|hidden/);
    expect(workflowQuestion({stage_id:'unknown'},{run}).sessionId).toBe('');
    run.stage_states[1]!.status = 'committed';
    expect(workflowQuestion({stage_id:'parse'},{run}).data.error).toBeUndefined();
  });
  it('does not infer an owner for missing or contradictory origin information', () => {
    const restriction = (q: NonNullable<ReturnType<typeof taskQuestion>>) =>
      questionRestriction(q, 's', 'w', 'desktop/user:t');
    const q = taskQuestion({...task, workspace:{session_id:'s', user_id:'user', tenant_id:'t', workspace_id:'w'}})!;
    expect(restriction(q)).toBe('');
    expect(q.label).toBe('排查这次失败');
    for (const change of [{sessionId:'s2'}, {workspaceId:'w2'}, {userId:'person'}, {tenantId:'other'}, {sessionId:''}])
      expect(restriction({...q,...change})).not.toBe('');
    expect(restriction(taskQuestion({...task,workspace:{session_id:'s2'}})!)).not.toBe('');
    expect(restriction(taskQuestion({...task,workspace:{workspace_id:'w2'}})!)).not.toBe('');
    expect(taskQuestion({})).toBeUndefined();
  });
  it('rejects mixed owners and never borrows the current revision for an old run', () => {
    const draft = {draft_id:'d',revision:8,session_id:'s',source_run_id:'r',desktop_scope:{workspace_id:'w'}} as WorkflowDraft;
    const run = {run_id:'r',session_id:'s',template_key:'t',metadata:{workflow_draft_id:'d'},stage_states:[{stage_id:'n'}]} as unknown as WorkflowRun;
    expect(workflowQuestion({stage_id:'n'}, {draft,run}).data.revision).toBeUndefined();
    expect(workflowQuestion({stage_id:'n'}, {draft,run:{...run,run_id:'other'}}).sessionId).toBe('');
    expect(workflowQuestion({stage_id:'n'}, {draft,run:{...run,metadata:{workspace_id:'other'}}}).sessionId).toBe('');
    const runtime = {job_id:'j',session_id:'s',owner:{user_id:'u',tenant_id:'t',workspace_id:'w'}} as RuntimeJob;
    for (const detail of [{user_id:'other'}, {tenant_id:'other'}]) {
      expect(taskQuestion({...task,workspace:{job_id:'j',...detail},runtime})?.sessionId).toBe('');
    }
    expect(taskQuestion({...task,status:'',workspace:{tracker_status:'failed'}})?.summary).toContain('失败');
  });
  it('bounds diagnostics and excludes private task details and stale errors', () => {
    const q = taskQuestion({...task,error:'读取失败 token=secret\n'+'x'.repeat(2600),
      workspace:{job_id:'jj',run_id:'r',resume_command:'do-not-send',input_snapshot:{value:'private'}}})!;
    expect(q.data).toMatchObject({job_id:'jj',task_id:'j',run_id:'r',updated_at:'2026-01-01'});
    expect(JSON.stringify(q)).not.toMatch(/secret|do-not-send|private/);
    expect(String(q.data.error).length).toBeLessThan(330);
    const success = taskQuestion({...task,status:'completed',error:'past failure'})!;
    expect(success.label).toBe('询问此任务');
    expect(success.data.error).toBeUndefined();
  });
});
