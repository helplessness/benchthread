import type { ReproductionCheck, ResearchExperiment } from '../api/research';
import type { WorkflowRun } from '../api/workflow';

export type ReproductionRun = Pick<WorkflowRun, 'run_id' | 'status' | 'metadata'>;

// Read the workspace's existing workflow feed only while the result is pending.
// The experiment itself is authoritative once its snapshot has been frozen.
export function pendingReproduction(
  item: Pick<ResearchExperiment, 'frozen_at' | 'source_experiment_id' | 'source_asset_id' | 'workflow_run_id' | 'experiment_id' | 'research_id'>,
  runs: ReproductionRun[] | null | undefined, workspace?: string,
) {
  if (!item.source_experiment_id || !item.workflow_run_id || item.frozen_at) return;
  const run = runs?.find(candidate => candidate.run_id === item.workflow_run_id);
  const meta = run?.metadata;
  if (!run || meta?.workspace_id !== workspace || meta?.research_id !== item.research_id ||
      meta?.experiment_id !== item.experiment_id || meta?.source_asset_id !== item.source_asset_id ||
      meta?.source_experiment_id !== item.source_experiment_id) return;
  return { status: run.status, terminal: ['completed', 'failed', 'error', 'cancelled', 'canceled', 'terminated'].includes(run.status) };
}

// A section that failed to load is not an empty list. Keep its label alongside
// the successful values so independent sections can still be displayed.
export async function readResearchSections<const T extends readonly Promise<unknown>[]>(
  requests: T,
  labels: NoInfer<{ [K in keyof T]: string }>,
) {
  const results = await Promise.allSettled(requests);
  return { results, unavailable: results.flatMap((result, i) => result.status === 'rejected' ? [labels[i]] : []) };
}

export function reproductionIssues(check: ReproductionCheck) {
  const key = check.template_key.slice(0, 120);
  const reason: Record<string, string> = {
    source_hypothesis_missing: '研究包缺少对应的来源假设，请联系分享者补充。',
    source_run_snapshot_missing: '来源实验没有保存运行快照，请联系分享者补充。',
    source_run_snapshot_invalid: '来源实验的输入或环境记录不完整，请联系分享者核对。',
    source_inputs_incomplete: '来源快照缺少工作流必填输入，请联系分享者补充。',
    workflow_template_missing: '来源快照没有记录工作流名称。',
    workflow_template_unavailable: `本机缺少或未启用工作流「${key}」。请先核对本机的工作流。`,
    workflow_template_unverified: `工作流「${key}」版本未核实。原包没有版本摘要，请分享者提供带摘要的研究包。`,
    workflow_template_changed: `工作流「${key}」名称相同，版本与原包不一致。请切换到原版本后再检查。`,
    workflow_approval_required: '工作流需要本机批准，请先核对已有授权。',
    git_commit_unavailable: '无法读取当前工作区的 Git 版本，请核对工作区。',
    git_commit_mismatch: '当前工作区的 Git 版本与原包不同，请切换到原版本。',
    workspace_content_mismatch: '工作区内容与来源记录不一致，请先核对本地改动。',
    target_session_required: '请先打开当前课题的研究会话。',
    target_session_unavailable: '请切换到当前课题下可用的研究会话。',
    target_session_busy: '当前会话正在运行，请在结束后再检查。',
  };
  return check.compatibility_issues.map(code => reason[code] || '复现条件还不能核实，请重新检查。').join('\n');
}

export async function confirmResearchReproduction<T>(
  ask: () => Promise<boolean>, stillCurrent: () => boolean, submit: () => Promise<T>,
) {
  if (stillCurrent() && await ask() && stillCurrent()) return submit();
}
