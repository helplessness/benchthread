import { formatAsyncResultSummary, hideTargetId } from '../utils/asyncResultSummary';
import { jobStatusLabel, toolDisplayLabel } from '../utils/userFacingLabels';
import type { PhoneJob } from './connection';

export function jobName(job: PhoneJob, session?: string) {
  const label = toolDisplayLabel(job.tool || job.server);
  if (label !== '执行任务') return label;
  if (session?.trim() && !['新会话', 'New Chat'].includes(session.trim())) return session;
  return hideTargetId(job.tool || job.server || '计算任务').replace(/_/g, ' ');
}

export function jobSummary(text?: string) {
  const formatted = formatAsyncResultSummary(text);
  return hideTargetId(formatted.chatText || formatted.text);
}

export function status(job: PhoneJob) {
  if (job.sync_pending || job.status === 'unknown') return '待核实';
  const more: Record<string,string> = { waiting_external: '计算中', collecting: '收取中', waiting_user: '等你处理' };
  const label = jobStatusLabel(job.status);
  return more[job.status] || (label === job.status ? '状态更新中' : label);
}
