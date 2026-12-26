import type { SymphonyLocalIssue } from '../api/symphony';

export const issueListSignature = (items: SymphonyLocalIssue[]) => JSON.stringify(
  items.map((issue) => ({
    id: issue.id,
    identifier: issue.identifier,
    title: issue.title,
    state: issue.state,
    tracker_status: issue.tracker_status,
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
