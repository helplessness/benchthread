import type { Session } from '../stores/session';

export type WorkspaceListPreferences = { grouped:boolean; order:string[]; pinned:string[]; collapsed:string[]; names:Record<string,string> };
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
  // ChatView stops polling on navigation. Without an open socket, the last
  // runtime seen in that view can stay "running" long after the turn ended.
  if (live || session.chat_running === undefined) return runtime;
  return { ...runtime, isRunning: session.chat_running || session.status === 'running', runningTool: null };
}

export function sessionIsRunning(session: Session, runtime: { isRunning: boolean; runningTool?: unknown }) {
  const counts = session.task_runtime?.active_counts;
  return Boolean(runtime.isRunning || runtime.runningTool
    || ['ready', 'running', 'recovering', 'waiting_external'].includes(session.goal_status || '')
    || counts?.running || counts?.waiting_external);
}

export type SessionActivity = 'running' | 'unread';

export function sessionActivity(session: Session, running: boolean): SessionActivity | undefined {
  if (session.is_archived) return;
  if (running) return 'running';
  if (unreadReplyId(session) || (session.async_completion_unread_count || 0) > 0) return 'unread';
}

export function workspaceActivity(sessions: Session[], running: (session: Session) => boolean) {
  const activity = new Map<string, SessionActivity>();
  for (const session of sessions) {
    const key = sessionWorkspaceKey(session);
    if (activity.get(key) === 'running') continue;
    const state = sessionActivity(session, running(session));
    if (state) activity.set(key, state);
  }
  return activity;
}

/** Identity-based accent stays stable across aliases, filtering and reordering. */
export function workspaceAccentHue(id: string): number {
  let hash = 2166136261;
  for (const character of id) hash = Math.imul(hash ^ character.codePointAt(0)!, 16777619);
  return (hash >>> 0) % 360;
}
