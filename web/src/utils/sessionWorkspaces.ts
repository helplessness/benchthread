import type { Session } from '../stores/session';

// A typed name and a selected row are mutually exclusive destinations.
// The server may return an opaque id even for a human-readable name.
export async function resolveTaskWorkspace(
  rows: readonly { name: string; display_name?: string; project_name?: string }[],
  selected: string,
  input: string,
  create: (label: string) => Promise<string | undefined>,
): Promise<string | undefined> {
  const label = input.trim();
  if (label) {
    if (rows.some(row => [row.name, row.display_name, row.project_name].includes(label))) {
      throw new Error('同名工作区已存在，请在列表中选择，或换个名称。');
    }
    return create(label);
  }
  if (!selected || !rows.some(row => row.name === selected)) throw new Error('请重新选择工作区。');
  return selected;
}

export type WorkspaceListPreferences = { grouped:boolean; order:string[]; pinned:string[]; collapsed:string[]; names:Record<string,string> };
export type FolderView = { alias: string; pinned: boolean; rank: number };
export type FolderOperation = 'pin' | 'unpin' | 'order' | 'rename';
type FolderItem = { folder?: FolderView };

// Site settings come from the authenticated account index. Keep collapse and
// the grouped/flat switch local to the view, without persisting station names.
export function siteFolderPreferences<T extends FolderItem>(rows: T[], key: (row: T) => string,
  view: WorkspaceListPreferences): WorkspaceListPreferences {
  const names: Record<string, string> = {}, pinned: string[] = [];
  const rank = (r: T) => r.folder && r.folder.rank >= 0 ? r.folder.rank : Number.MAX_SAFE_INTEGER;
  const order = [...rows].sort((a, b) => rank(a) - rank(b)).map(row => {
    const id = key(row);
    if (row.folder?.alias) names[id] = row.folder.alias;
    if (row.folder?.pinned) pinned.push(id);
    return id;
  });
  return { grouped: view.grouped, collapsed: view.collapsed, names, pinned, order };
}

export function folderCommand(operation: FolderOperation, items: {workspace_id: string; generation: number}[], label?: string) {
  const projects = items.map(({workspace_id, generation}) => ({ workspace_id, generation }));
  return { action: 'organize', operation, projects, ...(operation === 'rename' ? { label } : {}) };
}

/** Keep opaque directory keys for API calls; use a human label even while the list loads. */
export function workspaceDisplayLabel(id: string, label?: string) {
  return label && label !== id ? label : /^ws-[0-9a-f]{24}$/.test(id) ? '工作区' : id;
}
export const workspaceListDefaults = ():WorkspaceListPreferences => ({grouped:false,order:[],pinned:[],collapsed:[],names:{}});
export function parseWorkspaceList(raw:string|null):WorkspaceListPreferences {
  const result=workspaceListDefaults();
  try {
    const value=JSON.parse(raw||'{}');result.grouped=value?.grouped===true;
    for(const key of ['order','pinned','collapsed'] as const)if(Array.isArray(value?.[key]))result[key]=[...new Set<string>(value[key].filter((id:unknown)=>typeof id==='string'))];
    if(value?.names&&typeof value.names==='object'&&!Array.isArray(value.names))result.names=Object.fromEntries(Object.entries(value.names).filter((entry):entry is [string,string]=>typeof entry[1]==='string'&&!!entry[1].trim()));
  }catch{/* Corrupt display preferences must never hide sessions. */}
  return result;
}
export function sessionWorkspaceKey(session:{workspace_id?:string;workdir?:string;workdir_name?:string}) {
  return session.workspace_id?`id:${session.workspace_id}`:session.workdir?`path:${session.workdir}`:session.workdir_name?`name:${session.workdir_name}`:'unassigned';
}

export function unreadReplyId(session?: Session | null) {
  if (session?.completed_reply_id && session.completed_reply_id !== session.viewed_reply_id) return session.completed_reply_id;
}

export function sidebarRuntime<T extends { isRunning: boolean; runningTool?: unknown }>(
  session: Session, runtime: T, live: boolean,
) {
  // ChatView stops polling on navigation. The old turn and its prompts may
  // have finished elsewhere. The sidebar reads pending IDs from the summary.
  if (live || session.chat_running === undefined) return runtime;
  return { ...runtime, isRunning: session.chat_running || session.status === 'running',
    runningTool: null, questionRequest: null, permissionRequest: null };
}

export function sessionIsRunning(session: Session, runtime: { isRunning: boolean; runningTool?: unknown }) {
  const counts = session.task_runtime?.active_counts;
  return Boolean(runtime.isRunning || runtime.runningTool
    || ['ready', 'running', 'recovering', 'waiting_external'].includes(session.goal_status || '')
    || counts?.running || counts?.waiting_external);
}

export const activityLabels = {
  unread: { priority: 1, session: '已完成，尚未查看', workspace: '有已完成的任务尚未查看' },
  running: { priority: 2, session: '运行中', workspace: '有任务正在运行' },
  review: { priority: 3, session: '等待审核', workspace: '有任务等待人工审核' },
  question: { priority: 4, session: '等待回答', workspace: '有问题等待回答' },
  permission: { priority: 5, session: '等待授权', workspace: '有操作等待授权' },
} as const;
export type SessionActivity = keyof typeof activityLabels;
type PendingAction = Exclude<SessionActivity, 'running' | 'unread'>;

export function sessionActivity(session: Session, running: boolean, action?: PendingAction): SessionActivity | undefined {
  if (session.is_archived) return;
  // A turn can stay alive while a question or approval is blocking it.
  // Use the reconciled action, not raw question IDs from an older poll.
  if (action === 'permission') return 'permission';
  if (action === 'question' || session.goal_status === 'waiting_answer') return 'question';
  if (action === 'review' || session.goal_status === 'waiting_review' || session.task_runtime?.active_counts?.waiting_review) return 'review';
  if (running) return 'running';
  if (unreadReplyId(session) || (session.async_completion_unread_count || 0) > 0) return 'unread';
}

export function workspaceActivity(
  sessions: Session[],
  running: (session: Session) => boolean,
  pendingAction?: (session: Session) => PendingAction | undefined,
) {
  const activity = new Map<string, SessionActivity>();
  for (const session of sessions) {
    const key = sessionWorkspaceKey(session);
    const current = activity.get(key);
    const state = sessionActivity(session, running(session), pendingAction?.(session));
    if (state && (!current || activityLabels[state].priority > activityLabels[current].priority)) {
      activity.set(key, state);
    }
  }
  return activity;
}

/** Identity-based accent stays stable across aliases, filtering and reordering. */
export function workspaceAccentHue(id: string): number {
  let hash = 2166136261;
  for (const character of id) hash = Math.imul(hash ^ character.codePointAt(0)!, 16777619);
  return (hash >>> 0) % 360;
}
