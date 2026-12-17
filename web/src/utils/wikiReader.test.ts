import { describe, expect, it } from 'vitest';
import { sourceLayout, sourceWidth } from './wikiReader';
import { anchorLabel, measurementConditions, measurementDetails, paperSource, sourceTitle, wikiLocator } from './wikiSources';
import type { WikiClaim, WikiMeasurementScope } from '../api/paperWiki';

describe('Wiki 阅读侧栏', () => {
  it('优先在空白一侧打开，宽度不越过窗口，自动尺寸不覆盖手动偏好', () => {
    const wide = sourceLayout(1400, {left: 650, right: 1320, top: 87});
    expect(wide).toMatchObject({side: 'left', top: 60, preferred: 650});
    expect(sourceWidth(wide, 0)).toBe(650);
    expect(sourceWidth(wide, 100)).toBe(360);
    expect(sourceWidth(wide, 1040)).toBe(1040);
    const narrow = sourceLayout(320, {left: 0, right: 310, top: -30});
    expect(narrow).toMatchObject({side: 'right', top: 0});
    expect(sourceWidth(narrow, 1040)).toBe(320);
  });

  it('分开论文名和定位，保留正常标题与图表编号', () => {
    const locator = 'page 4, table table_1_page_4, chunk paper-123:table:table_1_page_4';
    expect(wikiLocator(locator)).toBe('第 4 页 · 表 1');
    expect(wikiLocator('page 4, table table_1_page_4, chunk')).toBe('第 4 页 · 表 1');
    expect(wikiLocator('pages 3-5, chunk paper-123:chunk:1')).toBe('第 3–5 页');
    expect(wikiLocator('图 figure_2b_page_5')).toBe('图 2b');
    expect(wikiLocator('表格 table_1_page_4')).toBe('表 1');
    expect(sourceTitle({title: 'Review - part II - ' + locator, locator})).toBe('Review - part II');
  });

  it('不展示内部标识，也不重复显示相同条件，保留零值', () => {
    const scope: WikiMeasurementScope = {
      source_doc_id:'sample', metrics:[], provenance:[],
      assay: {id:'abc', reaction:'测试', temperature:0, method:'观察'},
      measurement:{id:'xyz', notes:'测试'}, construct:{construct_id:'abc', doc_hash:'xyz', title:'A'},
    };
    expect(measurementConditions(scope)).toBe('测试 · 0 °C');
    expect(measurementDetails(scope)).toEqual([{label:'方法', value:'观察'}, {label:'构建 · 名称', value:'A'}]);
  });
});

describe('Wiki 原文定位', () => {
  const source = { evidence_id:'source', citations:[{doc_id:'doc', chunk_id:'one', page:2}] };
  const quote = '| Alpha | 24 | 36 |';
  const claim: WikiClaim = {
    claim_id:'test', statement:'说明', evidence_ids:['source'], support_status:'supported',
    origin:'paper_library', confidence:1, scope:{source_doc_id:'doc', source_chunk_id:'one', source_quote:quote},
  };
  it('不把另一文献或另一文本块的测量引用套到当前 PDF', () => {
    expect(paperSource(source, claim).quote).toBe(quote);
    expect(paperSource({...source, citations:[{doc_id:'other',chunk_id:'one'}]}, claim).quote).toBe('');
    expect(paperSource({...source, citations:[{doc_id:'doc',chunk_id:'other'}]}, claim).quote).toBe('');
    expect(paperSource({...source, wiki_anchor:{page:0, page_span:[2,3]}}, claim).pageNumber).toBeUndefined();
    expect(paperSource({...source, wiki_anchor:{page:0, page_span:[2,3]}}, claim).pageRange).toEqual([2,3]);
    expect(paperSource({...source, wiki_anchor:{page:3, page_span:[2,3]}}, claim).pageRange).toBeUndefined();
    expect(paperSource({...source, wiki_anchor:{page:0, page_span:[4,2]}}, claim).pageRange).toBeUndefined();
  });
  it('已确认跨页的原句显示页码范围，限定同一来源的高亮', () => {
    const anchor = {precision: 'span', page: 2, page_span: [2, 3]};
    const record = {...source, wiki_anchor: anchor, wiki_quote: 'The first reading'};
    expect(anchorLabel(anchor)).toBe('第 2–3 页');
    expect(paperSource(record, claim)).toMatchObject({pageRange: [2, 3], quote: record.wiki_quote});
    expect(paperSource(record, claim).pageNumber).toBeUndefined();
    expect(paperSource({...record, citations:[{doc_id:'other'}]}, claim).quote).toBe('');
  });
  it('只在完整行逐项吻合且可靠时限定高亮列', () => {
    const anchor = {page:2, precision:'cell', column_index:2, row:['Alpha','24','36']};
    const locate = (patch: Record<string,unknown>) => paperSource({...source, wiki_anchor:{...anchor,...patch}}, claim);
    expect(locate({}).column).toBe(2);
    expect(locate({issue:'table_alignment'}).column).toBeUndefined();
    expect(locate({row:['Alpha','2','436']}).column).toBeUndefined();
    expect(locate({column_index:4}).column).toBeUndefined();
    expect(locate({precision:'row'}).column).toBeUndefined();
  });
});
