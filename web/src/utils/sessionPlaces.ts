import type { Session } from '../stores/session';
import type { ComposerDraft, RoundRef } from '../stores/composer';
import type { ResearchSessionTab } from '../components/ResearchSessionPanel';
import { sessionWorkspaceId } from './sessionRuntimeNotices';

export const sessionTabNames = {
  task: '当前任务', overview: '研究概览', hypotheses: '假说', experiments: '实验与分支',
  evidence: '证据', findings: '结论', continuation: '持续研究',
} satisfies Record<'task' | ResearchSessionTab, string>;
export type SessionTab = keyof typeof sessionTabNames;
export type ProjectScope = { workspaceId: string; researchId: string; title?: string };
export type Continuation = ProjectScope & { sessionId?: string; prompt?: string; roundRef?: RoundRef };
export type SessionFilter = 'all' | 'general' | 'research' | 'project';

type SessionLink = { mode?: string; research_id?: string; metadata?: Record<string, unknown> };
export function researchLink(item?: SessionLink | null): string {
  // Explicit general mode wins over old metadata left in a cached session.
  if ((item?.mode || item?.metadata?.mode) !== 'research') return '';
  return String(item?.research_id ?? item?.metadata?.research_id ?? '').trim();
}

export function projectOf(session?: Session | null): ProjectScope | undefined {
  const workspaceId = sessionWorkspaceId(session), researchId = researchLink(session);
  if (session && !session.is_archived && researchId && workspaceId) return { workspaceId, researchId };
}

export function inProject(session: Session, project: ProjectScope) {
  return isOpenSession(session) && !!project.researchId && !!project.workspaceId
    && sessionWorkspaceId(session) === project.workspaceId && researchLink(session) === project.researchId;
}

export function isOpenSession(session: Session) {
  return !!session.session_id && !session.is_archived && !session.archive_locked && !session.metadata?.parent_session_id;
}

export function sessionPlaceKey(identity: string, session?: Session | null): string {
  if (!identity || !session || !isOpenSession(session)) return '';
  const workspace = sessionWorkspaceId(session);
  return workspace ? JSON.stringify([identity, workspace, session.session_id, researchLink(session)]) : '';
}

export function sessionTitle(session: Session) {
  return session.title?.trim() || session.messages[0]?.content?.split('\n')[0]?.slice(0, 64) || '未命名会话';
}

export function filterSessionChoices(
  sessions: Session[], filter: SessionFilter, query: string, project?: ProjectScope,
  workspaceLabel: (id: string) => string = id => id,
) {
  const words = query.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
  return sessions.filter(item => {
    if (!isOpenSession(item)) return false;
    const research = researchLink(item);
    if (filter === 'project' && (!project || !inProject(item, project))) return false;
    if (filter === 'general' && research || filter === 'research' && !research) return false;
    if (!words.length) return true;
    const workspace = sessionWorkspaceId(item);
    const label = [sessionTitle(item), workspace, workspaceLabel(workspace), research].join(' ').toLocaleLowerCase();
    return words.every(word => label.includes(word));
  });
}

export function hasSessionDraft(draft: ComposerDraft) {
  return Boolean(draft.text.trim() || draft.files.length || draft.structureRefs?.length || draft.selectedSkills?.length || draft.roundRef);
}

export function continuationText(request: Continuation) {
  const project = request.title?.trim() ? `课题“${request.title.trim()}”` : '本会话关联的课题';
  return request.prompt?.trim() || `请接续${project}，先读取研究摘要、未解决问题和冲突，再说明下一步建议。不要自动开始持续运行。`;
}

export function prepareContinuation(draft: ComposerDraft, request: Continuation) {
  const ref = request.roundRef;
  if (ref && (ref.research_id !== request.researchId || !ref.run_id || !ref.experiment_id)) {
    throw new Error('运行记录与目标课题不一致，请重新选择。');
  }
  if (draft.roundRef && (draft.roundRef.research_id !== request.researchId || ref &&
    (ref.run_id !== draft.roundRef.run_id || ref.experiment_id !== draft.roundRef.experiment_id))) {
    throw new Error('草稿已关联另一轮运行，请先处理原引用。');
  }
  const text = continuationText(request);
  const duplicate = draft.text === text || draft.text.endsWith('\n\n' + text);
  return {
    text: duplicate ? draft.text : [draft.text, text].filter(Boolean).join('\n\n'),
    roundRef: ref || draft.roundRef,
  };
}

// Only keep reading state for live sessions in this window. No file contents,
// drafts or citations are serialized into the workspace preferences.
export class SessionPlaces<T> {
  private entries = new Map<string, T>();
  constructor(private readonly limit = 80) {}
  get(key: string) { return this.entries.get(key); }
  remember(key: string, value: T) {
    if (!key) return;
    this.entries.delete(key);
    this.entries.set(key, value);
    if (this.entries.size > this.limit) this.entries.delete(this.entries.keys().next().value!);
  }
  retain(keys: Set<string>) {
    for (const key of this.entries.keys()) if (!keys.has(key)) this.entries.delete(key);
  }
}
