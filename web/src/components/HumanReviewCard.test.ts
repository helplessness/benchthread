import { describe, expect, it } from 'vitest';
import { readFileSync } from 'node:fs';
import { computationDetails, fileReviewDetails, needsNewPreview, reviewPhase, reviewReferences, reviewSummary } from './HumanReviewCard';
import { toolDisplayLabel } from '../utils/userFacingLabels';
import type { HumanReviewItem } from '../api/humanReview';
import { collectProcessTools, presentChatTurns } from '../utils/chatPresentation';
import type { Message } from '../stores/session';

const review = (extra: Partial<HumanReviewItem> = {}): HumanReviewItem => ({
  id:'r', identifier:'REVIEW-1', status:'pending_review', tool_server:'boltz-mcp', tool_name:'boltz_mcp_server', tool_args:{}, ...extra,
});

describe('human review presentation', () => {
  it('keeps legacy requests read-only and shows the approved run scope and receipt', () => {
    expect(reviewPhase(review({review_data:{boltz_research:{}}}))).toContain('重新申请');
    expect(needsNewPreview(review({review_data:{trigger:'experiment_run'}}))).toBe(true);
    expect(needsNewPreview(review())).toBe(false);
    const item = review({status:'approved', resume_status:'completed',
      review_data:{experiment_run:{research_experiment_id:'exp-1', source_protein_run_id:'r-1', revision:'hidden'}},
      resume_result:{started:false, approved_action:{status:'queued', identifier:'LOCAL-1'}}});
    expect(reviewPhase(item)).toContain('已受理');
    expect(reviewSummary(item)).toEqual([{label:'实验',value:'exp-1'},{label:'来源运行',value:'r-1'}]);
    const local = review({tool_name:'custom', tool_args:{count:3, labels:['draft']},
      review_data:{experiment_run:{supplied:['count','/private/secret','字段']}}});
    expect(reviewSummary(local)).toEqual([{label:'本次指定',value:'count、字段'}]);
  });

  it('explains a single file import using the resolved access and keeps the host destination out of chat', () => {
    const item = review({
      tool_server:'tcode-native', tool_name:'artifact_import', tool_args:{service_name:'spoofed',token:'secret'},
      review_data:{goal_tool_execution:{max_executions:1}, file_access:{read:'artifact:paper-files/pdf/论文.pdf',write:'/private/daily/imports/论文.pdf'}},
    });
    const file = fileReviewDetails(item)!;
    expect(file.action).toBe('批准本次导入');
    expect(file.rows).toEqual([{label:'来源服务',value:'paper-files'},{label:'远程文件',value:'pdf/论文.pdf'},{label:'保存到',value:'/private/daily/imports/论文.pdf'}]);
    expect(JSON.stringify(file)).not.toMatch(/spoofed|secret/);
    expect(JSON.stringify(reviewSummary(item))).not.toMatch(/private|secret|spoofed/);
    expect(fileReviewDetails({...item,tool_server:'untrusted'})).toBeUndefined();
    expect(fileReviewDetails({...item,tool_name:'artifact_browse'})).toBeUndefined();
    expect(toolDisplayLabel(item.tool_name)).toBe('导入远程文件');
  });
  it('describes a bounded read-only directory page without implying access to its contents', () => {
    const item = review({tool_server:'tcode-native',tool_name:'artifact_browse',tool_args:{offset:20,limit:12},
      review_data:{goal_tool_execution:{max_executions:1},file_access:{read:'artifact:service-1/'}}});
    expect(fileReviewDetails(item)).toMatchObject({path:'/',action:'批准本次查看',scope:expect.stringContaining('不读取文件内容')});
    expect(fileReviewDetails(item)?.rows[2]?.value).toBe('从第 21 项开始，最多 12 项');
    expect(fileReviewDetails({...item,tool_name:'artifact_import'})).toBeUndefined();
    expect(fileReviewDetails({...item,review_data:{}})).toBeUndefined();
    expect(toolDisplayLabel(item.tool_name)).toBe('查看远程目录');
    expect(toolDisplayLabel('mcp_paper-download-mcp_download_paper')).toBe('执行任务');
  });
  it('uses structured tool records even when the model only says a Chinese approval is needed', () => {
    const call = {tool_name:'mcp_job-protocol-mcp_submit_job', arguments:{}, metadata:{human_review_required:true,id:'r',identifier:'REVIEW-1'}};
    expect(reviewReferences([call, call, {...call,metadata:{}}])).toEqual([{reviewId:'r',reviewIdentifier:'REVIEW-1'}]);
  });
  it('keeps existing review cards mounted across chat snapshots and reloads changed references', () => {
    const call = (id: string, identifier: string) => ({
      tool_name:'artifact_browse', arguments:{}, metadata:{human_review_required:true, id, identifier},
    });
    const first = reviewReferences([call('a','A'), call('b','B')]);
    const updated = reviewReferences([call('b','B'), call('a','A'), call('c','C')], first);
    expect(updated[0]).toBe(first[1]);
    expect(updated[1]).toBe(first[0]);
    expect(updated[2].reviewId).toBe('c');
    expect(reviewReferences([call('a','new')], updated)[0]).not.toBe(first[0]);
    expect(reviewReferences([call('different','A')], updated)[0]).not.toBe(first[0]);
    expect(reviewReferences([], updated)).toEqual([]);
  });
  it('finds the review on a process tool message when the final answer has no tool calls', () => {
    const call = {tool_name:'mcp_job-protocol-mcp_submit_job',call_id:'call-review',arguments:{},state:'completed',metadata:{human_review_required:true,id:'r',identifier:'REVIEW-1'}};
    const messages = [
      {id:'u',role:'user',content:'核对输入并申请审核'},
      {id:'a',role:'assistant',content:'',tool_calls:[call]},
      {id:'t',role:'tool',content:'Human review required',tool_calls:[call]},
      {id:'f',role:'assistant',content:'这一步需要审核，审核完成后才能继续。'},
    ] as Message[];
    const turn = presentChatTurns(messages, false)[0];
    expect(turn.result?.tool_calls?.length || 0).toBe(0);
    expect(reviewReferences(collectProcessTools(turn.processMessages).map(entry => entry.tool))).toEqual([{reviewId:'r',reviewIdentifier:'REVIEW-1'}]);
    const chat = readFileSync(new URL('./ChatView.tsx', import.meta.url),'utf8');
    expect(chat).toContain('HumanReviewCard reference={reference}');
  });
  it('never labels approval or an enqueue failure as computation success', () => {
    expect(reviewPhase(review())).toBe('等待审核');
    expect(reviewPhase(review({status:'approved'}))).toContain('执行状态待确认');
    expect(reviewPhase(review({status:'approved', resume_status:'queued'}))).toBe('已批准，等待恢复');
    expect(reviewPhase(review({status:'approved', resume_status:'running'}))).toBe('已批准，等待恢复');
    expect(reviewPhase(review({status:'approved', resume_status:'running', resume_result:{started:true, native_tool_status:'running'}}))).toBe('已批准，操作已实际开始');
    expect(reviewPhase(review({status:'approved', resume_status:'skipped', resume_result:{reason:'goal_budget_exhausted'}}))).toContain('未执行');
    expect(reviewPhase(review({status:'approved',resume_status:'failed'}))).toContain('失败');
    expect(reviewPhase(review({status:'approved',resume_status:'skipped',
      resume_result:{reason:'review_model_unavailable'}}))).toContain('未提交');
    for (const resume_status of ['failed', 'skipped'] as const) {
      expect(reviewPhase(review({status:'approved',resume_status,
        resume_result:{reason:'review_resume_outcome_unknown'}}))).toContain('请勿重复提交');
    }
    expect(reviewPhase(review({status:'approved',resume_status:'completed',resume_result:{started:true,approved_action:{status:'queued'}}}))).toBe('审核已通过，任务已受理');
    expect(reviewPhase(review({status:'rejected'}))).toBe('已拒绝');
  });
  it('shows a compact typed summary for arbitrary tools and does not guess filenames', () => {
    const args = {file:'/host/private/U8.yaml', labels:['foo','secret'], batch:42, retry:false, optional:null,
      token:'secret', api_key:569, endpoint:'http://private', headers:{password:'secret'}};
    const item = review({tool_server:'unlisted', tool_name:'format_notes',tool_args:args});
    const rows = reviewSummary(item);
    expect(rows).toEqual([
      {label:'file',value:'文本'}, {label:'labels',value:'2 项'}, {label:'batch',value:'42'},
      {label:'retry',value:'false'}, {label:'optional',value:'null'}]);
    expect(reviewSummary(review({tool_args:args}))).toEqual(rows);
    expect(JSON.stringify(rows)).not.toMatch(/private|secret|U8.yaml|569/);
  });
  it('shows native operation outcomes separately from computation results', () => {
    expect(reviewPhase(review({status:'approved',execution_disposition:'revise_before_execute',
      resume_status:'queued',review_data:{goal_tool_execution:{}}}))).toBe('已要求修改，原操作未执行');
    expect(reviewPhase(review({status:'approved',resume_status:'skipped',
      resume_result:{reason:'revision_requested'}}))).toBe('已要求修改，原操作未执行');
    expect(reviewPhase(review({status:'approved',resume_result:{native_tool_status:'completed'}}))).toBe('已批准，操作已完成');
    expect(reviewPhase(review({status:'approved',resume_status:'failed',resume_result:{native_tool_status:'failed'}}))).toBe('已批准，但操作执行失败');
    expect(reviewPhase(review({status:'approved',resume_result:{native_tool_status:'cancelled'}}))).toBe('已批准，操作已取消');
    expect(reviewPhase(review({status:'pending_review',resume_result:{native_tool_status:'completed'}}))).toBe('等待审核');
  });
  it('keeps structured input literal and redacts addresses and nested secrets in computation details', () => {
    const args = {input_config:{count:3, input:'report.md',token:'private',path:'/private/doc', headers:{auth:'private'},
      values:[{password:'private'},'https://example.com/private','C:\\private\\file',false,0]}};
    const item = review({tool_args:args});
    expect(reviewSummary(item)).toEqual([{label:'input_config',value:'对象'}]);
    const details = computationDetails(item);
    expect(details).not.toContain('private');
    expect(JSON.parse(details).input_config).toMatchObject({count:3, input:'report.md'});
    expect(args.input_config.token).toBe('private');
  });
  it('refreshes on panel activation and keeps errors separate from an empty queue', () => {
    const panel = readFileSync(new URL('./HumanReviewPanel.tsx', import.meta.url),'utf8');
    expect(panel).toContain('[isActive(), sessionStore.currentSessionId()]');
    expect(panel).toContain('审核状态未知');
    expect(panel).toContain('sessionId !== sessionStore.currentSessionId()');
    expect(panel).toContain("selectedReview()?.status !== 'pending_review'");
  });
  it('bounds long requests and filters sensitive or invalid field names on stored reviews', () => {
    const tool_args = Object.fromEntries(Array.from({length:50}, (_,i) => ['key'+i, i]));
    expect(reviewSummary(review({tool_args})).slice(-1)[0]).toEqual({label:'其余参数', value:'38 项'});
    const item = review({review_data:{experiment_run:{supplied:['demo', 'auth', 'private_key','apiKey','x/y',11]}}});
    expect(reviewSummary(item)).toEqual([{label:'本次指定',value:'demo'}]);
  });
});
