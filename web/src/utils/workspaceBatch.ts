import {
  deleteWorkdir, getWorkdirPurgeStatus, purgeWorkdir, restoreWorkdir,
  type DeletedWorkdirItem, type WorkdirItem,
} from '../api/workdirs';

export const batchActions = {
  trash: '移入回收站', restore: '恢复', purge: '永久删除', cleanup: '清理残留',
};
export type BatchAction = keyof typeof batchActions;
export type BatchItem = { id: string; label: string; updatedAt?: number };

export function batchCandidates(action: BatchAction, active: WorkdirItem[], deleted: DeletedWorkdirItem[]): BatchItem[] {
  if (action === 'trash') {
    return active.map(d => ({ id: d.name, label: d.project_name || d.display_name || d.name }));
  }
  return deleted.filter(d => {
    if (d.purge_running) return false;
    if (action === 'restore') return (d.status === 'deleted' || d.status === 'deleting') && d.files_present;
    if (action === 'cleanup') return d.status === 'purged' && d.residual_files;
    return d.status === 'deleted' || d.status === 'purge_failed' || d.status === 'purging';
  }).map(d => ({ id: d.workspace_id, label: d.display_name || d.workspace_id, updatedAt: d.updated_at }));
}

export async function runWorkspaceBatch(action: BatchAction, items: BatchItem[], progress: (count: number) => void) {
  const pending: BatchItem[] = [];
  const errors: string[] = [];
  const failed = (item: BatchItem, error: unknown) => {
    errors.push(item.label + '：' + (error instanceof Error ? error.message : '请刷新后核对状态'));
  };
  for (const [index, item] of items.entries()) {
    try {
      if (action === 'trash') await deleteWorkdir(item.id);
      else if (action === 'restore') await restoreWorkdir(item.id);
      else if ((await purgeWorkdir(item.id, item.updatedAt)).status !== 'purged') pending.push(item);
    } catch (error) {
      failed(item, error);
    }
    progress(index + 1 - pending.length);
  }
  // 清理请求只发一次。慢任务交给已有后台队列，不让弹窗无限阻塞。
  for (let attempt = 0; pending.length && attempt < 12; attempt++) {
    await new Promise(resolve => setTimeout(resolve, attempt ? 1000 : 250));
    for (let i = pending.length - 1; i >= 0; i--) {
      const item = pending[i];
      try {
        const state = await getWorkdirPurgeStatus(item.id);
        if (state.status === 'purging' && state.running) continue;
        if (state.status !== 'purged') failed(item, new Error(state.error || '清理未完成，请在回收站核对'));
      } catch (error) {
        failed(item, error);
      }
      pending.splice(i, 1);
      progress(items.length - pending.length);
    }
  }
  return { completed: items.length - errors.length - pending.length, errors, pending: pending.map(item => item.label) };
}
