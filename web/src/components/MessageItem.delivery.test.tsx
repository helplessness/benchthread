import { renderToString } from 'solid-js/web';
import { beforeEach, expect, it, vi } from 'vitest';
import type { MessageVerification } from '../stores/session';

const state = vi.hoisted(() => ({sessionId:'', messages: [] as any[], counts: {} as Record<string, number>, running: false, turnRunning: false}));
beforeEach(() => {state.sessionId = ''; state.messages = []; state.counts = {}; state.running = false; state.turnRunning = false;});

vi.mock('../stores/session', () => ({ sessionStore: {
  currentSessionId: () => state.sessionId, messages: () => state.messages, isRunning: () => state.running,
  currentSession: () => ({task_runtime:{active_counts:state.counts}}),
  getSessionRuntimeState: () => ({deliveryTurnRunning:state.turnRunning, guidanceStatuses:{removed:'cancelled'}}),
  messageToolsCollapsePreference: () => undefined,
} }));
vi.mock('../api/client', () => ({hasActiveChatSocket: () => false}));
vi.mock('./MarkdownContent', () => ({default: (props: any) => <p data-file-side={props.sideSessionId}>{props.content}</p>}));
import MessageItem from './MessageItem';
import { buildFinalMessage } from './composer/messagePayload';

it('keeps sent images above the foldable text in history, including picture-only turns', () => {
  const files = ['上传 a.png', 'sketch-2.png'].map(name => ({
    id: name, name, mode: 'path' as const, path: 'upload/' + name,
  }));
  for (const prompt of ['', '请比较两幅图']) {
    const message = { id: 'with-images', role: 'user' as const, content: buildFinalMessage(prompt, files, []) };
    const html = renderToString(() => <MessageItem message={message}/>);
    expect(html.match(/class="chat-image-tile"/g)).toHaveLength(2);
    expect(html).not.toContain('### File:');
    expect(html).toContain('path=upload%2Fsketch-2.png');
    expect(message.content).toContain('### File: 上传 a.png');
    if (prompt) {
      expect(html.indexOf('sent-images')).toBeLessThan(html.indexOf('user-message-text'));
      expect(html).toContain(prompt);
    } else expect(html).not.toContain('user-message-text');
  }
});

it('shows a cancelled request without presenting it as still queued', () => {
  state.sessionId = 'current';
  const html = renderToString(() => <MessageItem message={{id:'note',role:'user',content:'稍后再看',
    metadata:{guidance:{mode:'queue',id:'removed'}}}}/>);
  expect(html).toContain('已取消');
  expect(html).toContain('排队消息');
  expect(html).not.toContain('下一轮排队');
});

it('keeps the delivery mode visible on identical user messages, including restored messages', () => {
  const render = (mode?: 'queue' | 'steer', applied_safe_point?: string) => renderToString(() =>
    <MessageItem message={{id:'note',role:'user',content:'请补充测试',
      metadata:mode ? {guidance:{mode,applied_safe_point}} : {}}}/>
  );
  expect(render()).not.toContain('data-guidance-message-status');
  for (const mode of ['queue', 'steer'] as const) {
    const sent = render(mode);
    const restored = render(mode, mode === 'queue' ? 'after_recovery' : 'after_tool_result');
    for (const html of [sent, restored]) {
      expect(html).toContain(`data-guidance-mode="${mode}"`);
      expect(html.match(/data-guidance-message-status/g)).toHaveLength(1);
      expect(html).not.toMatch(/display:\s*none[^>]*class="message-speaker/);
      expect(html).toContain(mode === 'queue' ? '排队' : '追加');
      expect(html).not.toContain(mode === 'queue' ? '追加' : '排队');
      expect(html).toContain('请补充测试');
    }
    expect(sent).toContain(mode === 'queue' ? '下一轮排队' : '本轮追加');
    expect(restored).toContain(mode === 'queue' ? '已开始' : '已应用');
    expect(restored).not.toContain('after_');
  }
});

it('shows missing tool evidence without a verification score or a change to the answer', () => {
  const note = '本轮未找到 read 的调用记录，相关操作尚未核实。';
  const message = {id:'receipt', role:'assistant' as const, content:'核对完成。', metadata:{unverified_tool_use:note}};
  const html = renderToString(() => <MessageItem message={message}/>);
  expect(html).toContain('缺少调用证据');
  expect(html).toContain(note);
  expect(message.content).toBe('核对完成。');
  expect(renderToString(() => <MessageItem message={{...message, metadata:{}}}/>)).not.toContain('缺少调用证据');
});

it('opens a specific pending Wiki proposal only in an actionable session', () => {
  const wiki_execution = {total:1, completed:1, failed:0, cancelled:0, proposal_id:'wiki-proposal-'+'a'.repeat(16)};
  const render = (actions:boolean) => renderToString(() => <MessageItem allowSessionActions={actions} message={{
    id:'wiki', role:'assistant', content:'已生成', metadata:{wiki_execution},
  }}/>);
  expect(render(true)).toContain('查看提案');
  expect(render(false)).not.toContain('查看提案');
});

it('shows receipt progress independently of real verification, including an explicit zero', () => {
  const wiki_execution = {total: 1, completed: 1, failed: 0, cancelled: 0};
  const render = (confidence?: number) => renderToString(() => <MessageItem message={{
    id:'wiki', role:'assistant', content:'提案待审核', metadata:{wiki_execution},
    verification:confidence === undefined ? undefined : {
      verification_status: confidence ? 'VERIFIED' : 'PARTIAL', confidence,
      criteria_total:2, criteria_passed:confidence ? 2 : 0,
    },
  }}/>);
  const receipt = render();
  expect(receipt).toContain('Wiki 任务执行情况');
  expect(receipt).toContain('已完成 1/1');
  expect(receipt).toContain('暂无综合评分');
  expect(receipt).not.toContain('data-verification-score-toggle');
  const graded = render(.95);
  expect(graded).toContain('已完成 1/1');
  expect(graded).toContain('已通过 2/2 项验收');
  expect(graded).toContain('95%');
  expect(graded).not.toContain('暂无综合评分');
  const zero = render(0);
  expect(zero).toContain('data-verification-score-toggle');
  expect(zero).toContain('部分验证');
  expect(zero).toMatch(/>0%[<]/);
});

it('keeps incomplete jobs distinct and ignores inconsistent counts and stage updates', () => {
  const render = (total: number, goal_stage_result = false) => renderToString(() => <MessageItem message={{
    id:'wiki-mixed', role:'assistant', content:'处理情况',
    metadata:{goal_stage_result, wiki_execution:{total,completed:1,failed:1,cancelled:1}},
  }}/>);
  expect(render(4)).toContain('已完成 1/4 · 1 项失败 · 1 项取消 · 1 项未确认完成');
  expect(render(2)).not.toContain('Wiki 任务执行情况');
  expect(render(4, true)).not.toContain('Wiki 任务执行情况');
});

it('folds complete measurement rows into a sortable table, leaving the original receipt available', () => {
  const card = (text: string, receipt = text) => renderToString(() => <MessageItem message={{
    id:'msg-async-continuation-LOCAL-run', role:'assistant', presentation:'async_completion',
    content:'[Symphony:LOCAL-run]\nplugin-' + 'a'.repeat(32) + '.grid_scan 异步任务已完成。\n任务状态: Done\n已回传结构化结果: ' + receipt,
    metadata:{tool_result_text:text, goal_receipt:'goal-1'},
  }}/>);
  const text = JSON.stringify({seed: 42, rows: [{T:2.1, Cv:0}, {Cv:1.823, T:2.2}]});
  const html = card(text);
  expect(html).toContain('查看计算数据');
  expect(html).toContain('grid_scan');
  expect(html).not.toContain('plugin-' + 'a'.repeat(32));
  expect(html).toContain('结果已回传当前目标');
  expect(html).not.toContain('>Done<');
  expect(html).toContain('job-result-table');
  expect(html).toContain('1.823');
  expect(html).toContain('查看原始 JSON');
  expect(html).toContain('查看目标进度');
  expect(html).not.toContain('继续此任务');
  expect(html).not.toContain('工具返回文本');
  expect(html).not.toMatch(/<details[^>]* open/);
  for (const bad of [text.slice(0, -1), '{"rows":[{"n":1},{"m":2}]}', '{"rows":[{"n":1e999}]}',
    '{"rows":[{"n":9007199254740993}]}', '{"rows":[{"n":{"raw":1}}]}',
    JSON.stringify({title:'大'.repeat(1500),rows:[{T:1}]})]) {
    expect(card(bad)).not.toContain('job-result-table');
    expect(card(bad)).toContain('工具返回文本');
  }
  expect(card(text, '部分结果')).not.toContain('job-result-table');
});

it('keeps the completion summary, shows short tool text literally and folds longer returns', () => {
  const card = (text?: string, summary = '处理成功') => renderToString(() => <MessageItem message={{
    id:'msg-async-continuation-test', role:'assistant', presentation:'async_completion',
    content:'[Symphony:test]\ntranslation 异步任务已完成。\n任务编号: test\n任务状态: Done\n结果摘要: ' + summary,
    metadata:{tool_result_text:text},
  }}/>);
  expect(card()).not.toContain('工具返回文本');
  const short = card('<b>译文</b>');
  expect(short).toContain('处理成功');
  expect(short).toContain('&lt;b>译文&lt;/b>');
  expect(short).not.toContain('展开文本');
  expect(card('译文', '{"content":[')).not.toContain('请打开原会话');
  for (const text of ['长'.repeat(300)+'末尾', '一\n二\n三\n四\n末尾']) {
    const html = card(text);
    expect(html).toMatch(/<details[^>]*><summary[^>]*>[\s\S]*?展开文本/);
    expect(html).toContain(text);
  }
});

it('opens the matching station result and only offers to continue a successful job', async () => {
  const {sessionStore} = await import('../stores/session');
  const identifier = 'exec-' + 'a'.repeat(32);
  const card = (state: string) => renderToString(() => <MessageItem message={{
    id:'msg-async-continuation-' + identifier, role:'assistant', presentation:'async_completion',
    content:'[Symphony:' + identifier + ']\n文本统计 异步任务已' + state + '。\n结果摘要: 本站已保存 statistics.json',
  }}/>);
  expect(card('完成')).not.toContain('查看完整结果');
  const current = vi.spyOn(sessionStore, 'currentSession').mockReturnValue({
    metadata: {async_completion_events: [{identifier}]},
  } as any);
  try {
    const success = card('完成');
    expect(success).toContain('查看完整结果');
    expect(success).toContain('继续此任务');
    expect(success).toContain('statistics.json');
    const reply = (id: string) => renderToString(() => <MessageItem message={{
      id:'resume', role:'user', content:'继续异步任务 ' + id + '。',
    }}/>);
    expect(reply(identifier)).toContain('继续分析这次任务的结果');
    expect(reply(identifier)).not.toContain(identifier);
    expect(reply('another')).toContain('继续异步任务 another。');
    for (const state of ['失败', '取消']) {
      const other = card(state);
      expect(other).toContain('查看任务详情');
      expect(other).not.toContain('继续此任务');
    }
  } finally {
    current.mockRestore();
  }
});

it('links a shortened local receipt to its full result without calling the completed task broken', () => {
  const identifier = 'LOCAL-2026122811070245';
  const card = (id: string) => renderToString(() => <MessageItem message={{
    id, role:'assistant', presentation:'async_completion',
    content:'[Symphony:' + identifier + ']\n统计 异步任务已完成。\n结果摘要: {"content":[',
  }}/>);
  const receipt = card('msg-async-continuation-' + identifier);
  expect(receipt).toContain('查看完整结果');
  expect(receipt).toContain('打开完整结果查看详情');
  expect(receipt).not.toContain('摘要不完整');
  expect(card('other')).not.toContain('查看完整结果');
});

it('offers workspace file actions only for validated paths in the host completion header', () => {
  const card = (path: string) => renderToString(() => <MessageItem message={{
    id:'receipt', role:'assistant', presentation:'async_completion',
    content:'[Symphony:test]\ndocking 异步任务已完成。\n任务编号: test\n任务状态: Done\n已回传的工作区文件: ' + JSON.stringify([path]) + '\n结果摘要: 完成',
  }}/>);
  expect(card('artifacts/jobs/one/art-' + 'a'.repeat(32) + '-poses.sdf.gz').replace(/<!--.*?-->/g, '')).toMatch(/<button[^>]*>poses\.sdf\.gz · 查看文件<\/button>/);
  expect(card('artifacts/jobs/../outside')).not.toContain('· 查看文件');
});

const verification = {advisory:true, verification_status:'PARTIAL' as const, confidence:.23,
  criteria_total:2, criteria_passed:0, criteria_failed:1, criteria_unverified:1,
  findings:[{status:'failed' as const,title:'报告完整性',reason:'报告缺少计算依据'}]};

it('labels only the goal delivery, separately from ordinary scores and intermediate results', () => {
  const render = (metadata = {}) => renderToString(() => <MessageItem message={{
    id:'goal',role:'assistant',content:'完成报告',metadata,
    verification:{advisory:true,verification_status:'VERIFIED',confidence:.987,criteria_total:1,criteria_passed:1},
  }}/>);
  const goal_completion = {verified:true,elapsed_seconds:18.37};
  const delivered = render({goal_completion});
  expect(delivered).toContain('目标模式已完成');
  expect(delivered).toContain('18 秒');
  expect(delivered).toContain('99%');
  expect(render()).not.toContain('目标模式已完成');
  expect(render({goal_completion,goal_stage_result:true})).not.toContain('目标模式已完成');
  const unverified = render({goal_completion:{verified:false}});
  expect(unverified).toContain('目标模式已结束 · 未验收');
  expect(unverified).not.toContain('总用时');
});

it('opens a final result body for an interactive result even without assistant text', () => {
  const html = renderToString(() => <MessageItem message={{id:'directory',role:'assistant',content:''}}
    renderResultContent={() => <button type="button">下载到工作区</button>}/>);
  expect(html).toMatch(/data-message-result-body[\s\S]*?最终结果[\s\S]*?下载到工作区/);
});

it('folds optional actions and explanations into the advisory details', () => {
  const html = renderToString(() => <MessageItem latestAssistantMessageId="result"
    message={{id:'result',role:'assistant',content:'已有结果',verification}}/>);
  expect(html).toContain('aria-expanded="false"');
  expect(html).toContain('答复参考置信度');
  expect(html).toContain('计算指标和科研结论需单独核实');
  expect(html).toMatch(/<div[^>]*id="verification-actions-result"[^>]*\shidden[\s>]/);
  expect(html).toContain('1项需要修改');
  expect(html).toContain('接受当前结果并完成');
  expect(html).toContain('要求修改');
  expect(html).toContain('23%');
  expect(html).not.toContain('报告缺少计算依据');
  expect(html).not.toContain('重试上限');
  expect(html).not.toContain('证明等级');
});

it('keeps unscored terminal results distinct from actual verification and required actions', () => {
  const fallback = { verification_status: 'UNVERIFIED' as const, validator: 'terminal_fallback' as const,
    confidence: .5, findings: [], user_confirmed: false, needs_user_confirmation: false };
  const render = (value: MessageVerification) =>
    renderToString(() => <MessageItem latestAssistantMessageId="answer"
      message={{id:'answer', role:'assistant', content:'核对完成。', verification:value}}/>);
  const simple = render(fallback);
  expect(simple).toContain('结果未独立验证');
  expect(simple).not.toMatch(/50%|综合评分|data-verification-score-toggle/);
  expect(simple).toContain('核对完成。');
  const required = render({...fallback, needs_user_confirmation:true});
  expect(required).toContain('用户确认');
  expect(required).toContain('未验证');
  expect(required).not.toContain('50%');
  const graded = render({...fallback, validator:'deterministic', verification_status:'PARTIAL',
    criteria_total:2, criteria_passed:1});
  expect(graded).toContain('50%');
  expect(graded).toContain('综合评分');
  expect(fallback.confidence).toBe(.5);
});

it('keeps required confirmation visible when the score details are collapsed', () => {
  const html = renderToString(() => <MessageItem latestAssistantMessageId="result"
    message={{id:'result',role:'assistant',content:'待确认',verification:{
      ...verification,advisory:false,needs_user_confirmation:true,
    }}}/>);
  expect(html).toContain('综合评分');
  expect(html).toContain('aria-expanded="false"');
  expect(html).toContain('用户确认');
  expect(html).toContain('重试上限');
  expect(html).not.toMatch(/<div[^>]*id="verification-actions-result"[^>]*\shidden/);
});

it('uses side permissions and delivery state even when the parent is running', () => {
  state.running = true;
  state.sessionId = 'main';
  state.messages = [{id:'parent', role:'assistant', content:'主会话'}];
  const user = {id:'ask', role:'user' as const, content:'侧聊提问'};
  const wiki_execution = {total:1, completed:1, failed:0, cancelled:0, proposal_id:'wiki-proposal-'+'b'.repeat(16)};
  const answer = {id:'answer', role:'assistant' as const, content:'侧聊回复', verification, metadata:{wiki_execution}};
  const side = {sessionId:'s', parentId:'main', messages:[user,answer], running:false,
    isCurrent:() => true, submit:vi.fn(), refresh:vi.fn()};
  const html = renderToString(() => <>
    <MessageItem allowSessionActions={false} side={side} message={user} />
    <MessageItem allowSessionActions={false} side={side} latestAssistantMessageId="answer" message={answer} />
  </>);
  for (const action of ['编辑消息', '收藏与整理', '从此回答分支到新聊天']) {
    expect(html).toContain(`aria-label="${action}"`);
  }
  expect(html).toContain('接受当前结果并完成');
  expect(html).toContain('查看提案');
  expect(html).not.toContain('针对这条回复打开侧聊');
});

it('keeps historical files in the source side run without replaying its approvals in a fork', () => {
  state.sessionId = 'branch';
  const historical = renderToString(() => <MessageItem message={{id:'old', role:'assistant',content:'查看明细',
    metadata:{side_origin_id:'old-side',wiki_execution:{total:1,completed:1,failed:0,cancelled:0}}}}/>);
  expect(historical).toContain('data-file-side="old-side"');
  expect(historical).toContain('收藏与整理');
  expect(historical).not.toContain('查看待审核');
  const next = renderToString(() => <MessageItem message={{id:'new', role:'assistant',content:'新文件'}}/>);
  expect(next).not.toContain('data-file-side');
});

it('keeps read-only messages copyable without offering actions against the main session', () => {
  const html = renderToString(() => <>
    <MessageItem allowSessionActions={false} message={{id:'side-user', role:'user', content:'侧聊提问'}} />
    <MessageItem allowSessionActions={false} latestAssistantMessageId="side-assistant"
      message={{id:'side-assistant', role:'assistant', content:'侧聊回复', verification}} />
  </>);
  expect(html).toContain('侧聊提问');
  expect(html).toContain('侧聊回复');
  expect(html).toContain('复制消息');
  expect(html).toContain('复制回答');
  for (const action of ['编辑消息', '接受当前结果并完成', '要求修改', '从此回答分支到新聊天', '针对这条回复打开侧聊']) {
    expect(html).not.toContain(action);
  }
});

it('keeps the delivered answer actionable after progress notices and during background calculation', () => {
  const message = {id:'result', role:'assistant' as const,content:'已交付',verification};
  state.messages = [message, {id:'notice',role:'assistant',presentation:'async_completion',content:'任务进度'}];
  state.counts = {waiting_external:1, running:1};
  state.running = true;
  const html = renderToString(() => <MessageItem latestAssistantMessageId="notice" message={message}/>);
  expect(html).toContain('接受当前结果并完成');
  expect(html.match(/<button[^>]*>接受当前结果并完成/)?.[0]).not.toMatch(/\sdisabled(?:[=\s>])/);
  expect(html).not.toContain('还有执行中的任务');
});

it('still disables acceptance during explicit human review or a generating turn', () => {
  for (const gate of ['review','turn']) {
    state.counts = gate === 'review' ? {waiting_review:1} : {};
    state.turnRunning = gate === 'turn';
    const html = renderToString(() => <MessageItem latestAssistantMessageId="result"
      message={{id:'result',role:'assistant',content:'已有结果',verification}}/>);
    expect(html.match(/<button[^>]*>接受当前结果并完成/)?.[0]).toMatch(/\sdisabled(?:[=\s>])/);
  }
});

it('does not offer an old answer after a new user request', () => {
  const message = {id:'result',role:'assistant' as const,content:'已有结果',verification};
  state.messages = [message,{id:'next',role:'user',content:'新的要求'}];
  const html = renderToString(() => <MessageItem latestAssistantMessageId="result" message={message}/>);
  expect(html).not.toContain('接受当前结果并完成');
});

it('does not describe nonexistent remaining checks when all seven named checks passed', () => {
  const html = renderToString(() => <MessageItem latestAssistantMessageId="result"
    message={{id:'result',role:'assistant',content:'已有结果',verification:{...verification,confidence:.86,
      criteria_total:7,criteria_passed:7,criteria_failed:0,criteria_unverified:0}}}/>);
  expect(html).toContain('86%');
  expect(html).toContain('7项检查通过，仍有内容需要核对');
  expect(html).toContain('接受当前结果并完成');
  expect(html).not.toContain('其余内容尚未核实');
});
it('removes both controls after acceptance without turning the result into verified', () => {
  const html = renderToString(() => <MessageItem latestAssistantMessageId="result"
    message={{id:'result',role:'assistant',content:'已有结果',verification:{...verification,delivery_state:'accepted'}}}/>);
  expect(html).toContain('已接受当前结果并完成');
  expect(html).toContain('部分验证');
  expect(html).toContain('23%');
  expect(html).not.toContain('要求修改');
  expect(html).not.toMatch(/<button[^>]*>接受当前结果并完成/);
});
