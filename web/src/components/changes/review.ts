export type Tab = 'task' | 'git' | 'history';
export type Area = 'task' | 'work' | 'staged' | 'history';
export type Stats = { added?: number; removed?: number; binary?: boolean };
export type FileChange = Stats & {
  path: string; status: string; old?: string; token?: string; submodule?: boolean;
  receipt?: number; folder?: string;
};
export type ReviewFile = FileChange & { area: Area; key: string };
export type Repository = { id: string; name: string; writable: boolean; count?: number };
export type Status = {
  branch: string; head: string; version: string; upstream: string; blocked: boolean;
  ahead: number; behind: number; staged: FileChange[]; work: FileChange[];
  remote?: { name: string; branch: string; fetch: string; push: string };
};
export type Commit = { id: string; title: string; author: string; date: number };
export type Log = { commits: Commit[]; more: boolean };
export type Preview = {
  diff: string; notice?: string; confirmation?: string; conflict?: boolean; action?: string;
};
export type DraftPreview = { model: string; provider: string; context: string; approval: string };
export type Action = 'repos' | 'status' | 'stage' | 'unstage' | 'discard' | 'commit' | 'pull' | 'push'
  | 'diff' | 'history' | 'files' | 'message_preview' | 'message';
export type Task = { files: FileChange[]; notice?: string };

export const statusLabels: Record<string, string> = {
  A: '新增', M: '修改', D: '删除', R: '重命名', C: '复制', U: '冲突', T: '类型变化', '?': '未跟踪',
  W: '写入', F: '副本改动',
};
export const fileName = (path: string) => path.slice(path.lastIndexOf('/') + 1);
export const folderName = (path: string) => path.includes('/') ? path.slice(0, path.lastIndexOf('/')) : '';
export function rows(area: Area, files: FileChange[] = []): ReviewFile[] {
  return files.map(file => ({ ...file, area, key: JSON.stringify([area, file.receipt, file.path]) }));
}
export const errorText = (error: unknown) => error instanceof Error ? error.message : '读取失败，请刷新重试。';

async function request<T>(url: string, signal: AbortSignal, data?: object): Promise<T> {
  const res = await fetch(url, data === undefined ? { signal } : {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data), signal,
  });
  const result = await res.json().catch(() => null);
  if (!res.ok || !result) throw new Error(typeof result?.detail === 'string' ? result.detail : '请求失败，请刷新重试。');
  return result;
}

export function reviewClient(workspace: string, session: string, isolated: boolean, signal: AbortSignal) {
  const base = '/api/sessions/' + encodeURIComponent(session);
  const query = '?workspace_id=' + encodeURIComponent(workspace);
  const direct = base + '/direct-changes' + query;
  const fork = base + '/agent-workspace';
  return {
    git<T>(action: Action, fields: object = {}, abort = signal) {
      return request<T>('/api/desktop/git', abort, { workspace_id: workspace, action, ...fields });
    },
    turn(turn_user:string) {
      return request<FileChange[]>(direct, signal, {turn_user});
    },
    turnPreview(turn_user:string, receipt:number, confirmation?:string) {
      return request<Preview>(direct, signal, {turn_user, receipt, confirmation});
    },
    async task(): Promise<Task> {
      if (!session) return { files: [] };
      if (!isolated) {
        const choices = await request<FileChange[]>(direct, signal, { review: true });
        return { files: choices.map(item => ({ ...item, status: item.status || 'W' })) };
      }
      const status = await request<{relative_to_start: boolean; changed_files: string[]; error?: string}>(fork + query, signal);
      if (status.error) throw new Error('隔离副本的差异未能完整读取。');
      return {
        files: status.changed_files.map(path => ({ path, status: 'F' })),
        notice: status.relative_to_start ? '' : '相对 Git 提交的差异，可能包含创建副本前的编辑。',
      };
    },
    inspect(item: FileChange, confirmation?: string, abort = signal) {
      return isolated
        ? request<Preview>(fork + '/file' + query, abort, { path: item.path, confirmation })
        : request<Preview>(direct, abort, { receipt: item.receipt, confirmation, review: true });
    },
  };
}
