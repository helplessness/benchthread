import { renderToString } from 'solid-js/web';
import { beforeEach, expect, it, vi } from 'vitest';

const preferences = vi.hoisted(() => ({ collapsed: undefined as boolean | undefined }));
beforeEach(() => { preferences.collapsed = false; });

vi.mock('../stores/session', () => ({ sessionStore: {
  messages: () => [],
  currentSessionId: () => 'test',
  messageToolsCollapsePreference: () => preferences.collapsed,
  setMessageToolsCollapsed: vi.fn(),
} }));
vi.mock('../api/client', () => ({}));
vi.mock('./MessageItem', () => ({
  default: (props: any) => props.renderResultContent
    ? <article aria-label="最终结果"><p>{props.message.content}</p>{props.renderResultContent()}</article>
    : <p>{props.message.content}</p>,
  ToolCallItem: (props: any) => <span>{props.tool.tool_name}</span>,
}));
vi.mock('./MarkdownContent', () => ({ default: (props: any) => <p>{props.content}</p> }));
vi.mock('./BrowserLivePanel', () => ({ default: () => null }));
vi.mock('./composer/InteractionPanel', () => ({ default: () => null }));

import { MainChatTurn, MainProcessGroup } from './ChatView';
import { createDirectoryViews } from './ArtifactDirectoryCard';

it.each(['model_output', 'final'])('keeps %s visible without flashing answers inside action notes', presentation => {
  const render = (withTools: boolean) => renderToString(() => <MainChatTurn latestAssistantMessageId="answer" turn={{
    key: 'stream', running: true,
    processMessages: [
      ...withTools ? [{ id:'step',role:'assistant' as const,presentation:'commentary',content:'我先核对明细。' }] : [],
      { id:'answer',role:'assistant',presentation,content:'合计多记 6 张。',
        tool_calls: withTools ? [{ tool_name:'read',arguments:{},call_id:'1',state:'completed' }] : [] },
    ],
  }}/>);
  const bare = render(false);
  expect(bare).not.toMatch(/旁白内容|实时行动说明|最终结果/);
  expect(bare).toContain('合计多记 6 张。');
  const live = render(true);
  expect(live).toContain('运行工具');
  expect(live).toContain('我先核对明细。');
  expect(live.match(/合计多记/g)).toHaveLength(1);
  expect(live.indexOf('aria-label="正在回复"')).toBeGreaterThan(live.indexOf('旁白内容'));
  expect(live.indexOf('合计多记')).toBeGreaterThan(live.indexOf('aria-label="正在回复"'));
});

it('keeps the first response to a side correction readable after tool details collapse', () => {
  preferences.collapsed = true;
  const html = renderToString(() => <MainChatTurn latestAssistantMessageId="answer" turn={{
    key:'note', running:false, user:{id:'note',role:'user',content:'换模板',
      metadata:{side_chat_source:{session_id:'side',title:'模板'},guidance:{id:'steering'}}},
    processMessages:[
      {id:'first',role:'assistant',presentation:'commentary',content:'我会改读新模板。',
        tool_calls:[{tool_name:'read',call_id:'one',arguments:{},state:'completed'}]},
      {id:'next',role:'assistant',presentation:'commentary',content:'已核对。'},
    ], result:{id:'answer',role:'assistant',content:'新结果'},
  }}/>);
  expect(html.match(/我会改读新模板/g)).toHaveLength(1);
  expect(html.indexOf('我会改读新模板')).toBeLessThan(html.indexOf('运行工具'));
  expect(html).not.toContain('已核对。');
  expect(html).toContain('新结果');
});

it.each(['test', 'other'])('only links an existing side chat belonging to the selected parent (%s)', parent => {
  const html = renderToString(() => <MainChatTurn latestAssistantMessageId="" sideChats={[{
    session_id:'side',parent_session_id:parent,title:'侧边聊天 · 改进验收方法，私密信息'
  }]} turn={{
    key:'note',running:true,processMessages:[],user:{id:'note', role:'user',content:'更新验收标准',
      metadata:{side_chat_source:{session_id:'side', title:'讨论验收标准'}}},
  }}/>);
  expect(html).toContain(parent === 'test' ? '改进验收方法' : '讨论验收标准');
  expect(html).not.toContain('私密信息');
  expect(html).toContain('更新验收标准');
  expect(html).not.toContain('模型调用');
  expect(html.includes('<button')).toBe(parent === 'test');
});

it.each([
  ['partial', 'attention'], ['awaiting_input', 'attention'], ['failed', 'error'],
  ['blocked', 'error'], ['cancelled', 'interrupted'], ['completed', 'completed'],
])('renders the actual delegation outcome %s on the timeline', (status, state) => {
  const html = renderToString(() => <MainProcessGroup preferenceId="result" running={false}
    messages={[{ id: 'task-result', role: 'tool', content: '', tool_calls: [{
      tool_name: 'task', arguments: {}, state: 'completed', metadata: {scheduler_mode: 'swarm', result_status: status},
    }] }]} />);
  expect(html).toContain(`data-state="${state}"`);
});

it('keeps delegation failures and fallbacks visible when receipts are collapsed', () => {
  preferences.collapsed = true;
  const html = renderToString(() => <MainProcessGroup preferenceId="fallback" running={false}
    messages={[{ id: 'task-result', role: 'tool', content: '', tool_calls: [{
      tool_name: 'task', arguments: {}, state: 'error', metadata: {
        scheduler_mode: 'auto_swarm_builder', effective_scheduler_mode: 'swarm', status: 'failed',
      },
    }] }]} />);
  expect(html).toContain('自动群体构建 → 群体 · 失败');
  expect(html).not.toContain('aria-label="工具调用记录"');
});

it.each(['找到以下文件：', ''])('renders the Artifact directory inside the final result with or without a summary: %s', (summary) => {
  const output = JSON.stringify({ service_id: 'internal-service', directory: 'results',
    entries: [{ kind: 'file', path: 'results/report.csv', size: 12, artifact_id: 'internal-file' }], next_offset: null });
  const html = renderToString(() => <MainChatTurn latestAssistantMessageId="answer" turn={{
    key: 'browse', running: false,
    processMessages: [{ id: 'tool', role: 'tool', content: '',
      tool_calls: [{ tool_name: 'artifact_browse', arguments: {}, state: 'completed', output }] }],
    result: { id: 'answer', role: 'assistant', content: `${summary}\n${output}` },
  }}/>);
  const final = html.match(/<article[^>]+aria-label="最终结果"[\s\S]*?<\/article>/)?.[0];
  expect(final).toContain('下载 report.csv 到工作区');
  if(summary) expect(final).toContain(summary);
  expect(html.match(/aria-label="远端文件目录"/g)).toHaveLength(1);
  expect(html).not.toMatch(/internal-service|internal-file/);
});

it('keeps the selected page as the same tool moves from live work to the final answer', () => {
  const restore = createDirectoryViews();
  const cards: ReturnType<typeof restore>[] = [];
  const views: typeof restore = receipt => {
    const card = restore(receipt);
    cards.push(card);
    return card;
  };
  const original = {service_id:'papers',directory:'',entries:[],next_offset:null};
  const render = (running: boolean, callId: string) => renderToString(() =>
    <MainChatTurn latestAssistantMessageId="result" directoryViews={views} turn={{
      key:'first', running,
      processMessages:[{id:'tool',role:'tool',content:'',tool_calls:[{
        tool_name:'artifact_browse',call_id:callId,arguments:{},output:JSON.stringify(original),
      }]}],
      result:running ? undefined : {id:'result',role:'assistant',content:'完成'},
    }}/>);
  expect(render(true, 'a')).toContain('展开');
  const active = cards[0];
  active.remember();
  active.open[1](true);
  active.current[1]({...original, offset:10, name_prefix:'PM', entries:[
    {kind:'file',path:'PM-report.pdf',artifact_id:'version-two'},
  ]});
  active.query[1]('PM');
  const final = render(false, 'a');
  expect(final).toContain('第 11 项');
  expect(final).toContain('清除筛选');
  expect(final).toContain('下载 PM-report.pdf 到工作区');
  expect(render(false, 'b')).not.toContain('PM-report.pdf');
});

it('humanizes streamed and persisted commentary without rewriting source messages', () => {
  const message = { id: 'catalog', role: 'assistant' as const,
    content: '我调用 capability_catalog 确认工具；计算尚未提交。', presentation: 'commentary' };
  for (const running of [true, false]) {
    const html = renderToString(() => <MainProcessGroup
      preferenceId="catalog" running={running} messages={[message]} />);
    expect(html).not.toContain('capability_catalog');
    expect(html).toContain('查找可用能力');
    expect(html).toContain('计算尚未提交');
  }
  expect(message.content).toContain('capability_catalog');
});

it('renders narration and tools in separate expandable regions and hides template notes', () => {
  const html = renderToString(() => <MainProcessGroup
    preferenceId="turn-1"
    running={true}
    messages={[
      { id: 'first', role: 'assistant', content: '**第一步**：先确认输入', presentation: 'commentary' },
      { id: 'first', role: 'assistant', content: '**第一步**：先确认输入', presentation: 'commentary' },
      {
        id: 'stage', role: 'assistant', content: '第二步：发现配置缺失，调整检查路径', presentation: 'workflow_narration',
        tool_calls: [{ tool_name: 'read_config', call_id: 'read-1', arguments: {}, state: 'running' }],
        process_notes: [{ id: 'note', message: '模板过程摘要', timestamp: 1 }],
      },
      {
        id: 'result', role: 'assistant', content: '',
        tool_calls: [{ tool_name: 'read_config', call_id: 'read-1', arguments: {}, state: 'completed' }],
      },
    ]}
  />);
  expect(html.match(/行动说明/g)).toHaveLength(1);
  expect(html).toContain('先确认输入');
  expect(html).toContain('发现配置缺失，调整检查路径');
  expect(html).not.toMatch(/第一步|第二步|编排器/);
  expect(html).toContain('read_config');
  expect(html.match(/read_config/g)).toHaveLength(1);
  expect(html).toContain('运行工具');
  expect(html).toContain('运行工具 · 1');
  expect(html).toContain('process-disclosure-hint');
  expect(html.indexOf('运行工具')).toBeLessThan(html.indexOf('行动说明'));
  expect(html.match(/aria-expanded="true"/g)).toHaveLength(2);
  expect(html).not.toContain('模板过程摘要');
});

it.each([true, false])('defaults to tools folded and narration open (running=%s)', (running) => {
  preferences.collapsed = undefined;
  const html = renderToString(() => <MainProcessGroup
    preferenceId="defaults" running={running}
    messages={[{ id: 'step', role: 'assistant', content: '先确认输入', presentation: 'commentary',
      tool_calls: [{ tool_name: 'read_config', arguments: {}, state: 'running' }] }]}
  />);
  expect(html.indexOf('运行工具')).toBeLessThan(html.indexOf('行动说明'));
  expect(html.match(/aria-expanded="(true|false)"/g)).toEqual(['aria-expanded="false"', 'aria-expanded="true"']);
  expect(html).toContain('先确认输入');
  expect(html).not.toContain('read_config');
});

it('folds narration when the main turn has a result, preserving the final answer', () => {
  preferences.collapsed = undefined;
  const html = renderToString(() => <MainChatTurn latestAssistantMessageId="answer" turn={{
    key: 'completed', running: false,
    processMessages: [{id: 'step', role: 'assistant', content: '检查输入', presentation: 'commentary'}],
    result: {id: 'answer', role: 'assistant', content: '最终结果'},
  }}/>);
  expect(html).toContain('aria-expanded="false"');
  expect(html).not.toContain('检查输入');
  expect(html).toContain('最终结果');
});

it('bounds expanded tool and narration regions without truncating their contents', () => {
  const narration = Array.from({ length: 45 }, (_, i) => `旁白第 ${i + 1} 行`).join('\n');
  const html = renderToString(() => <MainProcessGroup preferenceId="scrolling" running={false}
    messages={[{id: 'long', role: 'assistant', content: narration, presentation: 'commentary',
      tool_calls: Array.from({length: 25}, (_, i) => ({tool_name: `tool_${i}`, call_id: `call_${i}`, arguments: {}, state: 'completed'}))}]}/>);
  expect(html).toContain('max-h-[min(36rem,60vh)]');
  expect(html).toContain('max-h-[min(25rem,60vh)]');
  expect(html.match(/overflow-y-auto overscroll-x-contain overscroll-y-auto/g)).toHaveLength(2);
  expect(html).toContain('aria-label="工具调用记录" tabindex="0"');
  expect(html).toContain('aria-label="旁白内容" tabindex="0"');
  expect(html).toContain('tool_24');
  expect(html).toContain('旁白第 45 行');
});

it('counts consecutive identical narration without counting duplicate snapshots or changing history', () => {
  const repeated = '我调用 enzyme_card_search 获取下一步需要的信息。';
  const messages = [
    { id: 'one', role: 'assistant' as const, content: repeated, presentation: 'commentary' },
    { id: 'one', role: 'assistant' as const, content: repeated, presentation: 'commentary' },
    { id: 'two', role: 'assistant' as const, content: repeated, presentation: 'commentary' },
    { id: 'three', role: 'assistant' as const, content: repeated, presentation: 'commentary' },
    { id: 'different', role: 'assistant' as const, content: '已找到证据，开始比较。', presentation: 'commentary' },
    { id: 'later', role: 'assistant' as const, content: repeated, presentation: 'commentary' },
  ];
  const before = JSON.stringify(messages);
  const html = renderToString(() => <MainProcessGroup preferenceId="repeated" running={true} messages={messages}/>);
  expect(html.match(/我调用 检索资料/g)).toHaveLength(2);
  expect(html).not.toContain('enzyme_card_search');
  expect(html).toContain('重复 3 次');
  expect(html).toContain('×3');
  expect(html).toContain('已找到证据，开始比较。');
  expect(JSON.stringify(messages)).toBe(before);
});

it('collapses repeated paragraphs inside batched tool narration as well as across messages', () => {
  const repeated = '我调用 enzyme_card_search 获取下一步需要的信息。';
  const html = renderToString(() => <MainProcessGroup preferenceId="batched" running={false}
    messages={Array.from({length: 4}, (_, i) => ({id: String(i), role: 'assistant' as const,
      presentation: 'commentary', content: Array(4).fill(repeated).join('\n\n')}))}/>);
  expect(html.match(/我调用 检索资料/g)).toHaveLength(1);
  expect(html).toContain('×16');
});

it('aligns user messages right and Agent replies/process left without replacing message content', () => {
  const html = renderToString(() => <MainChatTurn latestAssistantMessageId="answer" turn={{
    key: 'user-1', running: false,
    user: { id: 'user-1', role: 'user', content: '用户问题' },
    processMessages: [{ id: 'narration', role: 'assistant', content: '检查输入', presentation: 'commentary' }],
    result: { id: 'answer', role: 'assistant', content: 'Agent 回答' },
  }}/>);
  expect(html.replace(/<!--.*?-->/g, '')).toMatch(/main-chat-row--user[^>]*><p[^>]*>用户问题/);
  expect(html.match(/main-chat-row--agent/g)).toHaveLength(2);
  expect(html).toContain('检查输入');
  expect(html).toContain('Agent 回答');
});

it('keeps internal async prompts hidden in the new conversation layout', () => {
  const html = renderToString(() => <MainChatTurn latestAssistantMessageId="answer" turn={{
    key: 'internal', running: false, processMessages: [],
    user: { id: 'internal', role: 'user', content: '内部继续提示', presentation: 'async_hidden_prompt' },
    result: { id: 'answer', role: 'assistant', content: '可见答案' },
  }}/>);
  expect(html).not.toContain('内部继续提示');
  expect(html).not.toContain('main-chat-row--user');
  expect(html).toContain('可见答案');
});
