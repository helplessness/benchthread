/** Symphony issue creation, updates and cancellation. */
import type { JobTimelineEntry, JobWorkspace } from './jobs';

const API_BASE = '';

export async function createSymphonyIssue(payload: {
  title?: string;
  description: string;
  project_slug?: string;
}): Promise<{ id: string; identifier?: string; title?: string; url?: string }> {
  const resp = await fetch(`${API_BASE}/api/symphony/issue`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.detail || '创建 Symphony 任务失败');
  }
  return data;
}

export async function createSymphonyLocalIssue(payload: {
  title?: string;
  description: string;
}): Promise<{ id: string; identifier?: string; title?: string; status?: string; tracker?: string }> {
  const resp = await fetch(`${API_BASE}/api/symphony/local-issue`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.detail || '创建本地 Symphony 任务失败');
  }
  return data;
}

export type SymphonyIssueCancelAction = {
  kind?: string;
  pid?: number;
  job_id?: string;
  process_id?: string;
  terminated?: boolean;
  reason?: string;
};

export type SymphonyIssueCancellationResult = {
  cancelled?: boolean;
  actions?: SymphonyIssueCancelAction[];
};

export type SymphonyLocalIssue = {
  id: string;
  identifier?: string;
  title?: string;
  description?: string;
  state?: string;
  tracker_status?: string;
  queue_warning?: 'local_executor_not_configured' | 'web_bridge_unavailable';
  labels?: string[];
  created_at?: string;
  updated_at?: string;
  last_turn_id?: string;
  result_summary?: string;
  error_summary?: string;
  execution_channel?: string;
  claim_owner?: string;
  claim_expires_at?: string;
  fingerprint?: string;
  resume_data?: Record<string, any>;
  cancelled_at?: string;
  execution_pid?: number | null;
  execution_started_at?: string;
  cancel_actions?: SymphonyIssueCancelAction[];
  workspace?: JobWorkspace;
  timeline?: JobTimelineEntry[];
};

// A single read owned by one navigation in one installed Web document.
// Never cache it between clicks, identities or workspace generations.
export type JobRead = {
  id: string; workspaceId: string; sessionId: string; generation: number;
  cancel: AbortController; read: ReturnType<typeof getSymphonyLocalIssues>;
};

export async function getSymphonyLocalIssues(
  limit = 20,
  sessionId = '',
  filters: {
    sessionIds?: Iterable<string>;
    workspaceId?: string;
    query?: string;
    receiptSessionId?: string;
    /** Site notifications only. Closed jobs have an id and state, not a result. */
    activity?: boolean;
    signal?: AbortSignal;
    account?: boolean;
    after?: number;
  } = {},
): Promise<{
  count: number;
  total: number;
  has_more?: boolean;
  next?: number;
  filters?: {
    session_ids: string[];
    workspace_id: string;
  };
  issues: SymphonyLocalIssue[];
  /** Client clock before the fetch. A prefetch may finish well before its panel opens. */
  readStartedAt?: number;
  unavailable?: boolean;
  denied?: boolean;
}> {
  try {
    const search = new URLSearchParams({
      limit: String(limit),
    });
    if (String(sessionId || '').trim()) {
      search.set('session_id', String(sessionId || '').trim());
    }
    const filterSessionIds = Array.from(filters.sessionIds || [])
      .map((item) => String(item || '').trim())
      .filter(Boolean);
    if (filterSessionIds.length > 0) {
      search.set('filter_session_ids', filterSessionIds.join(','));
    }
    if (String(filters.workspaceId || '').trim()) {
      search.set('workspace_id', String(filters.workspaceId || '').trim());
    }
    if (filters.query) search.set('q', filters.query);
    if (filters.receiptSessionId) search.set('receipt_session_id', filters.receiptSessionId);
    if (filters.activity) search.set('activity', 'true');
    if (filters.account) search.set('account', 'true');
    if (filters.after) search.set('after', String(filters.after));
    const url = `${API_BASE}/api/symphony/local-issues?${search.toString()}`;
    const readStartedAt = Date.now();
    const resp = filters.signal ? await fetch(url, {
      signal: filters.signal, priority: filters.query ? 'high' : 'low',
    }) : await fetch(url);
    const data = await resp.json().catch(() => ({}));
    if (resp.status === 401 || resp.status === 403) {
      return { count: 0, total: 0, issues: [], unavailable: true, denied: true };
    }
    if (!resp.ok || !Array.isArray(data?.issues)) {
      throw new Error(data?.detail || '暂时无法获取异步任务');
    }
    return {
      count: Number(data.count || 0),
      total: Number(data.total || 0),
      has_more: data.has_more === true,
      ...(Number.isSafeInteger(data.next) && data.next > 0 ? { next: data.next } : {}),
      filters: data.filters && typeof data.filters === 'object'
        ? {
            session_ids: Array.isArray(data.filters.session_ids) ? data.filters.session_ids : [],
            workspace_id: String(data.filters.workspace_id || ''),
          }
        : undefined,
      issues: data.issues,
      readStartedAt,
    };
  } catch (e) {
    if (!filters.signal?.aborted) console.error('Symphony local issues error:', e);
    return {
      count: 0,
      total: 0,
      issues: [],
      unavailable: true,
    };
  }
}

function trackerPath(project?: JobWorkspace) {
  const url = API_BASE + '/api/symphony/local-issue';
  if (!project) return url;
  if (!project.workspace_id || !project.workspace_generation) throw Error('无法核对原项目，请刷新任务列表。');
  return url + '?' + new URLSearchParams({ workspace_id: project.workspace_id,
    workspace_generation: String(project.workspace_generation) });
}

export async function deleteSymphonyLocalIssue(payload: {
  id?: string;
  identifier?: string;
  forget_unresolved_submission?: boolean;
}, project?: JobWorkspace): Promise<{
  status: string;
  issue?: SymphonyLocalIssue;
}> {
  const resp = await fetch(trackerPath(project), {
    method: 'DELETE',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || !['deleted', 'already_deleted'].includes(data?.status)) {
    throw new Error(data?.detail || '未能确认删除结果，请刷新看板核对。');
  }
  return data;
}

export type SymphonyLocalIssueBatchDeleteResult = {
  id: string;
  identifier: string;
  status: 'deleted' | 'already_deleted' | 'duplicate' | 'failed' | string;
  status_code?: number;
  error?: string;
  cancellation?: SymphonyIssueCancellationResult | null;
};

export async function batchDeleteSymphonyLocalIssues(
  issues: Array<{ id?: string; identifier?: string; forget_unresolved_submission?: boolean }>,
  cancelActive = true,
): Promise<{
  status: 'deleted' | 'partial' | 'failed' | string;
  requested_count: number;
  deleted_count: number;
  failed_count: number;
  results: SymphonyLocalIssueBatchDeleteResult[];
}> {
  const resp = await fetch(`${API_BASE}/api/symphony/local-issues/batch-delete`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ issues, cancel_active: cancelActive }),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || !Array.isArray(data?.results) || data.results.length !== issues.length
      || !data.results.every((row: SymphonyLocalIssueBatchDeleteResult) =>
        ['deleted', 'already_deleted', 'duplicate', 'failed'].includes(row?.status))) {
    throw new Error(data?.detail || '未能确认批量删除结果，请刷新看板核对。');
  }
  return {
    status: String(data.status || ''),
    requested_count: Number(data.requested_count || 0),
    deleted_count: Number(data.deleted_count || 0),
    failed_count: Number(data.failed_count || 0),
    results: data.results,
  };
}

export async function updateSymphonyLocalIssue(payload: {
  id?: string;
  identifier?: string;
  title?: string;
  description?: string;
  state?: string;
  labels?: string[];
}, project?: JobWorkspace): Promise<{
  status: string;
  refresh_triggered?: boolean;
  issue?: SymphonyLocalIssue;
  cancellation?: SymphonyIssueCancellationResult | null;
}> {
  const resp = await fetch(trackerPath(project), {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.detail || '更新本地 Symphony 任务失败');
  }
  return data;
}
