import { renderToString } from 'solid-js/web';
import { describe, expect, it } from 'vitest';
import { sanitizeMessageContentBlocks, type PageContentBlock } from '../utils/contentBlocks';
import { alignedCharts, chartAxis, labelIndices, labelWidth, mixedChartGroups, shortLabel, type ChartSeries } from '../utils/inlineChart';
import StructuredContentBlocks from './StructuredContentBlocks';
import InlineChart from './InlineChart';

const block: PageContentBlock = {
  type: 'intelligent_page', schema: 'tcode.intelligent-page.v1',
  page_id: 'page_' + 'a'.repeat(32), revision_id: 'rev_' + 'b'.repeat(32),
  title: '每周订单', session_id: 'session', fallback: '交互页面：每周订单',
};
const series = (id: string): ChartSeries => ({
  id, type: 'chart', title: id, unit: '单', chart_type: 'line', hidden: false, description: '',
  points: [{label:'周一', value: -2, description:''}, {label:'周二', value: 4, description:'<img src="x">'}],
});

describe('inline visualizations in chat', () => {
  it('keeps HTML attachments as downloads even if they claim to be programs', () => {
    const blocks = sanitizeMessageContentBlocks([{
      type:'artifact', artifact_id:'art_'+'a'.repeat(32), media_type:'text/html', title:'sample.html',
      uri:'/api/files/download?path=sample.html', inline_visualization:'visualize', script:'return {}',
    }]);
    const html = renderToString(() => <StructuredContentBlocks blocks={blocks} inlineVisualizations/>);
    expect(html).toContain('artifact-download');
    expect(html).toContain('sample.html');
    expect(html).not.toMatch(/<iframe|<script|return \{\}|data-inline-visualization/);
  });
  it('opts in only for assistant views with a supported, bound revision marker', () => {
    const blocks = sanitizeMessageContentBlocks([
      {...block, inline_visualization:'chart', html:'<script>'}, block, {...block, page_id:'invalid'},
    ]);
    expect(blocks).toEqual([{...block, inline_visualization:'chart'}]);
    const html = renderToString(() => <StructuredContentBlocks blocks={blocks} inlineVisualizations/>);
    expect(html).toContain('data-inline-visualization="chart"');
    expect(html).not.toMatch(/<iframe|<script|aria-haspopup="dialog"/);
    expect(renderToString(() => <StructuredContentBlocks blocks={blocks}/>)).toContain('aria-haspopup="dialog"');
    for (const marker of ['html', true, undefined]) {
      expect(sanitizeMessageContentBlocks([{...block, inline_visualization:marker}])).toEqual([block]);
    }
  });
  it('mounts every kind of assistant result on visibility and limits them to their own session', () => {
    const html = renderToString(() => <StructuredContentBlocks inlineVisualizations sessionId="session" blocks={[
      {...block, inline_visualization:'model'}, ...[1,2,3].map(i=>({...block, page_id:'other'+i})),
      {...block, page_id:'custom', inline_visualization:'visualize'},
      {...block, page_id:'foreign', session_id:'another-chat', title:'勿展示'},
      {type:'canvas', schema:'tcode.canvas.v1', kind:'svg', title:'图解', canvas_id:'canvas', revision_id:'version', session_id:'session', fallback:''},
      {type:'research_compare', schema:'tcode.research-compare.v1', title:'比较', session_id:'session', run_id:'r', result_digest:'digest', fallback:''},
    ]}/>);
    expect(html.match(/data-inline-visualization="page"/g)).toHaveLength(3);
    for (const kind of ['model','visualize','diagram','comparison']) expect(html).toContain(`data-inline-visualization="${kind}"`);
    expect(html).not.toMatch(/勿展示|aria-haspopup="dialog"|另有|<iframe/);
  });
  it('uses numeric coordinates instead of category order in scatter plots', () => {
    const scatter: ChartSeries = {
      ...series('订单'), chart_type:'scatter', x_label:'时间',
      points:[{label:'甲', x:4, value:2,description:''},{label:'乙', x:1, value:5,description:''}],
    };
    const html = renderToString(() => <InlineChart series={[scatter]} title="耗时"/>);
    const dots = [...html.matchAll(/<circle\b[^>]*\bcx="?([\d.]+)/g)];
    expect(dots).toHaveLength(2);
    expect(+dots[0][1]).toBeGreaterThan(+dots[1][1]);
    expect(html).not.toMatch(/<polyline|NaN|Infinity/);
    expect(alignedCharts([{...scatter, points:series('订单').points}])).toBeUndefined();
  });
  it('renders real data and accessible controls with text-only labels', () => {
    const html = renderToString(() => <InlineChart title="订单" series={[series('A'), series('B')]}/>);
    expect(html.match(/<polyline/g)).toHaveLength(2);
    expect(html).toContain('type="range"');
    expect(html).toContain('显示A');
    expect(html).toContain('4 单');
    expect(html).toContain('查看数据表');
    expect(html).not.toContain('<img');
    const single = {...series('A'), chart_type:'bar' as const, points:series('A').points.slice(0,1)};
    const bar = renderToString(() => <InlineChart title="订单" series={[single]}/>);
    expect(bar).toContain('<rect');
    expect(bar).not.toMatch(/type="range"|NaN|Infinity/);
  });
  it('keeps compatible lines together beside a separate difference chart or notes', () => {
    const a = series('a'), b = series('b');
    const gap = { ...series('gap'), chart_type: 'bar' as const };
    const groups = mixedChartGroups([a, b, gap]);
    expect(groups.get('a')).toEqual([a, b]);
    expect(groups.get('b')).toBe(groups.get('a'));
    expect(groups.has('gap')).toBe(false);
    expect(mixedChartGroups([a, gap, b]).size).toBe(0);
    expect(mixedChartGroups([a, {...b, hidden:true}]).size).toBe(0);
    const toggle = {type:'button' as const, action:'show' as const, id:'show', title:'切换', target_id:'b', prompt:'', hidden:false};
    expect(mixedChartGroups([a, b, toggle]).size).toBe(0);
  });
  it('does not combine incomparable or incomplete series', () => {
    expect(alignedCharts([])).toBeUndefined();
    expect(alignedCharts([series('A'), series('B')])).toHaveLength(2);
    for (const changes of [{hidden:true}, {unit:'箱'}, {points:[]}, {points:series('B').points.reverse()}]) {
      expect(alignedCharts([series('A'), {...series('B'), ...changes}])).toBeUndefined();
    }
  });
  it('keeps data, negative bars and constant domains inside readable bounds', () => {
    for (const values of [[0], [4], [-1, -5], [-1, 0, 2], [1e-9, 3e-9], [-1e12, 1e12],
      [1e9, 1e9+1], [1.235600001e-8, 1.235600002e-8]]) {
      for (const bar of [true, false]) {
        const axis = chartAxis(values, bar);
        expect(axis.ticks.length).toBeGreaterThan(1);
        expect(new Set(axis.labels).size).toEqual(axis.ticks.length);
        for (const value of bar ? [...values, 0] : values) {
          expect(axis.position(value)).toBeGreaterThanOrEqual(-1e-12);
          expect(axis.position(value)).toBeLessThanOrEqual(1 + 1e-12);
        }
      }
    }
    expect(labelIndices(1, 200)).toEqual([0]);
    expect(labelIndices(50, 200)).toEqual([0,25,49]);
    const label = shortLabel('很长的测试标签49', 60);
    expect(label).toMatch(/^很.*….*49$/);
    expect(labelWidth(label)).toBeLessThanOrEqual(60);
  });
});
