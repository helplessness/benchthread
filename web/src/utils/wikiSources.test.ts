import { afterEach, describe, expect, it, vi } from 'vitest';
import { getWikiEvidence, type WikiClaim } from '../api/paperWiki';
import { anchorLabel, paperSource, sourceExcerpt } from './wikiSources';

afterEach(() => vi.unstubAllGlobals());

describe('Wiki source precision', () => {
  const quote = '| Alpha | 24 | 36 |';
  const claim: WikiClaim = {claim_id:'c', statement:'First reading', support_status:'supported',
    confidence:1, origin:'paper_library',
    evidence_ids:['eid'], scope:{source_quote:quote,source_chunk_id:'chunk',source_doc_id:'doc'}};
  const anchor = {page:2, table_id:'table_1_page_2', precision:'cell', row_index:1, column_index:2,
    row:['Alpha','24','36'], header:'Before'};
  const record = {evidence_id:'eid', citations:[{doc_id:'doc',page:1,chunk_id:'chunk'}],wiki_anchor:anchor};
  it('uses only an exact verified cell, never the first page of an ambiguous range', () => {
    expect(anchorLabel(anchor)).toBe('第 2 页 · 表 1 · 第 1 行 · 第 2 列 · Before');
    expect(paperSource(record,claim)).toMatchObject({pageNumber:2,quote,column:2});
    expect(paperSource({...record,wiki_anchor:{...anchor,issue:'table_value'}},claim).column).toBeUndefined();
    expect(paperSource({...record,wiki_anchor:{page:0,page_span:[1,2]}},claim).pageNumber).toBeUndefined();
    expect(paperSource({...record,citations:[{doc_id:'unrelated'}]},claim).quote).toBe('');
  });
  it('keeps table data readable in collapsed rows', () => {
    expect(sourceExcerpt('**表 1**\n| Name | Count |\n| --- | --- |\n| Alpha | 24 |')).toBe('表 1　Name · Count　Alpha · 24');
  });
  it('batches long lists and does not report unauthorized IDs as missing', async () => {
    const post = vi.fn(async (_url, options) => {
      const body = JSON.parse(options.body);
      expect(body.source_id).toBe('share');
      expect(body.preview).toBeUndefined();
      const allowed = body.evidence_ids.filter((id:string)=>id!=='0');
      return new Response(JSON.stringify({requested_evidence_ids:allowed,
        evidence:allowed.filter((id:string)=>id!=='500').map((id:string)=>({evidence_id:id})),
        missing_evidence_ids:allowed.includes('500') ? ['500'] : []}));
    });
    vi.stubGlobal('fetch',post);
    const data = await getWikiEvidence([...Array.from({length:501},(_,i)=>String(i)),'1'],'space','share',claim);
    expect(post).toHaveBeenCalledTimes(2);
    expect(data.evidence).toHaveLength(499);
    expect(data.requested_evidence_ids).not.toContain('0');
    expect(data.missing_evidence_ids).toEqual(['500']);
    expect(data.evidence_state).toBe('partial');
  });
});
