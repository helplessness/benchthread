import type { QuestionPayload } from '../stores/session';
import type { WorkspaceFileRef } from './client';

export type GoalSources = {
  draftHeaders?: Record<string, string>;
  research_context?: {schema: 'tcode.research-chat-context.v1'; mode: 'sticky'; assets: {asset_id:string; source_research_id?:string}[]};
  wiki_context?: {schema:'tcode.wiki-chat-context.v1'; mode:'sticky'; page: {page_id:string; source_id?:string} | null};
  round_ref?: object | null;
  file_refs?: WorkspaceFileRef[];
};
export type SubmitGoal = (text: string, sources?: GoalSources) => Promise<boolean>;
export type GoalJob = {
  identifier: string; server?: string; tool?: string; status: string; phase?: string;
  accepted?: boolean; dispatched?: boolean; recovered?: boolean;
  created_at?: number | null; updated_at?: number | null; heartbeat_at?: number | null;
  received_at?: number | null; validated?: boolean; artifacts?: number; sync_error?: boolean; pending_receipt?: boolean;
};
export type BatchInput = {
  request_id: string; label: string; kind: 'measurement' | 'prediction' | 'literature';
  metric: string; unit: string; conditions: string; method?: string; reference?: string;
  job_id?: string; values?: number[]; min_repeats: number;
  baseline_id?: string; threshold?: number | null; direction: 'ge' | 'le';
  supersedes_id?: string; correction_reason?: string;
  filename?: string; column?: string; csv_base64?: string;
};
export type GoalBatch = Omit<BatchInput, 'request_id' | 'csv_base64'> & {
  id: string; values: number[]; mean: number; issues: string[]; delta?: number;
  meets_threshold?: boolean; sha256?: string; relative_path?: string; recorded_at?: number; revision?: number; generated_table?: boolean;
  prior_goal_id?: string; prior_batch_id?: string; prior_recorded_at?: number;
  review_note?: string; table_goal_id?: string;
};
export type GoalFile = {name: string; path: string; relative_path: string; sha256: string};
export type GoalExperiment = {
  research_id: string; experiment_id: string; title: string; hypothesis_id: string; hypothesis_revision: number;
  parent_experiment_id: string | null; workflow_run_id: string; frozen: boolean;
};
export type BatchUse = { round:number; revision:number; provided:number[]; cited:number[]; missing:number[] };
export type GoalRecord = {
  id: string; session_id: string; goal_id: string; revision: number; objective: string; criteria: string;
  status: string; progress: string; note: string; jobs: GoalJob[]; batches: GoalBatch[]; files: GoalFile[];
  saved_at?: string;
  batch_usage?: BatchUse[];
  experiment?: GoalExperiment;
  reason?: string; next_step?: string;
};
export type GoalQuestion = {
  id: string; status: 'pending' | 'defaulted' | 'answered'; required: boolean;
  deadline: number | null; default_answer: string; answer: string; payload: QuestionPayload;
};
export function goalQuestionNotice(question: GoalQuestion): string {
  if (question.status === 'answered') return `已回答：${question.answer}`;
  if (question.status === 'defaulted') return `超时暂用默认值：${question.answer}（非用户确认）。仍可补答；不会自动重跑计算。`;
  if (question.required) return '关键输入必须由你确认，不会超时默认。等待时仅处理不依赖答案的已授权工作。';
  return `非关键偏好，将于 ${new Date((question.deadline || 0) * 1000).toLocaleTimeString()} 暂用默认值「${question.default_answer}」，之后仍可补答。`;
}
export type GoalState = {
  rsi_mode?: import('./improvements').RsiMode;
  improvement_mode?: import('./improvements').ImprovementMode;
  improvement_trial?: import('./improvements').Trial;
  id: string; objective: string; criteria: string; status: string; reason: string;
  display_status?: string;
  message_count?: number;
  session_title?: string;
  research_id?: string;
  research_context?: {assets?: Array<{asset_id:string; title?:string; name?:string}>};
  wiki_context?: {page?: {page_id:string; title?:string; revision?:number} | null};
  research_round?: {experiment_id:string; run_id?:string; source_run_id?:string};
  experiment?: GoalExperiment | null;
  files?: GoalFile[];
  batches?: GoalBatch[];
  batch_revision?: string;
  batch_usage?: BatchUse[];
  history?: {goal_id:string; objective:string; count:number; status:string; saved_at:string}[];
  data_wait_started_at?: number;
  data_due_at?: number | null;
  data_request?: string;
  revision?: number;
  completion_verified?: boolean;
  validation?: { validator?: string };
  verification_gaps?: string[];
  waiting_questions?: boolean;
  edit_history?: {revision: number; objective: string; criteria: string; edited_at: number}[];
  progress: string; next_step: string; rounds_used: number; max_rounds: number; deadline: number;
  review_wait_started_at?: number;
  mcp_wait_started_at?: number;
  stage_message_id?: string;
  questions?: GoalQuestion[];
  received_result_identifier?: string | null;
  auto_approve_reviews?: boolean; max_auto_computations?: number; auto_approved_review_ids?: string[];
  external_runtime?: { source: 'local_snapshot' | 'unavailable'; active?: number; collecting?: number; unconfirmed?: number; observed_at?: number | null; jobs?: GoalJob[] };
};

function errorText(detail: unknown, fallback: string): string {
  if (typeof detail === 'string' && detail) return detail;
  if (Array.isArray(detail)) {
    return detail.map(item => item?.msg).filter(Boolean).slice(0, 3).join('，') || fallback;
  }
  return fallback;
}

export async function downloadGoalTable(sessionId:string, workspaceId:string, goalId:string, batch:GoalBatch) {
  const response = await fetch(`/api/sessions/${encodeURIComponent(sessionId)}/goal/${encodeURIComponent(goalId)}/batches/${encodeURIComponent(batch.id)}/original?workspace_id=${encodeURIComponent(workspaceId)}`);
  if (!response.ok) {
    const data = await response.json().catch(() => null);
    throw new Error(errorText(data?.detail,'原始表格不可用，请检查版本'));
  }
  const link = document.createElement('a');
  const url = URL.createObjectURL(await response.blob());
  link.href = url;
  link.download = batch.filename || 'data.csv';
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export async function readGoalHistory(sessionId:string, workspaceId:string, goalId:string, signal?:AbortSignal): Promise<GoalRecord> {
  const response = await fetch(`/api/sessions/${encodeURIComponent(sessionId)}/goal/history/${encodeURIComponent(goalId)}?workspace_id=${encodeURIComponent(workspaceId)}`, {signal});
  const data = await response.json().catch(() => null);
  if (!response.ok || data?.record?.goal_id !== goalId || data.record.session_id !== sessionId)
    throw new Error(errorText(data?.detail,'无法读取历史目标，请刷新后再试'));
  return data.record;
}

export async function previewGoalBatch(sessionId: string, workspaceId: string, goalId: string, batch: BatchInput, signal?: AbortSignal): Promise<GoalBatch> {
  const response = await fetch(`/api/sessions/${encodeURIComponent(sessionId)}/goal/batch-preview`, {
    method:'POST', signal, headers:{'Content-Type':'application/json'},
    body:JSON.stringify({workspace_id:workspaceId, goal_id:goalId, batch}),
  });
  const data = await response.json().catch(() => null);
  if (!response.ok || data?.batch?.id !== 'batch-' + batch.request_id) throw new Error(errorText(data?.detail, '预览失败，请核对数据后重试'));
  return data.batch;
}
export async function goalRequest(sessionId: string, workspaceId: string, body?: Record<string, unknown>, action = false, signal?: AbortSignal, previous?: GoalState | null): Promise<GoalState | null> {
  const version = !body && previous?.batches?.length && previous.batch_revision;
  const known = version ? '&known_batches=' + encodeURIComponent(version) : '';
  const response = await fetch(`/api/sessions/${encodeURIComponent(sessionId)}/goal${action ? '/action' : ''}${body ? '' : `?workspace_id=${encodeURIComponent(workspaceId)}${known}`}`, {
    method: body ? 'POST' : 'GET', signal,
    ...(body ? {headers: {'Content-Type': 'application/json', ...(body.draftHeaders as Record<string,string> | undefined)},
      body: JSON.stringify({...body, draftHeaders: undefined, workspace_id: workspaceId})} : {}),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(errorText(data?.detail, '无法读取目标状态'));
  // Only an explicit null from a successful read means there is no goal.
  if (!body && data?.goal === null) return null;
  if (!data?.goal?.id || !data.goal.status || (action && data.goal.id !== body?.goal_id)) {
    throw new Error('目标状态未确认，已保留原有内容，请稍后核对。');
  }
  if (data.goal.batches_unchanged) {
    if (!version || data.goal.id !== previous?.id || data.goal.batch_revision !== version) {
      throw new Error('实验数据版本未确认，请稍后核对。');
    }
    delete data.goal.batches_unchanged;
    data.goal.batches = previous?.batches;
  }
  return data.goal;
}
