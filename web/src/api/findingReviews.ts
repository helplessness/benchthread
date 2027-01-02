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
export type FindingRequest = {
  session_id:string; workspace_id:string; research_id:string; review_id:string; finding_id:string;
  finding_revision:number; running?:boolean; total:number; done:number; revision:number;
};
export type FindingReview = ReviewInput & {
  follow_up?: { session_id:string; total:number; done:number; closed:boolean };
  review_id: string; finding_id: string; source_title: string; source_locator: string; created_at: string;
};
export type ReviewSnapshot = {
  impacts?: {finding_id:string; revision:number;stale:boolean;sources:{title:string;version:string}[]}[];
  sources: ReviewSource[]; reviews: FindingReview[]; read_only: boolean };
const base = (project: string) => `/api/research/projects/${encodeURIComponent(project)}`;

export const listFindingReviews = (project: string, workspace?: string) =>
  requestJson<ReviewSnapshot>(`${base(project)}/finding-reviews?${workspaceQuery(workspace)}`);

export const getReviewSource = (project: string, workspace: string | undefined, key: string) =>
  requestJson<ReviewDetail>(`${base(project)}/finding-reviews/source?${workspaceQuery(workspace)}&key=${encodeURIComponent(key)}`);

export const recordFindingReview = (
  project: string, workspace: string | undefined, findingId: string,
  input: ReviewInput & { expected_review_id: string; request_session_id?:string; source_line?:number },
) => requestJson<{review_id: string}>(
  `${base(project)}/findings/${encodeURIComponent(findingId)}/reviews?${workspaceQuery(workspace)}`,
  {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(input)},
);

export type FeedbackNote = {
  id:string; comment:string; reply?:{kind:'已修改'|'需补充'; text:string};
  confirmation?:{at:string; reason:string; answer_id:string};
};
export type FollowUp = {
  review_id:string; finding_id:string; finding_revision:number; statement_excerpt:string; source_version:string;
  reason:string; source?:ReviewDetail & {line?:number; header?:string}; revision:number; notice?:string;
  total:number; done:number; closed:boolean; running?:boolean; comments?:FeedbackNote[];
  message_id?:string; answer_id?:string; answer_version?:string;
};
export type FeedbackRef = {session_id:string; research_id:string; workspace_id:string; review_id:string};
export type FeedbackPayload = FeedbackRef & {
  schema:'finding-feedback.v1'; source_version:string; revision:number; comments:{id:string;comment:string}[];
};
const followUpUrl = (ref: FeedbackRef) =>
  base(ref.research_id) + '/finding-reviews/' + encodeURIComponent(ref.review_id) +
  '/follow-up?' + workspaceQuery(ref.workspace_id) + '&session_id=' + encodeURIComponent(ref.session_id);

export const getFollowUp = (ref: FeedbackRef) => requestJson<FollowUp>(followUpUrl(ref), {cache:'no-store'});
export const decideFollowUp = (ref: FeedbackRef, input: {
  revision:number; action:'confirm'|'withdraw'; comment_id?:string; answer_id?:string; answer_version?:string; reason?:string;
}) => requestJson<{done?:number;total?:number}>(followUpUrl(ref), {
  method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(input),
});
