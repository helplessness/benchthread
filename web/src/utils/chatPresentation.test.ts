import { describe, expect, it } from 'vitest';

import type { Message } from '../stores/session';
import { chatRunDirectory, isSubmissionReceipt, goalElapsedLabel, markRecoveredWorkflowMessages, presentChatTurns, processElapsedLabel, taskStepTitle, toolElapsedLabel } from './chatPresentation';

const message = (id: string, role: Message['role'], content: string): Message => ({
  id,
  role,
  content,
});

describe('chat presentation', () => {
  it('streams a tool-free image answer in place without finishing the turn or exposing other drafts', () => {
    const user = message('u', 'user', '请读图');
    const draft = {...message('a', 'assistant', '图中有'), presentation: 'image_answer'};
    const [live] = presentChatTurns([user, draft], true);
    expect(live.running).toBe(true);
    expect(live.result?.content).toBe('图中有');
    expect(live.processMessages).toHaveLength(0);
    const tool = {tool_name:'look_at', arguments:{}, state:'completed' as const, call_id:'inspect'};
    const [saving] = presentChatTurns([user, {...draft, tool_calls:[tool]}], true);
    expect(saving.result?.id).toBe(draft.id);
    expect(saving.processMessages[0].tool_calls).toEqual([tool]);
    expect(presentChatTurns([user, {...draft, presentation: 'model_output'}], true)[0].result).toBeUndefined();
    expect(presentChatTurns([user, draft, message('b', 'assistant', '')], true)[0].result).toBeUndefined();
    expect(presentChatTurns([user, {...draft, presentation: 'final'}], false)[0].result?.id).toBe('a');
  });

  it('shows relay messages inline without duplicating the run or its earlier tool receipts', () => {
    const call = (call_id: string) => ({tool_name:'read', call_id, arguments:{}, state:'completed' as const});
    const source = {side_chat_source: {session_id:'side', title:'更正'}};
    const turns = presentChatTurns([
      {...message('optimistic','user','查模板'), metadata:{model_call_user_id:'canonical'}},
      {...message('a','assistant',''), tool_calls:[call('a')]},
      {...message('relay','user','换模板'), metadata:{...source, guidance:{target_turn_id:'turn-canonical'}}},
      {...message('result','assistant','新结果'), tool_calls:[call('a'), call('c')]},
      {...message('saved','user','空闲留言'), metadata:source},
    ], false);
    expect(turns.map(turn=>turn.user?.id)).toEqual(['optimistic', 'relay', 'saved']);
    expect(turns.flatMap(turn=>turn.processMessages.flatMap(m=>m.tool_calls?.map(c=>c.call_id) || []))).toEqual(['a','c']);
    expect(chatRunDirectory(turns, '', 'all')).toMatchObject([{id:'optimistic',status:'completed'}]);
    expect(chatRunDirectory(turns, '换模板 新结果', 'all')).toHaveLength(1);
  });

  it('uses the terminal state of each turn even if the assistant sent a generic reply', () => {
    const turns = presentChatTurns([
      message('first', 'user', '查资料'),
      { ...message('reply1', 'assistant', '未能继续'), metadata: { outcome_status: 'blocked' } },
      { ...message('second', 'user', '复核'), metadata: { outcome_status: 'partial' } },
      message('reply2', 'assistant', '初步结果'),
      message('third', 'user', '重新计算'),
      { ...message('reply3', 'assistant', '有待补充'), metadata: { outcome_status: 'failed' } },
      { ...message('fourth', 'user', '停止'), metadata: { outcome_status: 'cancelled' } },
    ], false);
    expect(chatRunDirectory(turns, '', 'all').map(row => row.status)).toEqual(['interrupted', 'failed', 'partial', 'blocked']);
    expect(chatRunDirectory(turns, '', 'failed').map(row => row.id)).toEqual(['third', 'first']);
    expect(chatRunDirectory(turns, '', 'interrupted').map(row => row.id)).toEqual(['fourth']);
    const reply = turns[1].result!;
    reply.verification = {verification_status: 'PARTIAL', confidence: .4, advisory: true, delivery_state: 'modification_requested'};
    expect(chatRunDirectory(turns, '复核', 'all')[0].status).toBe('revision_requested');
    reply.verification.delivery_state = 'accepted';
    expect(chatRunDirectory(turns, '复核', 'all')[0].status).toBe('completed');
  });

  it('presents an accepted station submission without rating the unfinished computation', () => {
    const reply: Message = { ...message('ack', 'assistant', '任务已受理'), metadata: { outcome_status: 'blocked' },
      verification: { validator: 'terminal_fallback', verification_status: 'UNVERIFIED', confidence: 0 } };
    const tool: Message = { ...message('action', 'assistant', ''), tool_calls: [{
      tool_name: 'mcp_job-protocol-mcp_submit_job', arguments: {}, state: 'completed',
      metadata: { accepted_async: true, execution_id: 'exec-' + 'a'.repeat(32) },
    }] };
    const [turn] = presentChatTurns([message('a','user','提交'), tool, reply], false);
    expect(isSubmissionReceipt(turn)).toBe(true);
    expect(chatRunDirectory([turn], '', 'all')[0].status).toBe('submitted');
    expect(turn.result?.verification?.confidence).toBe(0);
    expect(isSubmissionReceipt({ ...turn, processMessages: [] })).toBe(false);
    turn.result!.verification!.needs_user_confirmation = true;
    expect(isSubmissionReceipt(turn)).toBe(false);
  });

  it('keeps failures visible on unverified legacy replies without overriding successful recovery', () => {
    const turns = presentChatTurns([
      message('user', 'user', '读取'),
      { ...message('call', 'assistant', ''), tool_calls: [{ tool_name: 'read', state: 'error', arguments: {} }] },
      { ...message('reply', 'assistant', '未能读取'), verification: { verification_status: 'UNVERIFIED', confidence: 0 } },
    ], false);
    expect(chatRunDirectory(turns, '', 'all')[0].status).toBe('failed');
    turns[0].result!.metadata = { outcome_status: 'completed' };
    expect(chatRunDirectory(turns, '', 'all')[0].status).toBe('completed');
  });

  it('formats goal durations without a live clock or invalid time labels', () => {
    expect(goalElapsedLabel(.3)).toBe('不到 1 秒');
    expect(goalElapsedLabel(59.9)).toBe('1 分');
    expect(goalElapsedLabel(3662)).toBe('1 小时 1 分 2 秒');
    for (const bad of [undefined, -1, NaN, Infinity]) expect(goalElapsedLabel(bad)).toBe('');
  });

  it('formats complete timings without summing parallel tasks or inventing missing times', () => {
    const a = {start_time: 1700000000, end_time: 1700000002};
    const b = {start_time: 1700000001850, end_time: 1700000002100};
    expect(toolElapsedLabel(b)).toBe('250 ms');
    expect(processElapsedLabel([{tool:b},{tool:a}])).toBe('2.1 s');
    expect(processElapsedLabel([{tool:a},{tool:{}}])).toBe('');
    expect(toolElapsedLabel({start_time: 7, end_time: 5})).toBe('');
    expect(taskStepTitle({tool_name:'task',arguments:{description:'核对记录',prompt:'内部内容'}})).toBe('核对记录');
    expect(taskStepTitle({tool_name:'task',arguments:{prompt:'内部内容'}})).toBe('');
  });
  it('shows the full goal report as the result rather than the checkpoint summary', () => {
    const report = '1. First option — measured\n2. Second option — supporting evidence\n3. Third option — not yet verified';
    const request = {...message('goal', 'user', 'Internal goal continuation'), presentation: 'async_hidden_prompt' as const};
    const checkpoint = {...message('checkpoint', 'assistant', ''), presentation: 'commentary' as const,
      tool_calls: [{tool_name: 'goal_checkpoint', arguments: {state: 'complete'}, state: 'completed' as const}]};
    const [turn] = presentChatTurns([
      request, checkpoint, message('checkpoint-result', 'tool', 'One result was directly verified'),
      message('report', 'assistant', report),
    ], false);
    expect(turn.result).toMatchObject({id: 'report', content: report});
    expect(turn.processMessages.map(item => item.id)).toEqual(['checkpoint', 'checkpoint-result']);
  });

  it('keeps a failed delegation visible after a reply, then recognizes successful retries', () => {
    const task = (id: string, status: string): Message => ({ ...message(id, 'assistant', ''), tool_calls: [{
      tool_name: 'task', call_id: id, arguments: {}, state: 'completed', metadata: {result_status: status},
    }] });
    const turns = presentChatTurns([
      message('one', 'user', '委派检查'), task('t1', 'failed'), message('a1', 'assistant', '未获得答案'),
      message('two', 'user', '再试一次'), task('t2', 'failed'), task('t3', 'completed'), message('a2', 'assistant', '完成'),
      message('three', 'user', '同时检查两项'), task('t4', 'partial'), message('a3', 'assistant', '收到一项'),
      message('four', 'user', '随后停止'), task('t5', 'cancelled'), message('a4', 'assistant', '已停止'),
      message('five', 'user', '继续原任务'), task('t6', 'blocked'), message('a5', 'assistant', '无法恢复'),
      message('six', 'user', '继续检查'), task('t7', 'awaiting_input'), message('a6', 'assistant', '等待答复'),
    ], false);
    expect(chatRunDirectory(turns, '', 'all').map(row => row.status)).toEqual([
      'delegation_awaiting_input', 'delegation_blocked', 'delegation_cancelled', 'delegation_partial', 'completed', 'delegation_failed',
    ]);
    expect(chatRunDirectory(turns, '', 'failed').map(row => row.id)).toEqual(['five', 'one']);
    expect(chatRunDirectory(turns, '', 'interrupted').map(row => row.id)).toEqual(['four']);
  });

  it('indexes failed background results after the task was accepted', () => {
    const calls = ['task', 'task_wait'].map((tool_name, i): Message => ({
      ...message(String(i), 'assistant', ''), tool_calls: [{
        tool_name, call_id: String(i), arguments: {}, state: 'completed',
        metadata: {status: i ? 'failed' : 'running'},
      }],
    }));
    const turns = presentChatTurns([
      message('user', 'user', '后台检查'), ...calls, message('answer', 'assistant', '后台检查失败'),
    ], false);
    expect(chatRunDirectory(turns, '', 'failed').map(row => row.status)).toEqual(['delegation_failed']);
  });

  it('indexes instructions once and keeps terminal filters scoped to the turn', () => {
    const turns = presentChatTurns([
      {...message('first', 'user', '比对\n结构'), created_at: 1794355200},
      {...message('retry', 'assistant', ''), tool_calls: [{ tool_name: 'read', arguments: {}, state: 'error' }]},
      message('answer', 'assistant', '复核成功'),
      {...message('notice', 'assistant', '后台结果'), presentation: 'async_completion'},
      message('second', 'user', '运行第二次'),
      message('failure', 'assistant', '发生错误: 模型不可用'),
      message('third', 'user', '运行第三次'),
      message('cancelled', 'assistant', '部分回复\n\n[已中止]'),
      message('fourth', 'user', '运行第四次'),
    ], true);
    expect(chatRunDirectory(turns, '', 'all').map(row => [row.id, row.index, row.status])).toEqual([
      ['fourth', 4, 'running'], ['third', 3, 'interrupted'], ['second', 2, 'failed'], ['first', 1, 'completed'],
    ]);
    expect(chatRunDirectory(turns, '比对 成功', 'all')[0]).toMatchObject({ id: 'first', summary: '比对 结构', timestamp: 1794355200 });
    expect(chatRunDirectory(turns, '模型', 'failed').map(row => row.id)).toEqual(['second']);
    expect(chatRunDirectory(turns, '', 'interrupted').map(row => row.id)).toEqual(['third']);
    expect(chatRunDirectory(turns, '后台结果', 'all')).toEqual([]);
  });

  it('uses recorded tool start time for older turns without message timestamps', () => {
    const turns = presentChatTurns([
      message('legacy', 'user', '历史指令'),
      {...message('tool', 'assistant', ''), tool_calls: [
        {tool_name: 'read', arguments: {}, state: 'completed', start_time: 1794355210},
        {tool_name: 'write', arguments: {}, state: 'completed', start_time: 1794355200000},
      ]},
      message('final', 'assistant', '结果'),
      message('unknown', 'user', '没有时间'),
    ], false);
    expect(chatRunDirectory(turns, '', 'all').map(row => row.timestamp)).toEqual([undefined, 1794355200000]);
  });
  it('marks a recovered historical failure without mutating stored messages', () => {
    const blocked = message('workflow-status:wf-a:blocked:report:1', 'assistant', '处理暂时已阻塞。');
    const completed = message('workflow-status:wf-a:completed:none:0', 'assistant', '报告');
    const projected = markRecoveredWorkflowMessages([blocked, completed]);
    expect(projected[0].content).toContain('历史阻塞（已恢复）');
    expect(projected[0].content).toContain('查看当时的阻塞详情');
    expect(projected[1]).toBe(completed);
    expect(blocked.content).toBe('处理暂时已阻塞。');
  });

  it('does not hide a current failure, another run, or a rerun failure', () => {
    const a = message('workflow-status:wf-a:blocked:report:1', 'assistant', '阻塞 A');
    const b = message('workflow-status:wf-b:completed:none:0', 'assistant', '完成 B');
    expect(markRecoveredWorkflowMessages([a, b])[0]).toBe(a);
    const completed = message('workflow-status:wf-a:completed:none:0', 'assistant', '完成 A');
    const failed = message('workflow-status:wf-a:blocked:report:2', 'assistant', '重跑失败');
    expect(markRecoveredWorkflowMessages([a, completed, failed])).toEqual([a, completed, failed]);
  });

  it('separates completed process messages from the final result', () => {
    const turns = presentChatTurns([
      message('u1', 'user', '分析 PDF'),
      message('s1', 'system', '正在读取文件'),
      message('t1', 'tool', '表格提取完成'),
      message('a1', 'assistant', '最终 JSON'),
    ], false);

    expect(turns).toHaveLength(1);
    expect(turns[0].processMessages.map((item) => item.id)).toEqual(['s1', 't1']);
    expect(turns[0].result?.content).toBe('最终 JSON');
    expect(turns[0].running).toBe(false);
  });

  it('keeps the current assistant output inside the live process while running', () => {
    const turns = presentChatTurns([
      message('u1', 'user', '分析 PDF'),
      message('s1', 'system', '正在读取文件'),
      message('a1', 'assistant', '正在整理表格'),
    ], true);

    expect(turns[0].result).toBeUndefined();
    expect(turns[0].processMessages.map((item) => item.id)).toEqual(['s1', 'a1']);
    expect(turns[0].running).toBe(true);
  });

  it('moves final-answer tool calls into the collapsed process group', () => {
    const final = message('a1', 'assistant', '完成');
    final.tool_calls = [{
      tool_name: 'read',
      arguments: { path: 'paper.pdf' },
    }];

    const turns = presentChatTurns([message('u1', 'user', '读取'), final], false);

    expect(turns[0].result?.tool_calls).toBeUndefined();
    expect(turns[0].processMessages).toHaveLength(1);
    expect(turns[0].processMessages[0].tool_calls?.[0].tool_name).toBe('read');
  });

  it('does not replay legacy process notes as public narration', () => {
    const final = message('a1', 'assistant', '完成');
    final.process_notes = [{
      id: 'note-1',
      phase: 'model_wait',
      message: '已准备工具，正在等待模型选择下一步',
      timestamp: 1,
    }];

    const turns = presentChatTurns([message('u1', 'user', '分析'), final], false);

    expect(turns[0].result?.process_notes).toBeUndefined();
    expect(turns[0].processMessages).toHaveLength(0);
  });

  it('keeps public commentary in the process timeline instead of selecting it as final', () => {
    const commentary = message(
      'commentary-1',
      'assistant',
      '现有信息还不足，我先读取配置确认真正的入口。',
    );
    commentary.presentation = 'commentary';

    const turns = presentChatTurns([
      message('u1', 'user', '检查配置'),
      commentary,
      message('a1', 'assistant', '已经确认入口并完成修复。'),
    ], false);

    expect(turns[0].processMessages.map((item) => item.id)).toContain('commentary-1');
    expect(turns[0].result?.id).toBe('a1');
  });

  it('merges workflow narration into the same user turn commentary timeline', () => {
    const user = message('u-workflow', 'user', '开始');
    const ordinary = message('commentary-ordinary', 'assistant', '先核对输入。');
    ordinary.presentation = 'commentary';
    const workflow = message('workflow-run:narration', 'assistant', '工作流补充了证据。');
    workflow.presentation = 'workflow_narration';
    const final = message('final-workflow', 'assistant', '已完成。');

    const turns = presentChatTurns([user, ordinary, workflow, final], false);

    expect(turns).toHaveLength(1);
    expect(turns[0].processMessages.map((item) => item.id)).toEqual([
      'commentary-ordinary',
      'workflow-run:narration',
    ]);
    expect(turns[0].result?.id).toBe('final-workflow');
  });

  it('keeps workflow narration in the active turn while the workflow is running', () => {
    const narration = message(
      'workflow-stage-progress:run-1:research:1',
      'assistant',
      '我开始处理“信息收集”（第 1/3 步）。',
    );
    narration.presentation = 'workflow_narration';

    const turns = presentChatTurns([
      message('u1', 'user', '开始运行流程'),
      message('a1', 'assistant', '已经创建运行实例。'),
      narration,
    ], true);

    expect(turns).toHaveLength(1);
    expect(turns[0].result).toBeUndefined();
    expect(turns[0].processMessages.map((item) => item.id)).toEqual(['a1', narration.id]);
    expect(turns[0].running).toBe(true);
  });

  it('keeps the explicit async final visible when a completion notice arrives later', () => {
    const asyncFinal = message(
      'async-answer',
      'assistant',
      'Round1 已完成，Run ID: run-1，Top 12 候选如下。',
    );
    asyncFinal.presentation = 'async_final';

    const completion = message(
      'msg-async-continuation-LOCAL-1',
      'assistant',
      '[Symphony:LOCAL-1]\nEvolvePro 异步任务已完成。',
    );
    completion.presentation = 'async_completion';

    const turns = presentChatTurns([
      message('u1', 'user', '运行 EvolvePro'),
      asyncFinal,
      completion,
    ], false);

    expect(turns.find((turn) => turn.result?.id === 'async-answer')?.result?.content)
      .toContain('Top 12');
    expect(turns[turns.length - 1]?.result?.id).toBe('msg-async-continuation-LOCAL-1');
  });

  it('does not let a same-session completion replace a newer user answer', () => {
    const completion = message(
      'msg-async-continuation-LOCAL-2',
      'assistant',
      '[Symphony:LOCAL-2]\n后台任务已完成。',
    );
    completion.presentation = 'async_completion';

    const turns = presentChatTurns([
      message('u1', 'user', '提交异步任务'),
      message('a1', 'assistant', '任务已受理。'),
      message('u2', 'user', '解释一下当前配置'),
      message('a2', 'assistant', '当前配置使用隔离执行环境。'),
      completion,
    ], false);

    const newerTurn = turns.find((turn) => turn.user?.id === 'u2');
    expect(newerTurn?.result?.id).toBe('a2');
    expect(newerTurn?.result?.content).toContain('隔离执行环境');
    expect(turns[turns.length - 1]?.result?.id).toBe('msg-async-continuation-LOCAL-2');
    expect(turns[turns.length - 1]?.user).toBeUndefined();
  });

  it('keeps scheduled notifications independent of live and completed answers', () => {
    const question = message('u', 'user', '普通问题');
    const answer = message('a', 'assistant', '普通回答');
    const legacy = message('scheduled-run-one', 'assistant', '第一次通知');
    const notice = message('scheduled-run-two', 'assistant', '第二次通知');
    notice.presentation = 'async_completion';
    const streaming = presentChatTurns([question, legacy, notice], true);
    expect(streaming.map(turn => turn.running)).toEqual([true, false, false]);
    expect(streaming.map(turn => turn.result?.id)).toEqual([undefined, legacy.id, notice.id]);
    for (const messages of [[question, legacy, answer, notice], [question, answer, legacy, notice]]) {
      const turns = presentChatTurns([...messages, message('u2', 'user', '下一轮')], true);
      expect(turns.map(turn => turn.result?.id)).toEqual(['a', legacy.id, notice.id, undefined]);
      expect(turns.map(turn => turn.running)).toEqual([false, false, false, true]);
      expect(turns[0].processMessages).toEqual([]);
      expect(turns[1].user).toBeUndefined();
    }
  });

  it('uses a hidden async prompt as a real turn boundary', () => {
    const hiddenPrompt = message(
      'async-prompt',
      'user',
      'Async Symphony issue finished: LOCAL-3.',
    );
    hiddenPrompt.presentation = 'async_hidden_prompt';
    const asyncFinal = message('async-final', 'assistant', '异步结果解读完成。');
    asyncFinal.presentation = 'async_final';

    const turns = presentChatTurns([
      message('u1', 'user', '新的普通问题'),
      message('a1', 'assistant', '普通问题回答。'),
      hiddenPrompt,
      asyncFinal,
    ], false);

    expect(turns.find((turn) => turn.user?.id === 'u1')?.result?.id).toBe('a1');
    expect(turns[turns.length - 1]?.result?.id).toBe('async-final');
  });

  it('uses an image-only assistant message as the final result', () => {
    const imageOnly = message('a1', 'assistant', '');
    imageOnly.content_blocks = [{
      type: 'image',
      asset_id: 'img_12345678',
      session_id: 'session-1',
      path: 'artifacts/figure.png',
      mime_type: 'image/png',
      size: 128,
      alt: 'Figure 1',
      caption: '论文图 1',
    }];

    const turns = presentChatTurns([message('u1', 'user', '展示图 1'), imageOnly], false);

    expect(turns[0].result?.id).toBe('a1');
    const block = turns[0].result?.content_blocks?.[0];
    expect(block?.type).toBe('image');
    expect(block?.type === 'image' ? block.path : '').toBe('artifacts/figure.png');
  });
});
