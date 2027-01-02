import { describe, expect, it } from 'vitest';
import type { FindingReview, ReviewSource } from '../api/findingReviews';
import { currentReviewAdvice, groupReviews, reviewState } from './findingReviews';

const source: ReviewSource = {
  key:'evidence:id', kind:'evidence', version:'v1', title:'校准前', locator:'第 1 行', status:'active',
};
const review: FindingReview = {
  review_id:'r1', finding_id:'f', finding_revision:1, statement_excerpt:'校准前', source_title:source.title,
  source_key:source.key, source_locator:source.locator, source_version:'v1', relation:'supports', decision:'keep',
  reason:'原始记录一致', created_at:'2026-01-02',
};

describe('human finding reviews', () => {
  it('detects unavailable, revised and withdrawn sources and revised conclusions separately', () => {
    expect(reviewState(review, 1)).toBe('来源不可用');
    expect(reviewState(review, 1, source)).toBe('');
    expect(reviewState(review, 2, source)).toBe('结论版本已变化');
    expect(reviewState(review, 1, {...source, status:'withdrawn', notice:'撤回'})).toBe('撤回');
    expect(reviewState(review, 1, {...source, version:'v2'})).toBe('来源版本已变化');
  });
  it('retains opposite judgements and never joins other sources or findings by matching text', () => {
    const latest: FindingReview = {...review, review_id:'r2', relation:'contradicts', decision:'revise'};
    const history = groupReviews({read_only:false, sources:[source], reviews:[
      latest, {...review, source_key:'batch:id'}, {...review, finding_id:'other'}, review,
    ]});
    expect(history.byFinding.get('f')?.get(source.key)).toEqual([latest, review]);
    expect(history.byFinding.get('f')?.size).toBe(2);
    const entries = Array.from(history.byFinding.get('f')!.values());
    expect(currentReviewAdvice(entries, 1)).toBe('revise');
    expect(currentReviewAdvice(entries, 2)).toBeUndefined();
    expect(currentReviewAdvice([[{...latest, decision:'keep'}, latest]], 1)).toBeUndefined();
    expect(currentReviewAdvice([[{...latest, decision:'defer'}], [latest]], 1)).toBe('revise');
    expect(history.sources.get('batch:id')).toBeUndefined();
    expect(groupReviews().byFinding.size).toBe(0);
  });
});
