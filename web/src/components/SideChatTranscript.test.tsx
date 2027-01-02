import { renderToString } from 'solid-js/web';
import { expect, it, vi } from 'vitest';
import type { Message } from '../stores/session';

const preferences = vi.hoisted(() => ({ collapsed: undefined as boolean | undefined }));
vi.mock('../stores/session', () => ({ sessionStore: {
  currentSessionId: () => 'parent',
  currentSession: () => ({workspace_id:'demo'}),
  messages: () => [],
  getSessionRuntimeState: () => ({guidanceStatuses: {received: 'applied', stopped: 'failed', waiting: 'claimed'}}),
  messageToolsCollapsePreference: () => preferences.collapsed,
  setMessageToolsCollapsed: vi.fn(),
} }));
vi.mock('../api/client', () => ({}));
vi.mock('./MessageItem', () => ({
  default: (props: { message: Message; allowSessionActions: boolean; side?: {sessionId: string} }) =>
    <div data-session-actions={String(props.allowSessionActions)} data-side={props.side?.sessionId}>{props.message.content}</div>,
  ToolCallItem: (props: { tool: { tool_name: string; output: string }; allowSessionActions: boolean }) =>
    <span data-session-actions={String(props.allowSessionActions)}>{`${props.tool.tool_name}:${props.tool.output}`}</span>,
}));
vi.mock('./MarkdownContent', () => ({ default: (props: any) => <p data-session-actions={String(props.allowSessionActions)}>{props.content}</p> }));
vi.mock('./StructuredContentBlocks', () => ({ default: (props: any) => <span data-session-actions={String(props.allowSessionActions)}/> }));
vi.mock('./BrowserLivePanel', () => ({ default: () => null }));
vi.mock('./composer/InteractionPanel', () => ({ default: () => null }));
vi.mock('./WikiActionCard', () => ({default: (props: any) =>
  <span data-wiki-side={props.side?.sessionId}>{props.action.proposal_id}</span>}));

import SideChatTranscript from './SideChatTranscript';

const messages: Message[] = [
  {id:'question',role:'user',content:'请检查输入'},
  {id:'narration',role:'assistant',content:'先读文件，再确认结果',presentation:'commentary',
    tool_calls:[{tool_name:'read',call_id:'read-1',arguments:{},state:'running'}]},
  {id:'tool-result',role:'tool',content:'文件内容',
    tool_calls:[{tool_name:'read',call_id:'read-1',arguments:{},state:'completed',output:'文件内容'}]},
  {id:'old-tool',role:'tool',content:'旧格式工具结果'},
  {id:'answer',role:'assistant',content:'输入已确认'},
];

it('uses one shared narration/tool group per turn, with user on the right and Agent on the left', () => {
  preferences.collapsed = false;
  const html = renderToString(() => <SideChatTranscript messages={messages} running={false} sessionId="side-one" parentId="parent" />);
  expect(html.match(/行动说明/g)).toHaveLength(1);
  expect(html.match(/运行工具/g)).toHaveLength(1);
  expect(html.match(/read:文件内容/g)).toHaveLength(1);
  expect(html).toContain('工具输出:旧格式工具结果');
  expect(html).toContain('main-chat-row--user');
  expect(html).not.toContain('>你<');
  expect(html).toContain('请检查输入');
  expect(html).toContain('main-chat-row--agent');
  expect(html).toContain('先读文件，再确认结果');
  expect(html).toContain('输入已确认');
  expect(html).toContain('max-h-[min(36rem,60vh)]');
  expect(html).toContain('max-h-[min(25rem,60vh)]');
  expect(html.match(/overflow-y-auto overscroll-x-contain overscroll-y-auto/g)).toHaveLength(2);
  expect(html.match(/data-session-actions="false"/g)?.length).toBeGreaterThanOrEqual(4);
  expect(html).not.toContain('data-session-actions="true"');
});

it.each([true, false])('shows folded tools above open narration (running=%s)', (running) => {
  preferences.collapsed = undefined;
  const html = renderToString(() => <SideChatTranscript messages={messages.slice(0,-1)} running={running} sessionId="side-two" parentId="parent" />);
  expect(html).toContain('aria-expanded="false"');
  expect(html.indexOf('运行工具')).toBeLessThan(html.indexOf('行动说明'));
  expect(html.match(/aria-expanded="(true|false)"/g)).toEqual(['aria-expanded="false"', 'aria-expanded="true"']);
  expect(html).toContain('请检查输入');
  expect(html).toContain('先读文件，再确认结果');
  expect(html).not.toContain('read:文件内容');
});

it('folds narration after the side chat result arrives', () => {
  preferences.collapsed = undefined;
  const html = renderToString(() => <SideChatTranscript messages={messages} running={false} sessionId="completed" parentId="parent" />);
  expect(html.match(/aria-expanded="(true|false)"/g)).toEqual(['aria-expanded="false"', 'aria-expanded="false"']);
  expect(html).not.toContain('先读文件，再确认结果');
  expect(html).toContain('输入已确认');
});

it('routes actions and deduplicated tool proposals to the child without enabling main-only controls', () => {
  const tool = {tool_name:'paper_wiki_stage_changes', call_id:'stage-1', arguments:{}, state:'completed' as const,
    metadata:{wiki_action:{schema:'tcode.wiki-action.v1', kind:'proposal_review', status:'ready',
      proposal_id:'wiki-proposal-side', proposal_hash:'version', operations:[{type:'upsert_page'}]}}};
  const history: Message[] = [messages[0], {...messages[1], tool_calls:[tool]},
    {...messages[4], tool_calls:[{...tool,call_id:'stage-2'}]}];
  const actions = {parentId:'parent',sessionId:'selected',messages:history,running:false,
    isCurrent:()=>true,submit:vi.fn(),refresh:vi.fn()};
  const html = renderToString(() => <SideChatTranscript messages={history} running={false}
    sessionId="selected" parentId="parent" actions={actions}/>);
  expect(html.match(/data-side="selected"/g)).toHaveLength(2);
  expect(html.match(/wiki-proposal-side/g)).toHaveLength(1);
  expect(html).toContain('data-wiki-side="selected"');
  expect(html).not.toContain('data-session-actions="true"');
  expect(html).toContain('模型调用');
});

it('keeps review and folded research summaries outside collapsed tools, only for a scoped side chat', () => {
  const tool = {tool_name:'research_workspace',call_id:'research',arguments:{},state:'completed' as const,metadata:{
    human_review_required:true, id:'review-1',
    research_action:{schema:'tcode.research-action.v1',kind:'research_step',title:'检查变更',status:'ready',action_id:'step'},
    hypothesis_map:{schema:'tcode.hypothesis-map-link.v1',workspace_id:'demo',research_id:'project',hypothesis_id:'h'},
    research_changes:{schema:'tcode.research-changes-link.v1',workspace_id:'demo',research_id:'project',
      base_snapshot_id:'a',head_snapshot_id:'b'},
  }};
  const history: Message[] = [messages[0], {...messages[1],tool_calls:[tool]}, messages[4]];
  const actions = {parentId:'parent',sessionId:'selected',messages:history,running:false,
    isCurrent:()=>true,submit:vi.fn(),refresh:vi.fn()};
  const render = (enabled:boolean) => renderToString(() => <SideChatTranscript messages={history} running={false}
    sessionId="selected" parentId="parent" actions={enabled ? actions : undefined}/>);
  const active = render(true), readOnly = render(false);
  for (const label of ['操作审核申请','确认此研究操作','假说与证据摘要','研究变化摘要']) {
    expect(active).toContain(label);
    expect(readOnly).not.toContain(label);
  }
  expect(active.match(/<details[^>]*research-summary-entry[^>]*>/g)).toHaveLength(2);
  expect(active).not.toMatch(/<details[^>]*research-summary-entry[^>]*\sopen/);
});

it.each([['received','主线程已在本轮接入'], ['waiting','等待主线程接入'], ['stopped','本轮未接入'],
  ['unknown','接入状态待确认']])('reports the receipt for this exact guidance %s', (id, expected) => {
  const history: Message[] = [messages[0], {id:'receipt',role:'assistant',content:'已转达主线程。',
    metadata:{side_chat_relay:{state:'sent', guidance_id:id}}}];
  const html = renderToString(() => <SideChatTranscript messages={history} running={false} sessionId="s" parentId="parent" />);
  expect(html).toContain(expected);
  if (id !== 'received') expect(html).not.toContain('已在本轮接入');
});
