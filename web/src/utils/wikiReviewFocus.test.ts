import { expect, it } from 'vitest';
import { isReviewFocus } from './wikiReviewFocus';

it('counts distinct evidence records, not repetitions of one citation', () => {
  const change = (id: string) => ({ after: { evidence_ids: [id] } });
  const op = { is_new: true, claim_changes: [change('a'), change('a')] };
  expect(isReviewFocus('method', op)).toBe(false);
  expect(isReviewFocus('paper', op)).toBe(true);
  expect(isReviewFocus('method', { ...op, is_new: false })).toBe(true);
  expect(isReviewFocus('method', { ...op, claim_changes: [change('a'), change('b')] })).toBe(true);
});

it('includes a measurement even when it has only one source', () => {
  expect(isReviewFocus('custom', { is_new: true, claim_changes: [
    { after: { evidence_ids: ['a'], scope: { measurement: true } } },
  ] })).toBe(true);
});
