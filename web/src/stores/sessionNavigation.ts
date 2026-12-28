import { batch } from 'solid-js';
import { bootstrapSession, getSession, markSessionAsyncCompletionsRead } from '../api/client';
import type { SessionDetailView, SessionSummary } from '../api/sessions';
import { markStationHistory, mergeWithLocalSyntheticMessages, shouldApplySessionSelection } from '../utils/messageSnapshots';
import { restoredSchedulerMode } from '../utils/schedulerCapabilities';
import { isFixedTeamBootstrapAgent } from '../utils/teamRegistry';
import { isOpenSession, researchLink, sessionPlaceKey } from '../utils/sessionPlaces';
import { sessionStore, type Session } from './session';

export function sessionTimestamp(value: unknown, fallback = Date.now()) {
  const raw = Number(value);
  if (!Number.isFinite(raw) || raw <= 0) return fallback;
  return raw < 1_000_000_000_000 ? raw * 1000 : raw;
}

// The initial workspace load and sidebar refresh use the same projection.
// A summary never replaces hydrated messages or local execution preferences.
export function sessionFromSummary(item: SessionSummary, known?: Session): Session {
  const mode = item.mode === 'research' ? 'research' : 'general';
  const researchId = mode === 'research' ? item.research_id || '' : '';
  return {
    session_id: item.session_id, title: item.title, status: item.status,
    is_archived: Boolean(item.is_archived),
    archived_at: item.archived_at ? sessionTimestamp(item.archived_at) : undefined,
    messages: [], created_at: sessionTimestamp(item.created_at), updated_at: sessionTimestamp(item.updated_at),
    agent_name: item.agent_name || '', workspace_id: item.workspace_id || '',
    workdir: item.workdir, workdir_name: item.workdir_name, task_runtime: item.task_runtime,
    goal_terminal_status: item.goal_terminal_status, goal_status: item.goal_status,
    chat_running: item.chat_running,
    ...(item.completed_reply_id !== undefined && { completed_reply_id: item.completed_reply_id }),
    async_completion_unread_count: Number(item.async_completion_unread_count || 0),
    pending_question_ids: item.pending_question_ids, pending_permission_id: item.pending_permission_id,
    mode, research_id: researchId, mode_source: item.mode_source || 'default',
    archive_cause: item.archive_cause || '', archive_locked: Boolean(item.archive_locked),
    scheduler_mode: known?.scheduler_mode || 'supervisor',
    ...(known?.metadata && { metadata: {...known.metadata, mode, research_id: researchId, mode_source: item.mode_source} }),
  };
}

// The API already sanitizes visible messages. Keep runtime notes, timestamps
// and locally generated messages when replacing the cached snapshot.
export function sessionFromDetail(data: SessionDetailView): Session {
  const local = sessionStore.currentSessionId() === data.session_id
    ? sessionStore.messages()
    : sessionStore.sessions().find(item => item.session_id === data.session_id)?.messages || [];
  const researchId = researchLink(data);
  return {
    session_id: data.session_id,
    title: data.title,
    status: data.status,
    is_archived: Boolean(data.is_archived),
    archived_at: data.archived_at ? sessionTimestamp(data.archived_at) : undefined,
    messages: mergeWithLocalSyntheticMessages(local, data.messages),
    created_at: sessionTimestamp(data.created_at),
    updated_at: sessionTimestamp(data.updated_at),
    agent_name: data.agent_name || '',
    workspace_id: data.workspace_id || data.metadata?.workspace_id || '',
    workdir: data.workdir || '',
    workdir_name: data.workdir_name || '',
    mode: researchId ? 'research' : 'general',
    research_id: researchId,
    mode_source: data.mode_source || '',
    archive_cause: data.archive_cause || '',
    archive_locked: Boolean(data.archive_locked),
    scheduler_mode: restoredSchedulerMode(data.metadata),
    metadata: data.metadata || {},
  };
}

type OpenOptions = {
  // A selection in the desktop's combined tree comes from a different
  // catalogue snapshot. Check the real Web detail before changing selection.
  station?: { workspace_id: string; generation: number; signal?: AbortSignal; until?: number };
  hydrate?: boolean;
  // Draft changes and links from the research center require a fresh server
  // record matching the exact target shown in the preview before navigating.
  expected?: Session;
  onVerified?: (session: Session) => void;
};

export function createSessionNavigator(
  owner: () => string, disposed: () => boolean, home: () => void,
  onUnavailable?: (message: string) => void,
) {
  let revision = 0;
  let loading = '';
  const open = async (id: string, options: OpenOptions = {}): Promise<boolean> => {
    const initial = sessionStore.currentSessionId();
    const scope = owner();
    const expectedKey = sessionPlaceKey(scope, options.expected);
    if (!id || !scope || disposed()) return false;
    if (options.expected && (!expectedKey || options.expected.session_id !== id)) return false;
    if (options.hydrate && (loading || initial && initial !== id)) return false;
    if (!options.expected && !options.station && !options.hydrate && initial === id && loading === id) {
      home();
      return true;
    }
    const request = ++revision;
    loading = id;
    const valid = () => !disposed() && scope === owner() && request === revision;
    if (!options.expected && !options.station && !options.hydrate) {
      batch(() => { sessionStore.switchSession(id); home(); });
    }
    try {
      let unavailable = false;
      const station = options.station;
      const data = await getSession(id, { bustCache: true, signal: station?.signal, onUnavailable: () => { unavailable = true; } });
      if (!valid() || station?.signal?.aborted || (station?.until !== undefined && Date.now() >= station.until)) return false;
      if (options.expected || options.station) {
        if (initial !== sessionStore.currentSessionId()) return false;
      } else if ((!options.hydrate || initial) && sessionStore.currentSessionId() !== id ||
        !shouldApplySessionSelection(sessionStore.currentSessionId(), id, request, revision)) return false;
      if (unavailable || data?.session_id === id && (data.parent_id || data.is_archived || data.archive_locked)) {
        // Only remove an inaccessible local entry on an authoritative response.
        // Temporary network failures must keep the list and drafts intact.
        if (data?.is_archived || data?.archive_locked) sessionStore.markSessionArchived(id, sessionTimestamp(data.archived_at));
        else sessionStore.deleteSession(id);
        if (options.expected) throw new Error('会话已归档或不可用，请重新选择。');
        // Removing the entry may have selected another session. Leave its status alone.
        if (!options.hydrate) onUnavailable?.('会话已归档或不可用，请重新选择。');
        return false;
      }
      if (data?.session_id !== id) {
        if (options.expected) throw new Error('无法确认目标会话，请刷新会话列表后重试。');
        sessionStore.setStatus('会话读取失败，请稍后重试');
        return false;
      }
      if (options.station && ((data.workspace_id || data.workdir_name) !== options.station.workspace_id ||
          data.metadata?.workspace_generation !== options.station.generation)) return false;
      const session = sessionFromDetail(data);
      if (options.expected) {
        const current = sessionStore.sessions().find(item => item.session_id === id);
        if (!isOpenSession(session) || expectedKey !== sessionPlaceKey(scope, session)
          || expectedKey !== sessionPlaceKey(scope, current)) {
          throw new Error('目标会话已归档、解除关联或变更工作区，请重新选择。');
        }
        options.onVerified?.(session);
      }
      batch(() => {
        sessionStore.upsertSession(session);
        sessionStore.switchSession(id);
        if (station && data.messages?.length && data.metadata?.chat_version) markStationHistory(sessionStore.messages());
        if (options.expected || options.station) home();
      });
      if (options.hydrate) return true;
      if (Array.isArray(data.metadata?.async_completion_events) &&
          data.metadata.async_completion_events.some((event: { read_at?: string }) => !event?.read_at)) {
        void markSessionAsyncCompletionsRead(id).catch(error => console.error('Failed to mark async completions read:', error));
        sessionStore.setSessions(items => items.map(item => item.session_id === id
          ? { ...item, async_completion_unread_count: 0 } : item));
      }
      const agent = session.agent_name;
      if (agent && isFixedTeamBootstrapAgent(agent) && (session.metadata?.harness?.runtime_id || 'tcode-native') === 'tcode-native') {
        void bootstrapSession(agent, id).then(result => {
          if (!valid() || sessionStore.currentSessionId() !== id) return;
          sessionStore.updateSessionAgent(id, result.agent_name || agent);
          sessionStore.refreshSubagents();
        }).catch(() => {
          if (valid() && sessionStore.currentSessionId() === id) sessionStore.setStatus('固定团队初始化失败');
        });
      }
      return true;
    } finally {
      if (valid()) loading = '';
    }
  };
  return { open, invalidate: () => { revision++; loading = ''; }, revision: () => revision };
}

export type SessionNavigator = ReturnType<typeof createSessionNavigator>;
