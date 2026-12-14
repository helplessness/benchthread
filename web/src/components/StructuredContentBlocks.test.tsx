import { renderToString } from 'solid-js/web';
import { describe, expect, it } from 'vitest';
import StructuredContentBlocks from './StructuredContentBlocks';
import McpAppHost from './McpAppHost';

describe('StructuredContentBlocks job results', () => {
  it('shows a compact opt-in entry without an iframe or internal job identifier', () => {
    const html = renderToString(() => <McpAppHost block={{
      type: 'mcp_app', schema: 'tcode.mcp-app.v2', app_id: 'app-test', session_id: 'session',
      async_task: 'LOCAL-test-internal', server_name: 'arbitrary-service', tool_name: 'report',
      resource_uri: 'ui://reports/chart', mime_type: 'text/html;profile=mcp-app',
      tool_input: {}, tool_result: {}, fallback: '查看结果',
    }} />);
    expect(html).toContain('打开交互结果');
    expect(html).not.toContain('<iframe');
    expect(html).not.toContain('LOCAL-test-internal');
  });
  it('renders a metric summary and ranking table without exposing undeclared row fields', () => {
    const html = renderToString(() => (
      <StructuredContentBlocks
        blocks={[
          {
            type: 'job_summary',
            schema: 'tcode.job-summary.v1',
            job_id: 'job-1',
            result_type: 'molecular_docking.ranking',
            status: 'completed',
            title: '分子对接完成',
            description: '已生成候选构象排名',
            metrics: [
              { key: 'best_score', label: '最佳亲和力', value: -9.4, unit: 'kcal/mol' },
            ],
            fallback: '分子对接完成',
          },
          {
            type: 'data_table',
            schema: 'tcode.table.v1',
            id: 'ranking',
            title: '对接排名',
            columns: [
              { key: 'rank', title: '排名', type: 'integer' },
              { key: 'affinity', title: '亲和力', type: 'number' },
            ],
            rows: [{ rank: 1, affinity: -9.4 }],
            total_rows: 1,
            primary_key: 'rank',
            default_sort: { key: 'affinity', direction: 'asc' },
            fallback: '第一名亲和力 -9.4',
          },
        ]}
      />
    ));

    expect(html).toContain('分子对接完成');
    expect(html).toContain('最佳亲和力');
    expect(html).toContain('kcal/mol');
    expect(html).toContain('对接排名');
    expect(html).toContain('显示 ');
    expect(html).toContain(' / ');
    expect(html).toContain(' 条');
    expect(html).toContain('-9.4');
  });

  it('contains MCP App loading inside the structured result block', () => {
    const html = renderToString(() => (
      <StructuredContentBlocks
        blocks={[{
          type: 'mcp_app',
          schema: 'tcode.mcp-app.v2',
          app_id: 'app-1',
          session_id: 'session-1',
          server_name: 'job-protocol-mcp',
          tool_name: 'collect_job_result',
          resource_uri: 'ui://tmcp/job-results/v1',
          mime_type: 'text/html;profile=mcp-app',
          tool_input: {},
          tool_result: {},
          fallback: '交互结果',
        }]}
      />
    ));

    expect(html).toContain('data-testid="mcp-app-loading"');
    expect(html).toContain('正在加载交互界面');
  });
});

it('renders generic selected items without scientific-tool branching', () => {
  const html = renderToString(() => <StructuredContentBlocks blocks={[{
    type: 'result_selection', schema: 'tcode.result-selection.v1', result_id: 'result-1',
    items: [{item_id: 'model-1', label: '候选结构', metrics: {confidence_score: 0.9}}],
    fallback: '已选用：候选结构',
  }]} />);
  expect(html).toContain('已选用：候选结构');
  expect(html).toContain('model-1');
  expect(html).toContain('confidence_score');
});

describe('compact interactive content', () => {
  const canvas = { type: 'canvas', schema:'tcode.canvas.v1', kind:'svg', canvas_id:'canvas-test', revision_id:'rev-id', session_id:'session', title:'阅读流程', fallback:'展开' } as const;
  const page = { type:'intelligent_page', schema:'tcode.intelligent-page.v1', page_id:'page-test', revision_id:'rev-id', session_id:'session', title:'试算阅读进度', fallback:'打开' } as const;
  it('groups alternative drawings, does not eagerly create viewers or expose implementation identifiers', () => {
    const html = renderToString(() => <StructuredContentBlocks blocks={[
      canvas, { ...canvas, canvas_id: 'canvas-test-2' }, page,
      { type:'research_compare', schema:'tcode.research-compare.v1', run_id:'opaque-run', result_digest:'hash', title:'对照表', session_id:'session', fallback:'查看' }
    ]} />);
    expect(html.match(/aria-haspopup="dialog"/g)).toHaveLength(3);
    expect(html).toContain('阅读流程');
    expect(html).toContain('试算阅读进度');
    expect(html).toContain('对照表');
    expect(html).not.toMatch(/<dialog|<iframe|opaque-run|canvas-test|page-test|正在加载|智能 UI/);
  });
  it('folds additional entries only after counting unique diagrams', () => {
    const html = renderToString(() => <StructuredContentBlocks allowSessionActions={false} blocks={[
      ...[1,2,3].map(n => ({ ...page, page_id: 'page-' + n })), canvas, {...canvas, canvas_id:'alternative'},
    ]} />);
    expect(html).toContain('另有 1 项');
    expect(html).toContain('aria-expanded="false"');
    expect(html).not.toContain('<iframe');
  });
});
