import type { WikiClaim } from '../api/paperWiki';

type Change = { after?: Pick<WikiClaim, 'scope' | 'evidence_ids'> };

// Reading priority is independent of approval risk and selection state.
export function isReviewFocus(type: string, op: { is_new: boolean; claim_changes: Change[] }) {
  if (type === 'paper' || !op.is_new) return true;
  const sources = new Set<string>();
  for (const { after } of op.claim_changes) {
    if (after?.scope?.metrics || after?.scope?.measurement) return true;
    for (const id of after?.evidence_ids ?? []) if (id) sources.add(id);
    if (sources.size > 1) return true;
  }
  return false;
}
