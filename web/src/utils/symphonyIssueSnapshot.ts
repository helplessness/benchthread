import { preExecutionLabel } from '../api/compute';
import type { JobWorkspace } from '../api/jobs';
import type { SymphonyLocalIssue } from '../api/symphony';

// Bind the read to the actual objects rendered from this response. An older
// receipt (even with the same ID) must not borrow freshness from another page.
export function handoffReads(items: readonly SymphonyLocalIssue[], startedAt?: number) {
  const times = new Map<SymphonyLocalIssue, number>();
  if (startedAt && Number.isSafeInteger(startedAt) && startedAt > 0) {
    for (const item of items) {
      const proof = item.workspace?.handoff;
      const ref = item.workspace?.job_ref;
      if (proof && ref?.broker === 'tcode-site' && proof.execution_id === ref.job_id &&
        proof.execution_id === (item.identifier || item.id)) times.set(item, startedAt);
    }
  }
  return times;
}

function activeStationProof(workspace: JobWorkspace) {
  const proof = workspace.handoff;
  if (workspace.job_ref?.broker === 'tcode-site' && workspace.job_ref.job_id &&
    proof?.execution_id === workspace.job_ref.job_id &&
    ['queued', 'running', 'dispatching'].includes(proof.execution_state)) return proof;
}

export function isFinalIssueState(state?: string) {
  return ['done', 'completed', 'closed', 'failed', 'cancelled', 'canceled'].includes(String(state).trim().toLowerCase());
}

// An accepted execution can remain "running" in the ledger until a worker
// proves it stopped. Cards and detail views must agree on what's confirmed.
export function stationProgress(workspace?: JobWorkspace, state?: string) {
  if (workspace?.job_ref?.broker !== 'tcode-site') return;
  const status = state || workspace.lifecycle_status || workspace.status || workspace.issue_state;
  const reason = status === 'failed' && preExecutionLabel(workspace.reason_code);
  if (reason) return { label: reason, review: false };
  if (isFinalIssueState(status)) return;
  if (workspace.transfer_state === 'publication_held') return { label: '结果待核实', review: true };
  if (workspace.transfer_state === 'publishing') return { label: '结果保存中', review: false };
  const proof = activeStationProof(workspace);
  const expired = proof?.stop_origin === 'deadline';
  if (workspace.cancellation?.state === 'pending') return { label: '取消待确认', review: false, expired };
  if (workspace.recovery?.state === 'retry_wait' || proof?.check_state === 'unknown')
    return { label: '待核实', review: true, expired };
}

export function stationDeadline(workspace: JobWorkspace) {
  const proof = activeStationProof(workspace);
  if (!proof || isFinalIssueState(workspace.lifecycle_status || workspace.status || workspace.issue_state)) return;
  const cutoffs = [proof.time_limits?.total_deadline_ms,
    proof.execution_state === 'queued' ? proof.time_limits?.queue_deadline_ms : proof.run_deadline_ms]
    .filter((ms): ms is number => typeof ms === 'number' && Number.isSafeInteger(ms) && ms > 0 && ms <= 8.64e15);
  if (cutoffs.length) return new Date(Math.min(...cutoffs)).toLocaleString();
}

export const issueListSignature = (items: SymphonyLocalIssue[]) => JSON.stringify(
  items.map((issue) => ({
    id: issue.id,
    identifier: issue.identifier,
    title: issue.title,
    state: issue.state,
    tracker_status: issue.tracker_status,
    queue_warning: issue.queue_warning,
    updated_at: issue.updated_at,
    result_summary: issue.result_summary,
    error_summary: issue.error_summary,
    // The watcher can update the workspace after the cancellation response.
    workspace: issue.workspace && {
      workspace_id: issue.workspace.workspace_id,
      session_id: issue.workspace.session_id,
      lifecycle_status: issue.workspace.lifecycle_status,
      status: issue.workspace.status,
      tracker_status: issue.workspace.tracker_status,
      cancelled_at: issue.workspace.cancelled_at,
      completed_at: issue.workspace.completed_at,
      action_policy: issue.workspace.action_policy,
      cancellation: issue.workspace.cancellation,
      recovery: issue.workspace.recovery,
      transfer_state: issue.workspace.transfer_state,
      reason_code: issue.workspace.reason_code,
      execution_location: issue.workspace.execution_location,
      workspace_generation: issue.workspace.workspace_generation,
      site_execution: issue.workspace.site_execution,
      result_revision: issue.workspace.result_revision,
      artifact_catalog: issue.workspace.artifact_catalog,
      handoff: issue.workspace.handoff,
      job_id: issue.workspace.job_id,
      job_ref: issue.workspace.job_ref && {
        broker: issue.workspace.job_ref.broker,
        job_id: issue.workspace.job_ref.job_id,
        process_id: issue.workspace.job_ref.process_id,
      },
      artifacts: issue.workspace.artifacts,
      artifact_entries: issue.workspace.artifact_entries,
    },
    timeline: issue.timeline,
  })),
);

/** A list read may only update the detail that was open when it started. */
export function reconcileOpenIssue(
  atRequest: SymphonyLocalIssue | null,
  current: SymphonyLocalIssue | null,
  matching: SymphonyLocalIssue | undefined,
  canConfirmRemoval: boolean,
): SymphonyLocalIssue | null {
  if (!current || current !== atRequest) return current;
  return matching ?? (canConfirmRemoval ? null : current);
}
