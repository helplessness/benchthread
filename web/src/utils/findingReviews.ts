import type { FindingReview, ReviewSnapshot, ReviewSource } from '../api/findingReviews';

export function currentReviewAdvice(history: FindingReview[][], revision: number) {
  const latest = history.map(items => items[0]).filter(item => item?.finding_revision === revision);
  if (latest.some(item => item.decision === 'revise')) return 'revise';
  if (latest.some(item => item.decision === 'defer')) return 'defer';
}

export function reviewAdviceLabel(advice?: 'revise' | 'defer') {
  return advice === 'revise' ? '建议修订 · 原结论未改写'
    : advice === 'defer' ? '暂缓判断 · 原结论未改写' : '';
}

export function reviewState(review: FindingReview, revision: number, source?: ReviewSource) {
  if (!source) return '来源不可用';
  if (source.status !== 'active') return source.notice || '来源已失效';
  if (review.source_version !== source.version) return '来源版本已变化';
  if (review.finding_revision !== revision) return '结论版本已变化';
  return '';
}

// An evidence association never follows from matching text. Only a specific
// finding/source pair can supersede a previous human review for that pair.
export function groupReviews(snapshot?: ReviewSnapshot) {
  const sources = new Map(snapshot?.sources.map(item => [item.key, item]));
  const byFinding = new Map<string, Map<string, FindingReview[]>>();
  for (const item of snapshot?.reviews || []) {
    const grouped = byFinding.get(item.finding_id) || new Map<string, FindingReview[]>();
    const entries = grouped.get(item.source_key) || [];
    entries.push(item);
    grouped.set(item.source_key, entries);
    byFinding.set(item.finding_id, grouped);
  }
  return {sources, byFinding};
}
