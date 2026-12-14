import { requestJson, workspaceQuery } from './research';

export type ReviewSource = {
  key: string; kind: 'batch' | 'evidence'; version: string; title: string; status: string;
  locator: string; notice?: string;
};
export type ReviewDetail = ReviewSource & { content: string; content_truncated?: boolean; label?: string };
export const relationLabels = { supports: '支持', contradicts: '反对', context_only: '相关但不足', references: '待判断' };
export const decisionLabels = { keep: '保留原句', revise: '建议修订', defer: '待补充材料' };
export type ReviewInput = {
  finding_revision: number; statement_excerpt: string;
  source_key: string; source_version: string;
  relation: keyof typeof relationLabels; decision: keyof typeof decisionLabels; reason: string;
};
export type FindingReview = ReviewInput & {
  review_id: string; finding_id: string; source_title: string; source_locator: string; created_at: string;
};
export type ReviewSnapshot = { sources: ReviewSource[]; reviews: FindingReview[]; read_only: boolean };
const base = (project: string) => `/api/research/projects/${encodeURIComponent(project)}`;

export const listFindingReviews = (project: string, workspace?: string) =>
  requestJson<ReviewSnapshot>(`${base(project)}/finding-reviews?${workspaceQuery(workspace)}`);

export const getReviewSource = (project: string, workspace: string | undefined, key: string) =>
  requestJson<ReviewDetail>(`${base(project)}/finding-reviews/source?${workspaceQuery(workspace)}&key=${encodeURIComponent(key)}`);

export const recordFindingReview = (
  project: string, workspace: string | undefined, findingId: string,
  input: ReviewInput & { expected_review_id: string },
) => requestJson<{review_id: string}>(
  `${base(project)}/findings/${encodeURIComponent(findingId)}/reviews?${workspaceQuery(workspace)}`,
  {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(input)},
);
