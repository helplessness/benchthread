import type { JobWorkspace, RuntimeJob } from '../../api/jobs';
import type { WorkflowDraft, WorkflowRun } from '../../api/workflow';
import type { WorkflowDagStage } from '../../utils/workflowDag';
import { jobStatusLabel } from '../../utils/userFacingLabels';

export type ExecutionQuestion = {
  sessionId: string;
  workspaceId?: string;
  userId?: string;
  tenantId?: string;
  label: string;
  title: string;
  prompt: string;
  summary: string;
  data: Record<string, unknown>;
};

// Share a short snapshot of displayed fields, never whole messages, raw inputs,
// commands, artifact paths, tool payloads or a task's environment.
function brief(value: unknown, limit = 160) {
  if (typeof value !== 'string') return undefined;
  const text = value.slice(0, 1500).replace(/https?:\/\/\S+/gi, '[链接]')
    .replace(/\b(?:bearer|basic)\s+\S+/ig, '[已隐藏]')
    .replace(/["']?\b(?:authorization|cookie|set-cookie|password|passwd|api[_-]?key|(?:access[_-]?|refresh[_-]?)?token|(?:app[_-]?)?secret|signature)\b["']?\s*[:=]\s*[^\r\n]*/gi, '[已隐藏]')
    .replace(/\b(?:sk-|xox[baprs]-|gh[pousr]_)[\w-]{8,}/g, '[已隐藏]')
    .replace(/(?:\/Users\/|\/home\/|\/private\/|\/tmp\/|[A-Z]:\\)\S+/gi, '[路径]')
    .replace(/\s+/g, ' ').trim();
  return text ? text.slice(0, limit) + (text.length > limit ? '…' : '') : undefined;
}

function requiredFields(contract?: Record<string, unknown>) {
  if (!Array.isArray(contract?.required)) return undefined;
  const keys = contract.required.slice(0, 12).map(item => brief(
    typeof item === 'string' ? item : item?.field || item?.name || item?.key, 64)).filter(Boolean);
  return keys.length ? keys : undefined;
}

export function workflowQuestion(stage: WorkflowDagStage, context: {
  run?: WorkflowRun | null; draft?: WorkflowDraft | null;
  templateKey?: string; templateVersion?: number; planRevision?: number;
  sessionId?: string; workspaceId?: string;
}): ExecutionQuestion {
  const {run, draft} = context;
  const state = run?.stage_states.find(s => s.stage_id === stage.stage_id);
  const diagnostic = state?.diagnostic || state?.validation_report?.diagnostic;
  const failed = state && ['failed', 'blocked', 'terminated'].includes(state.status);
  const reason = failed ? brief((diagnostic?.category !== 'unknown' && diagnostic?.message) ||
    state.last_error || state.validation_report?.checks?.find(check => !check.ok)?.message ||
    diagnostic?.message, 320) : undefined;
  const title = brief(stage.label || stage.stage_id, 64);
  const revision = run ? run.metadata.plan?.revision : draft?.definition?.revision ?? draft?.revision ?? context.planRevision;
  const conflict = run && draft && (
    run.session_id !== draft.session_id ||
    (draft.source_run_id && draft.source_run_id !== run.run_id) ||
    (run.metadata.workflow_draft_id && run.metadata.workflow_draft_id !== draft.draft_id) ||
    (run.metadata.user_id && draft.owner_user_id && run.metadata.user_id !== draft.owner_user_id) ||
    (run.metadata.workspace_id && draft.desktop_scope && run.metadata.workspace_id !== draft.desktop_scope.workspace_id)
  );
  const source = run ? '运行版本 ' + run.version : revision ? '修订 ' + revision : '工作流模板';
  return {
    sessionId: run ? (state && !conflict ? run.session_id : '') : draft ? draft.session_id : context.sessionId || '',
    workspaceId: run?.metadata.workspace_id || draft?.desktop_scope?.workspace_id || context.workspaceId,
    userId: run?.metadata.user_id || draft?.owner_user_id,
    tenantId: run?.metadata.tenant_id,
    label: '询问此节点', title: '工作流节点 · ' + title,
    summary: [source, title, reason].filter(Boolean).join(' · '),
    prompt: failed ? '请分析这个节点未完成的原因，说明依据和下一步检查建议。先不要重跑。'
      : '请解释这个节点的作用、前置条件和需要核对的内容。',
    data: {
      template_key: run ? run.template_key : draft?.template?.template_key || context.templateKey,
      template_version: run ? run.metadata.template_version : context.templateVersion,
      draft_id: run?.metadata.workflow_draft_id || draft?.draft_id, revision,
      run_id: run?.run_id, run_version: run?.version, run_status: run?.status,
      stage_id: stage.stage_id, label: title, status: state?.status || (draft ? 'draft' : 'plan'),
      attempt: state?.attempt, owner: brief(stage.owner, 64),
      depends_on: stage.depends_on?.slice(0, 12), required_inputs: requiredFields(stage.input_contract),
      required_outputs: requiredFields(stage.output_contract), error: reason,
      description: brief(stage.description, 220),
    },
  };
}

export type TaskSnapshot = {
  id?: string; title?: string; status?: string; error?: string; updatedAt?: string;
  sessionId?: string; workspaceId?: string; workspace?: JobWorkspace | null; runtime?: RuntimeJob | null;
};

export function taskQuestion(task: TaskSnapshot): ExecutionQuestion | undefined {
  const w = task.workspace;
  const jobId = w?.job_id || w?.job_ref?.job_id || w?.job_ref?.id;
  const runtime = task.runtime?.job_id === jobId ? task.runtime : null;
  const id = jobId || task.id || w?.issue_identifier || w?.run_id;
  if (!id) return;
  const sessionIds = new Set([task.sessionId, w?.session_id, runtime?.session_id].filter(Boolean));
  const owner = runtime?.owner;
  const workspaceIds = new Set([task.workspaceId, w?.workspace_id, owner?.workspace_id].filter(Boolean));
  const conflict = (w?.user_id && owner?.user_id && w.user_id !== owner.user_id)
    || (w?.tenant_id && owner?.tenant_id && w.tenant_id !== owner.tenant_id);
  const status = task.status || w?.lifecycle_status || runtime?.status || w?.status || w?.issue_state || w?.tracker_status;
  const failed = ['failed', 'error', 'blocked', 'timed_out', 'timeout', 'terminated'].includes((status || '').toLowerCase());
  const title = brief(task.title || w?.tool || w?.task_type || id, 76);
  const error = failed ? brief(task.error || w?.recovery?.error || w?.cancellation?.error ||
    w?.timeline?.slice().reverse().find(item => item.kind === 'failed')?.details, 320) : undefined;
  return {
    sessionId: !conflict && sessionIds.size === 1 && workspaceIds.size === 1 ? [...sessionIds][0]! : '',
    workspaceId: [...workspaceIds][0], userId: w?.user_id || owner?.user_id,
    tenantId: w?.tenant_id || owner?.tenant_id,
    title: '后台任务 · ' + title, label: failed ? '排查这次失败' : '询问此任务',
    summary: [title, status && jobStatusLabel(status), error].filter(Boolean).join(' · '),
    prompt: failed ? '请根据这次任务的失败记录分析原因，给出排查建议。先不要重试或重新提交。'
      : '请解释这个任务的当前状态和下一步需要注意的事项。',
    data: {
      task_id: task.id, job_id: jobId, issue_id: w?.issue_identifier, run_id: w?.run_id,
      title, status, phase: runtime?.phase, tool: brief(w?.tool || w?.task_type, 64),
      cursor: runtime?.cursor, updated_at: task.updatedAt || runtime?.updated_at || w?.completed_at || w?.last_observed_at,
      error,
    },
  };
}

export function questionRestriction(q: ExecutionQuestion, sessionId: string, workspaceId: string, identity: string) {
  if (!q.sessionId || !q.workspaceId || !q.workspaceId.trim()) return '无法确认所属会话和工作区，暂不能引用。';
  const principal = identity.replace(/^desktop\//, '');
  if ((q.userId && !principal.startsWith(q.userId + ':')) || (q.tenantId && !principal.endsWith(':' + q.tenantId))) {
    return '当前账号与记录不符，暂不能引用。';
  }
  if (workspaceId !== q.workspaceId || q.sessionId !== sessionId) return '请回到此记录所属的工作区和会话后提问。';
  return '';
}
