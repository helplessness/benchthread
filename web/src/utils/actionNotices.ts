import type { QuestionHistoryItem, Session } from '../stores/session';
import type { FindingRequest } from '../api/findingReviews';
import { isOpenSession, researchLink } from './sessionPlaces';
import { sessionWorkspaceId, type RuntimeNotice } from './sessionRuntimeNotices';

type Interaction = { session_id: string; request_id: string };
type Live = { permissionRequest?: Interaction | null; questionRequest?: Interaction | null };
export type ResearchActions = {
  available: boolean;
  bell: number;
  pending: string[];
  actions?: RuntimeNotice[];
  incomplete?: boolean;
};

export function noticeIdentity(n: RuntimeNotice) {
  const type = n.action || (n.page === 'runtime-workflow' ? 'workflow' : n.page);
  const id = n.reviewId || n.externalId;
  // Runtime IDs are the only safe fallback for legacy sources without an action ID.
  return JSON.stringify([n.workspaceId, type, id || [n.sessionId, n.runtimeId]]);
}

export function distinctRequests(items: RuntimeNotice[]) {
  const unique = new Map<string, RuntimeNotice>();
  for (const item of items) {
    const key = noticeIdentity(item);
    if (!unique.has(key)) unique.set(key, item);
  }
  return [...unique.values()];
}

/** All inputs are already filtered by account/site. Do not count a session priority as a request. */
export function actionNotices(
  sessions: Session[],
  reviews: RuntimeNotice[],
  findings: FindingRequest[],
  runtime: (id: string) => Live,
  live: (id: string) => boolean,
  history: QuestionHistoryItem[]
) {
  const open = new Map(sessions.filter(isOpenSession).map((s) => [s.session_id, s]));
  const decisions = history.filter((q) => q.status !== 'pending');
  const result: RuntimeNotice[] = [];
  for (const session of open.values()) {
    const sessionId = session.session_id,
      workspaceId = sessionWorkspaceId(session);
    if (!workspaceId) continue;
    const local = live(sessionId) ? runtime(sessionId) : undefined;
    const add = (action: 'permission' | 'question', id?: string) => {
      if (
        !id ||
        (action === 'question' && decisions.some((q) => q.session_id === sessionId && q.request_id === id))
      )
        return;
      const label = action === 'permission' ? '等待授权' : '等待回答';
      result.push({
        kind: 'review',
        page: 'review',
        action,
        sessionId,
        workspaceId,
        runtimeId: action + ':' + id,
        externalId: id,
        title: label + ' · ' + (session.title || '未命名会话'),
      });
    };
    add(
      'permission',
      local?.permissionRequest?.session_id === sessionId
        ? local.permissionRequest.request_id
        : session.pending_permission_id
    );
    for (const id of session.pending_question_ids || []) add('question', id);
    if (local?.questionRequest?.session_id === sessionId) add('question', local.questionRequest.request_id);
    if (local)
      for (const q of history)
        if (q.session_id === sessionId && q.status === 'pending') add('question', q.request_id);
  }
  for (const n of reviews) {
    const session = open.get(n.sessionId);
    if (!session || n.kind !== 'review') continue;
    const workspaceId = sessionWorkspaceId(session);
    if (!workspaceId || (n.workspaceId && workspaceId !== n.workspaceId)) continue;
    result.push({ ...n, workspaceId });
  }
  for (const f of findings) {
    const s = open.get(f.session_id);
    if (!s || !f.review_id || sessionWorkspaceId(s) !== f.workspace_id || researchLink(s) !== f.research_id)
      continue;
    const waiting = f.running === true;
    result.push({
      kind: waiting ? 'async' : 'review',
      page: 'review',
      action: 'finding',
      workspaceId: f.workspace_id,
      sessionId: s.session_id,
      externalId: f.review_id,
      runtimeId: 'finding:' + f.review_id,
      finding: f,
      revision: String(f.revision),
      title: (waiting ? '正在退修' : '待复核') + ' · ' + (s.title || '研究报告'),
      progress: f.total ? f.done + '/' + f.total : '第 ' + f.finding_revision + ' 版',
    });
  }
  return distinctRequests(result);
}
