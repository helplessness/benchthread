import type { BatchInput, GoalBatch, GoalJob } from '../api/goalMode';

export const sourceLabels = {measurement:'实测', prediction:'预测', literature:'文献'};
export function affectedBaselines(rows: Pick<GoalBatch, 'id' | 'baseline_id'>[], correction?:string) {
  const affected = new Set<string>();
  if (correction) affected.add(correction);
  for (const row of rows) {
    if (row.baseline_id && affected.has(row.baseline_id)) affected.add(row.id);
  }
  return affected;
}
export const jobStatus: Record<string,string> = {
  queued:'排队中', running:'运行中', waiting_external:'等待远端', collecting:'收取结果中',
  completed:'待核对回执', failed:'失败', cancelled:'已取消', canceled:'已取消', timeout:'等待超时', timed_out:'等待超时',
  terminated:'已终止', unknown:'待同步',
};

export function jobLabel(job: GoalJob) {
  if (job.validated) return '回执已核验';
  if (job.validated === false && job.status === 'completed') return '回执未通过';
  if (job.sync_error) return '同步异常';
  if (['queued','waiting_external','unknown'].includes(job.status)) {
    if (job.dispatched) return '执行端已接单';
    if (job.accepted) return '本地已受理';
  }
  if (job.pending_receipt) return '回执待同步';
  return jobStatus[job.status] || '待同步';
}

export function jobStamp(job: GoalJob) {
  return job.received_at || job.heartbeat_at || job.updated_at || job.created_at;
}

export function jobProgress(job: GoalJob, now: number) {
  const live = ['queued','running','waiting_external','collecting','unknown'].includes(job.status);
  const stamp = jobStamp(job);
  const stale = (live || job.pending_receipt) && stamp && now - stamp > 1800;
  if (job.validated) return {priority: 2, hint: ''};
  if (job.sync_error) return {priority: 0, hint: '结果同步遇到问题，请打开原作业核对。无需重新提交。'};
  if (job.validated === false && job.status === 'completed')
    return {priority: 0, hint: '结果已返回，但未通过核验，暂不能用作预测数据。'};
  if (stale) return {priority: 0, hint: '超过 30 分钟没有新记录，请打开原作业核对进度。'};
  if (['failed', 'terminated', 'timeout', 'timed_out'].includes(job.status)) return {priority: 0, hint: '请查看原作业的结束原因。'};
  if (job.accepted && !job.dispatched && ['queued','waiting_external','unknown'].includes(job.status))
    return {priority: 1, hint: '已进入本地队列，尚未收到执行端的接单记录。'};
  if (job.pending_receipt || job.status === 'collecting') return {priority: 1, hint: '正在等待结果和回执同步。'};
  return {priority: live ? 1 : 2, hint: ''};
}

export function localStamp(time?: number | null) {
  if (!time) return '暂无时间记录';
  return new Date(time * 1000).toLocaleString('zh-CN', {month:'numeric', day:'numeric', hour:'2-digit', minute:'2-digit', hour12:false});
}

export function readValues(text: string) {
  const parts = text.trim().split(/\s*[,，;；]\s*|\s+/);
  if (parts.length > 1000) throw new Error('每批最多 1000 个读数，请拆分记录');
  if (parts.some(v => !/^[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?$/i.test(v) || !Number.isFinite(Number(v)))) {
    throw new Error('请填写数值，检查是否有空项或缺失值。多个读数用空格、换行或逗号分隔。');
  }
  return parts.map(Number);
}

export function batchResult(batch: GoalBatch) {
  if (batch.issues.length) return batch.issues.join('，');
  if (batch.meets_threshold != null) return batch.meets_threshold ? '均值达标' : '均值未达标';
  return batch.baseline_id ? '可比较' : '已记录';
}

export function thresholdLabel(b: Pick<BatchInput, 'direction' | 'threshold'>) {
  return b.threshold == null ? '未设阈值' : (b.direction === 'ge' ? '≥ ' : '≤ ') + b.threshold;
}

export function resultNumber(value: number) {
  return String(Number(value.toPrecision(8)));
}

export function newBatchId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');
}

export function tableContent(file: File): Promise<string> {
  if (file.size > 1024 * 1024) throw new Error('每批文件上限 1 MiB，请拆分后导入');
  if (!file.size || !/\.(csv|tsv)$/i.test(file.name)) throw new Error('请选择非空的 CSV 或 TSV 文件');
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(',')[1]);
    reader.onerror = () => reject(new Error('读取表格失败，请重新选择'));
    reader.readAsDataURL(file);
  });
}
