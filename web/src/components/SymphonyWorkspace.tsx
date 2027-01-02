import { namedSite, workspaceStorage } from '../siteSession';
import type { BoardOverview } from '../desktop-app/taskOverview';
import { handoff, handoffText, readStationResult } from '../api/compute';
import { watchStationReceipt } from '../api/viewAccess';
import { showFeedback, confirmAction } from './FeedbackDialog';
import { For, Show, createMemo, createSignal, on, onCleanup, createEffect } from 'solid-js';
import { QueueDialog, QueueToolbar } from './PanelToolbar';
import {
  batchDeleteSymphonyLocalIssues,
  deleteSymphonyLocalIssue,
  getSubagents,
  getSymphonyLocalIssues,
  updateSymphonyLocalIssue,
  type SymphonyLocalIssue, type JobRead,
} from '../api/client';
import { sessionStore } from '../stores/session';
import { createPageVisibleSignal } from '../utils/pageVisibility';
import { asyncFinalForIssue, formatAsyncResultSummary, localJobJson } from '../utils/asyncResultSummary';
import { handoffReads, isFinalIssueState, issueListSignature, reconcileOpenIssue, stationProgress } from '../utils/symphonyIssueSnapshot';
import { hasAcceptedSubmission, isDispatchingSubmission, isUnresolvedSubmission } from '../utils/unresolvedSubmission';
import HumanReviewPanel from './HumanReviewPanel';
import JobWorkspacePanel from './JobWorkspacePanel';
import WorkflowWorkspacePanel from './WorkflowWorkspacePanel';

// Only an open detail requests the full station JSON. List previews and
// completion notifications stay compact and never copy arbitrary fields.
function IssueResult(props: { issue?: SymphonyLocalIssue; lost: (job: string) => void }) {
  const fallback = () => formatAsyncResultSummary(props.issue?.result_summary);
  const receipt = createMemo(() => {
    const w = props.issue?.workspace;
    if (!namedSite || !w?.job_id || w.job_ref?.broker !== 'tcode-site' || w.job_id !== w.job_ref.job_id ||
        !w.result_revision || w.artifact_catalog || w.lifecycle_status !== 'completed' ||
        fallback().metrics) return '';
    return w.job_id + ':' + w.result_revision;
  });
  const [shown, setShown] = createSignal('');
  const [retry, setRetry] = createSignal(0);
  const [failed, setFailed] = createSignal(false);
  createEffect(() => {
    const ref = receipt();
    retry();
    setShown('');
    setFailed(false);
    if (!ref) return;
    const [job, version] = ref.split(':');
    const controller = new AbortController();
    const denied = () => {
      controller.abort();
      setShown('');
      props.lost(job);
    };
    onCleanup(() => controller.abort());
    onCleanup(watchStationReceipt(job, Number(version), denied));
    void readStationResult(job, Number(version), AbortSignal.any([controller.signal, AbortSignal.timeout(10000)]))
      .then(data => {
        if (controller.signal.aborted) return;
        if (data === null) denied();
        else setShown(data);
      }).catch(() => { if (!controller.signal.aborted) setFailed(true); });
  });
  return <Show when={receipt()} fallback={(!namedSite && localJobJson(props.issue?.workspace)) || fallback().text}>
    <Show when={!failed()} fallback={<button type="button" class="underline" onClick={() => setRetry(n => n + 1)}>暂时无法读取，点击重试</button>}>
      {shown() || '正在读取结果…'}
    </Show>
  </Show>;
}

export function boardSummary(count: number, source: string, sites: ReturnType<BoardOverview['sources']>,
  flags: { busy: boolean; failed: boolean; partial: boolean; search: string }) {
  const problems = sites.filter(s => s.problem && (!source || s.value === source));
  const problem = source ? problems[0]?.problem : undefined;
  const incomplete = problems.length > 0 || flags.failed;
  const counter = count || (!incomplete && !flags.busy)
    ? (incomplete ? '可见 ' : flags.partial ? '最近 ' : '') + count + ' 项'
    : problem || (problems.length ? '部分不可用' : flags.failed ? '暂不可用' : '读取中');
  const message = {
    '需登录': '登录本站后即可查看任务。',
    '需核对': '请先核对服务器身份。',
    '连接中': '正在连接站点…',
    '离线': '站点暂时离线，恢复连接后会自动更新。',
    '暂不可用': '暂时无法读取本站任务，请稍后刷新。',
  };
  const empty = problem ? message[problem]
    : problems.length ? (problems.every(s => s.problem === '离线')
      ? '当前没有可见任务。离线站点恢复连接后会自动更新。' : '部分站点暂不可用，请选择对应站点查看原因。')
    : flags.failed ? '暂时无法读取任务，请稍后刷新。'
    : flags.busy ? '正在读取任务…'
    : flags.search.trim() ? '没有匹配的任务，请更换搜索词。' : '这个范围还没有任务，可切换上方范围查看。';
  const action = problem === '需登录' ? '登录' : problem === '需核对' ? '核对服务器' : '';
  return { counter, empty, action };
}

export function awaitingStationReview(issue?: SymphonyLocalIssue) {
  return !!stationProgress(issue?.workspace, issue?.state)?.review;
}

export function queueWarning(issue: SymphonyLocalIssue) {
  if (issue.queue_warning === 'local_executor_not_configured')
    return '本机无法领取此任务。请核对运行目录下的 config/mcp_exec_only.json 和执行范围，或确认由其他执行器领取。无需重复提交。';
  if (issue.queue_warning === 'web_bridge_unavailable')
    return '内置 Bridge 已退出，任务仍在排队。请检查 Web 服务日志，无需重复提交。';
  return '';
}

export const issueStateLabel = (state?: string, issue?: SymphonyLocalIssue) => {
  const progress = stationProgress(issue?.workspace, state || issue?.state);
  if (progress) return progress.label;
  if (issue?.workspace?.recovery?.state === 'remote_outcome_unknown') return '连接中断 · 远端结果未知';
  if (issue?.workspace?.recovery?.state === 'submission_unknown') return '提交状态待核对';
  const local = issue?.workspace?.job_ref?.broker !== 'tcode-site';
  if (local && issue?.workspace?.transfer_state === 'publishing') return '结果保存中';
  if (issue?.workspace?.transfer_state === 'retry_wait') return '状态待核对';
  if (issue?.workspace?.transfer_state === 'downloading') return '计算完成 · 正在保存';
  if (local && !isFinalIssueState(state || issue?.state)) {
    if (issue?.workspace?.cancellation?.state === 'pending') return '取消待确认 · 自动重试';
    if (issue?.workspace?.recovery?.state === 'retry_wait') return '状态待核对';
  }
  const normalized = String(state || '').trim().toLowerCase();
  if (isDispatchingSubmission(issue)) return '派发中 · 尚未取得远端受理回执';
  if (hasAcceptedSubmission(issue) && ['todo', 'queued', 'pending', 'open'].includes(normalized)) return '进行中 · 远端排队';
  const labels: Record<string, string> = {
    todo: '待处理',
    done: '已完成',
    completed: '已完成',
    closed: '已关闭',
    'in progress': '进行中',
    running: '进行中',
    processing: '处理中',
    cancelled: '已取消',
    canceled: '已取消',
    failed: '失败',
    queued: '排队中',
    pending: '待处理',
    review_pending: '待审核',
    open: '打开',
  };
  return labels[normalized] || state || '?';
};

const ANNOUNCED_ISSUES_STORAGE_KEY = 'tcode_symphony_announced_issue_keys';
const ISSUES_POLL_INTERVAL_MS = 8000;
const ACTIVE_ISSUES_POLL_INTERVAL_MS = 3000;
const COMPLETION_NOTICE_TTL_MS = 12000;
const BATCH_DELETE_LIMIT = 100;

type IssueFilterMode = 'all' | 'session' | 'workspace';
type IssueKanbanStatus = 'todo' | 'in_progress' | 'done' | 'failed';
type CompletionNotice = {
  key: string;
  title: string;
  summary: string;
  state: string;
};

const ISSUE_KANBAN_COLUMNS: Array<{
  status: IssueKanbanStatus;
  label: string;
  accent: string;
  dot: string;
}> = [
  {
    status: 'todo',
    label: '待处理',
    accent: 'text-[#ffe1b3]',
    dot: 'bg-[#f1a02b]',
  },
  {
    status: 'in_progress',
    label: '进行中',
    accent: 'text-[#8ed5ff]',
    dot: 'bg-[#38bdf8]',
  },
  {
    status: 'done',
    label: '已完成',
    accent: 'text-[#9ee6bb]',
    dot: 'bg-[#38b46a]',
  },
  {
    status: 'failed',
    label: '失败或取消',
    accent: 'text-[#ffb6b0]',
    dot: 'bg-[#da3633]',
  },
];

function loadAnnouncedIssueKeys(): Set<string> {
  try {
    const raw = workspaceStorage().getItem(ANNOUNCED_ISSUES_STORAGE_KEY);
    if (!raw) return new Set();
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return new Set();
    return new Set(parsed.map((item) => String(item || '').trim()).filter(Boolean));
  } catch {
    return new Set();
  }
}

function saveAnnouncedIssueKeys(keys: Set<string>) {
  try {
    workspaceStorage().setItem(
      ANNOUNCED_ISSUES_STORAGE_KEY,
      JSON.stringify(Array.from(keys.values()))
    );
  } catch {
    // Ignore localStorage failures.
  }
}

export default function SymphonyWorkspace(props: {
  active?: boolean;
  jobsOnly?: boolean;
  overview?: BoardOverview;
  onBoardClose?: () => void;
  focusRequest?: {id: string; key: number; account?: boolean; pending?: JobRead};
  onDismissFocus?: (key: number) => void;
} = {}) {
  // Standalone Web shows this account's existing board. The desktop host
  // supplies the sources for its cross-site view of the same component.
  const boardOnly = !!(props.overview || props.onBoardClose);
  const [localIssues, setIssues] = createSignal<SymphonyLocalIssue[]>([]);
  const [source, filterSource] = createSignal(props.overview?.focusSource?.()?.value || '');
  const [query, search] = createSignal('');
  createEffect(on(() => props.overview?.focusSource?.(), target => {
    if (target) { filterSource(target.value); search(''); }
  }));
  const title = () => boardOnly ? '全部任务' : '异步任务看板';
  const remote = createMemo(() => new Map((props.overview?.rows() || []).map(row => [row.issue, row])));
  const external = (issue: SymphonyLocalIssue) => issue.workspace?.execution_location === 'external' ||
    (!issue.workspace?.execution_location && (issue.execution_channel || issue.workspace?.execution_channel) === 'bridge'
      && issue.workspace?.job_ref?.broker !== 'tcode-local');
  const route = (issue: SymphonyLocalIssue) => remote().get(issue)?.route || (external(issue) ? '本机 → 第三方' : '本机');
  const origin = (issue: SymphonyLocalIssue) => remote().get(issue)?.source || (external(issue) ? 'external' : 'local');
  const delivery = (issue: SymphonyLocalIssue) => remote().get(issue)?.delivery ?? ({
    '': '',
    publishing: '', publication_held: '', ready: '已保存到本机', catalog: '按需下载', downloading: '正在保存', retry_wait: '取回待重试', pending: '等待取回',
  }[issue.workspace?.transfer_state || ''] || '');
  const status = (issue: SymphonyLocalIssue) => remote().get(issue)?.status || issueStateLabel(issue.state, issue);
  const issues = createMemo(() => {
    if (!props.overview) return localIssues();
    const tokens = query().toLocaleLowerCase().trim().split(/\s+/).filter(Boolean);
    return [...localIssues(), ...remote().keys()].filter(issue => {
      if (source() && origin(issue) !== source()) return false;
      const text = [route(issue), issue.title, issue.id, issue.identifier, issue.workspace?.workspace_id,
        remote().get(issue)?.projectName, status(issue), delivery(issue)].join(' ').toLocaleLowerCase();
      return tokens.every(token => text.includes(token));
    }).sort((a,b) => (Date.parse(b.updated_at || '') || 0) - (Date.parse(a.updated_at || '') || 0));
  });
  const [readError, setReadError] = createSignal(false);
  const [verified, setVerified] = createSignal(handoffReads([]));
  const [selectedIssueModal, setSelectedIssueModal] = createSignal<SymphonyLocalIssue | null>(null);
  const pageVisible = createPageVisibleSignal();
  const [now, setNow] = createSignal(Date.now());
  let listing = 0;
  let refreshing = false;
  let listRequest: AbortController | undefined;
  onCleanup(() => { listing++; listRequest?.abort(); });
  createEffect(() => {
    if (!pageVisible() || (!selectedIssueModal()?.workspace?.handoff && !issues().some(issue => issue.workspace?.handoff))) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    onCleanup(() => clearInterval(timer));
  });
  const hint = (issue: SymphonyLocalIssue) => {
    const row = remote().get(issue);
    if (row?.unresolved) return '请回原站核实接管状态';
    if (!row && issue.queue_warning) return queueWarning(issue);
    const proof = issue.workspace?.handoff;
    if (!proof || proof.stop_origin || issue.workspace?.cancellation?.state === 'pending') return '';
    const started = row ? props.overview?.verifiedAt?.(row.source) : verified().get(issue);
    const current = Math.max(now(), Date.now());
    const stale = !started || current < started || current - started >= 9000 || !pageVisible();
    return handoffText(handoff(proof, { stale, later: row?.later }, current));
  };
  const [issueSnapshot, setIssueSnapshot] = createSignal('');
  const [total, setTotal] = createSignal(0);
  const [partial, setPartial] = createSignal(false);
  const [loading, setLoading] = createSignal(false);
  const boardText = createMemo(() => boardSummary(issues().length, source(), props.overview?.sources() || [], {
    busy: loading() || !!props.overview?.busy(),
    failed: (!source() || source() === 'local' || source() === 'external') && (readError() || !!props.overview?.error()),
    partial: partial(), search: query(),
  }));
  const [expandedIssue, setExpandedIssue] = createSignal<string | null>(null);
  const receiptSession = (id?: string) => namedSite && id && sessionStore.currentSession()?.metadata
    ?.async_completion_events?.some((event: {identifier: string}) => event.identifier === id)
    ? sessionStore.currentSessionId() || undefined : undefined;
  const [readingFocus, setReadingFocus] = createSignal(false);
  const closeIssue = () => {
    if (props.focusRequest) props.onDismissFocus?.(props.focusRequest.key);
    setSelectedIssueModal(null);
  };
  createEffect(on(() => props.focusRequest, request => {
    setSelectedIssueModal(null);
    if (!request) return;
    const pending = request.pending;
    const cancel = pending?.cancel ?? new AbortController();
    setReadingFocus(true);
    onCleanup(() => { cancel.abort(); setReadingFocus(false); });
    const workspace = currentWorkspaceId();
    const session = sessionStore.currentSessionId();
    const account = namedSite && request.account === true;
    const scope = account ? 'all' : 'workspace';
    if (namedSite) setIssueFilterMode(scope);
    const current = () => !cancel.signal.aborted && props.focusRequest?.key === request.key &&
      currentWorkspaceId() === workspace && (!namedSite || issueFilterMode() === scope) && !selectedIssueModal() &&
      (!pending || !account && request.id === pending.id && pending.workspaceId === workspace &&
        sessionStore.currentSessionId() === pending.sessionId && session === pending.sessionId &&
        sessionStore.currentSession()?.metadata?.workspace_generation === pending.generation);
    const receiptSessionId = account ? undefined : receiptSession(request.id);
    const read = () => getSymphonyLocalIssues(10, '', {
      workspaceId: account ? undefined : workspace, account, query: request.id, receiptSessionId, signal: cancel.signal,
    });
    const resolve = async () => {
      if (!pending) return read();
      const result = await pending.read;
      // A dismissed board row is still available from its own chat receipt.
      // Never retry denied or failed requests through a wider scope.
      if (current() && !result.unavailable && !result.issues.length && receiptSessionId === session) return read();
      return result;
    };
    void resolve().then(data => {
      if (!current()) return;
      if (data.unavailable) { void showFeedback('暂时无法读取原任务，请稍后重试。'); return; }
      const issue = data.issues.find(item => (item.id === request.id || item.identifier === request.id) &&
        (!pending || item.workspace?.workspace_id === workspace && item.workspace.session_id === session));
      if (issue && pageVisible() && props.active !== false) {
        setVerified(handoffReads([issue], data.readStartedAt));
        setNow(Date.now());
      }
      setSelectedIssueModal(issue ?? null);
      // A direct link can arrive while the underlying site list is paused.
      // Keep the exact, authorized read visible and refresh the list once.
      if (issue && namedSite && !receiptSessionId && !localIssues().some(row => issueKey(row) === issueKey(issue))) {
        void loadIssues({ silent: true });
      }
      if (!issue) void showFeedback('当前工作区找不到这条任务记录，可能已被删除。');
    }).catch(() => {
      if (current()) void showFeedback('暂时无法读取原任务，请稍后重试。');
    }).finally(() => { if (!cancel.signal.aborted) setReadingFocus(false); });
  }));
  const [announcedIssueKeys, setAnnouncedIssueKeys] = createSignal<Set<string>>(loadAnnouncedIssueKeys());
  const [deletingIssue, setDeletingIssue] = createSignal<string | null>(null);
  const [batchDeleting, setBatchDeleting] = createSignal(false);
  const [selectionMode, setSelectionMode] = createSignal(false);
  const [selectedIssueKeys, setSelectedIssueKeys] = createSignal<Set<string>>(new Set());
  const [cancellingIssue, setCancellingIssue] = createSignal<string | null>(null);
  const [autoRefresh, setAutoRefresh] = createSignal(true);
  const [workspaceBrowserOpen, setWorkspaceBrowserOpen] = createSignal(false);
  const [issuePanelOpen, setIssuePanelOpen] = createSignal(boardOnly);
  // Once full size, keep scope controls in place through reloads and empty filters.
  const compactPanel = createMemo((compact: boolean) => !issuePanelOpen() || (compact && !issues().length), true);
  const [activeTasksOpen, setActiveTasksOpen] = createSignal(true);
  const [issueFilterMode, setIssueFilterMode] = createSignal<IssueFilterMode>(boardOnly ? 'all' : 'workspace');
  const [lastUpdatedAt, setLastUpdatedAt] = createSignal<string>('');
  const [visibleSessionIds, setVisibleSessionIds] = createSignal<Set<string>>(new Set());
  const [observedIssueTerminalState, setObservedIssueTerminalState] = createSignal<Map<string, boolean>>(new Map());
  const [completionNotices, setCompletionNotices] = createSignal<CompletionNotice[]>([]);
  const completionNoticeTimers = new Map<string, number>();

  const issueKey = (issue: SymphonyLocalIssue) => remote().get(issue)?.key || (props.overview
    ? JSON.stringify(['local', issue.workspace?.workspace_id, issue.workspace?.workspace_generation, issue.id || issue.identifier])
    : issue.identifier || issue.id || '');
  const issuesByKey = createMemo(() => new Map(issues().map(issue => [issueKey(issue), issue])));

  const clearIssueSelection = () => {
    setSelectedIssueKeys(new Set<string>());
  };

  const setIssueSelectionMode = (enabled: boolean) => {
    setSelectionMode(enabled);
    if (!enabled) clearIssueSelection();
  };

  const toggleIssueSelection = (issue: SymphonyLocalIssue) => {
    const key = issueKey(issue);
    if (!key || !canSelect(issue)) return;
    setSelectedIssueKeys((current) => {
      const next = new Set(current);
      if (next.has(key)) {
        next.delete(key);
      } else if (next.size < BATCH_DELETE_LIMIT) {
        next.add(key);
      }
      return next;
    });
  };

  const selectVisibleIssues = () => {
    setSelectedIssueKeys(
      new Set(
        selectableIssues()
          .map(issueKey)
          .filter(Boolean)
          .slice(0, BATCH_DELETE_LIMIT),
      ),
    );
  };

  const dismissCompletionNotice = (key: string) => {
    const timer = completionNoticeTimers.get(key);
    if (timer) {
      window.clearTimeout(timer);
      completionNoticeTimers.delete(key);
    }
    setCompletionNotices((prev) => prev.filter((notice) => notice.key !== key));
  };

  const openCompletionNotice = (key: string) => {
    const issue = issues().find((item) => issueKey(item) === key);
    dismissCompletionNotice(key);
    if (issue) {
      setSelectedIssueModal(issue);
      return;
    }
    setIssuePanelOpen(true);
  };

  const pushCompletionNotice = (issue: SymphonyLocalIssue, summary: string) => {
    const key = issueKey(issue);
    if (!key) return;

    const notice: CompletionNotice = {
      key,
      title: String(issue.title || '异步任务').trim(),
      summary,
      state: String(issue.state || '').trim(),
    };
    setCompletionNotices((prev) => {
      const withoutCurrent = prev.filter((item) => item.key !== key);
      return [...withoutCurrent, notice].slice(-3);
    });

    const previousTimer = completionNoticeTimers.get(key);
    if (previousTimer) window.clearTimeout(previousTimer);
    const timer = window.setTimeout(() => {
      dismissCompletionNotice(key);
    }, COMPLETION_NOTICE_TTL_MS);
    completionNoticeTimers.set(key, timer);

    for (const active of completionNoticeTimers.keys()) {
      if (active === key) continue;
      if (completionNotices().some((item) => item.key === active)) continue;
      const staleTimer = completionNoticeTimers.get(active);
      if (staleTimer) window.clearTimeout(staleTimer);
      completionNoticeTimers.delete(active);
    }
  };

  onCleanup(() => {
    for (const timer of completionNoticeTimers.values()) {
      window.clearTimeout(timer);
    }
    completionNoticeTimers.clear();
  });

  const currentWorkspaceId = createMemo(() => {
    const session = sessionStore.currentSession();
    const explicit = String((namedSite && session?.workspace_id) || session?.workdir_name || '').trim();
    if (explicit) return explicit;
    const workdir = String(session?.workdir || '').trim().replace(/\/+$/, '');
    return workdir ? workdir.split('/').pop() || '' : '';
  });

  const relatedSessions = async (currentSessionId: string) => {
    if (!currentSessionId) return new Set<string>();
    const nextVisible = new Set<string>([currentSessionId]);
    for (const subagent of sessionStore.subagentStates()) {
      if (subagent.parent_session_id === currentSessionId && subagent.session_id) {
        nextVisible.add(subagent.session_id);
      }
    }

    try {
      for (const item of await getSubagents(currentSessionId)) {
        if (item.session_id) nextVisible.add(item.session_id);
      }
    } catch (e) {
      console.error('Failed to sync visible Symphony session ids:', e);
    }
    return nextVisible;
  };



  const formatIssueChatSummary = (issue: SymphonyLocalIssue) => {
    const formatted = formatAsyncResultSummary(
      issue.result_summary,
      issue.error_summary,
    );
    if (formatted.structured && formatted.text) {
      return formatted.text;
    }

    const text = formatted.text.split(/Found \d+ MCP server\(s\)/, 1)[0].trim();
    return text === issueStateLabel(issue.state, issue) ? '' : text;
  };

  const selectedFinalResult = createMemo(() => {
    const issue = selectedIssueModal();
    const session = sessionStore.currentSessionId();
    if (!session || !issue || issue.workspace?.session_id !== session) return '';
    return asyncFinalForIssue(sessionStore.messages(), issueKey(issue));
  });

  const issueStateClass = (state?: string) => {
    const normalized = String(state || '').toLowerCase();
    if (normalized === 'done' || normalized === 'closed' || normalized === 'completed') return 'bg-[#238636] text-white';
    if (normalized === 'in progress' || normalized === 'running' || normalized === 'processing') return 'bg-[#1f6feb] text-white';
    if (normalized === 'todo' || normalized === 'queued' || normalized === 'pending' || normalized === 'review_pending') return 'bg-[#f1a02b]/18 text-[#ffe1b3]';
    if (normalized === 'cancelled' || normalized === 'canceled' || normalized === 'failed') return 'bg-[#da3633] text-white';
    return 'bg-[#30363d] text-[#c9d1d9]';
  };

  const issueKanbanStatus = (issue: SymphonyLocalIssue): IssueKanbanStatus => {
    const state = String(issue.state || '').trim().toLowerCase();
    const trackerStatus = String(issue.tracker_status || '').trim().toLowerCase();
    if (awaitingStationReview(issue)) return 'todo';
    if (
      state === 'done'
      || state === 'completed'
      || state === 'closed'
      || trackerStatus === 'completed'
    ) {
      return 'done';
    }
    if (
      state === 'failed'
      || state === 'error'
      || state === 'cancelled'
      || state === 'canceled'
      || state === 'duplicate'
      || trackerStatus === 'failed'
      || trackerStatus === 'cancelled'
      || trackerStatus === 'duplicate'
    ) {
      return 'failed';
    }
    if (isDispatchingSubmission(issue)) return 'todo';
    if (
      hasAcceptedSubmission(issue)
      || state === 'in progress'
      || state === 'running'
      || state === 'processing'
      || trackerStatus === 'claimed'
      || trackerStatus === 'running'
      || trackerStatus === 'retrying'
    ) {
      return 'in_progress';
    }
    return 'todo';
  };

  const issuesByKanbanStatus = createMemo(() => {
    const grouped = new Map<IssueKanbanStatus, SymphonyLocalIssue[]>();
    for (const column of ISSUE_KANBAN_COLUMNS) grouped.set(column.status, []);
    for (const issue of issues()) {
      grouped.get(issueKanbanStatus(issue))?.push(issue);
    }
    return grouped;
  });

  const extractIssueSessionIds = (issue: SymphonyLocalIssue) => {
    const workspace = issue.workspace && typeof issue.workspace === 'object'
      ? issue.workspace
      : null;
    const sessionId = String(workspace?.session_id || '').trim() || extractSessionIdFromDescription(issue.description);
    const parentSessionId = String(workspace?.parent_session_id || '').trim();
    return { sessionId, parentSessionId };
  };

  const formatTimestamp = (value?: string) => {
    const text = String(value || '').trim();
    if (!text) return '-';
    const parsed = new Date(text);
    if (Number.isNaN(parsed.getTime())) return text;
    return parsed.toLocaleString();
  };

  const issueWorkspaceLabel = (issue: SymphonyLocalIssue) => {
    const workspace = issue.workspace && typeof issue.workspace === 'object'
      ? issue.workspace
      : {};
    const explicit = String(workspace.workspace_id || '').trim();
    if (explicit) return explicit;
    const workdir = String(workspace.workdir || '').trim().replace(/\/+$/, '');
    return workdir ? workdir.split('/').pop() || '-' : '-';
  };
  const cardContext = (issue: SymphonyLocalIssue) => {
    const project = remote().get(issue)?.projectName ?? issueWorkspaceLabel(issue);
    if (!props.overview) return '工作区：' + project;
    return [project === '-' ? '' : project, delivery(issue)].filter(Boolean).join(' · ');
  };

  const buildIssueDetailRows = (issue: SymphonyLocalIssue) => {
    const workspace = issue.workspace && typeof issue.workspace === 'object'
      ? issue.workspace
      : {};
    const { sessionId, parentSessionId } = extractIssueSessionIds(issue);
    const realJobId = String(
      workspace.job_id ||
      workspace.job_ref?.job_id ||
      workspace.job_ref?.id ||
      ''
    ).trim();
    const processId = String(workspace.process_id || workspace.job_ref?.process_id || '').trim();
    return [
      { label: '任务状态', value: issueStateLabel(issue.state, issue) },
      { label: '跟踪状态', value: String(issue.tracker_status || '').trim() },
      { label: '执行通道', value: String(issue.execution_channel || '').trim() },
      { label: '更新时间', value: formatTimestamp(issue.updated_at) },
      { label: '创建时间', value: formatTimestamp(issue.created_at) },
      { label: '会话 ID', value: sessionId },
      { label: '父会话 ID', value: parentSessionId },
      { label: '工作目录', value: String(workspace.workdir || '').trim() },
      { label: '任务工具', value: (
        workspace.tool && workspace.task_type
          ? `${workspace.tool}.${workspace.task_type}`
          : String(workspace.tool || workspace.task_type || '').trim()
      ) },
      { label: 'Job ID', value: realJobId },
      { label: 'Process ID', value: processId },
      { label: 'Run ID', value: String(workspace.run_id || '').trim() },
      { label: 'Issue 标识', value: String(workspace.issue_identifier || issue.identifier || '').trim() },
      { label: '认领方', value: String(issue.claim_owner || '').trim() },
      { label: '认领过期', value: formatTimestamp(issue.claim_expires_at) },
    ].filter((item) => String(item.value || '').trim() && String(item.value || '').trim() !== '-');
  };

  const issueMatchesVisibleSessions = (issue: SymphonyLocalIssue, sessionIds: Set<string>) => {
    if (sessionIds.size === 0) return false;
    const { sessionId, parentSessionId } = extractIssueSessionIds(issue);
    return (
      (sessionId && sessionIds.has(sessionId))
      || (parentSessionId && sessionIds.has(parentSessionId))
    );
  };

  const issueSortRank = (issue: SymphonyLocalIssue, sessionIds: Set<string>) => {
    const normalized = String(issue.state || '').trim().toLowerCase();
    const related = issueMatchesVisibleSessions(issue, sessionIds) ? 0 : 1;
    const statusRank = (
      normalized === 'todo'
      || normalized === 'queued'
      || normalized === 'pending'
      || normalized === 'review_pending'
      || normalized === 'open'
    )
      ? 0
      : (
        normalized === 'in progress'
        || normalized === 'running'
        || normalized === 'processing'
      )
        ? 1
        : (
          normalized === 'done'
          || normalized === 'completed'
          || normalized === 'closed'
        )
          ? 3
          : 2;
    const updatedAt = Date.parse(String(issue.updated_at || issue.created_at || '')) || 0;
    return { related, statusRank, updatedAt };
  };

  const sortIssuesForQueue = (items: SymphonyLocalIssue[], sessionIds: Set<string>) =>
    [...items].sort((left, right) => {
      const leftRank = issueSortRank(left, sessionIds);
      const rightRank = issueSortRank(right, sessionIds);
      if (leftRank.statusRank !== rightRank.statusRank) {
        return leftRank.statusRank - rightRank.statusRank;
      }
      if (leftRank.related !== rightRank.related) {
        return leftRank.related - rightRank.related;
      }
      if (leftRank.updatedAt !== rightRank.updatedAt) {
        return rightRank.updatedAt - leftRank.updatedAt;
      }
      return String(right.identifier || right.id || '').localeCompare(String(left.identifier || left.id || ''));
    });

  const openIssuePanel = () => {
    setIssuePanelOpen(true);
  };

  const questionContext = (issue?: SymphonyLocalIssue | null) => ({
    id: issue?.identifier || issue?.id, title: issue?.title, status: issue?.state,
    error: issue?.error_summary, updatedAt: issue?.updated_at,
  });
  const closeIssuePanel = () => {
    setIssuePanelOpen(false);
    setExpandedIssue(null);
    setIssueSelectionMode(false);
    props.overview?.close();
    props.onBoardClose?.();
  };

  const isTerminalIssue = (state?: string) => {
    const normalized = String(state || '').toLowerCase();
    return normalized === 'done' || normalized === 'completed' || normalized === 'closed' || normalized === 'failed' || normalized === 'cancelled' || normalized === 'canceled';
  };

  const activeIssues = createMemo(() =>
    issues().filter((issue) => {
      const status = issueKanbanStatus(issue);
      return status === 'todo' || status === 'in_progress';
    })
  );

  const issueProgress = (issue: SymphonyLocalIssue) => {
    const progress = issue.workspace?.tool_progress;
    if (!progress || typeof progress !== 'object') return null;
    const current = Number(progress.current);
    const total = Number(progress.total);
    const hasCurrent = Number.isFinite(current) && current >= 0;
    const hasTotal = Number.isFinite(total) && total > 0;
    const percent = hasCurrent && hasTotal
      ? Math.max(0, Math.min(100, Math.round((current / total) * 100)))
      : undefined;
    const unit = String(progress.unit || '').trim();
    const message = String(progress.message || '').trim();
    const value = hasCurrent
      ? hasTotal
        ? `${current}/${total}${unit ? ` ${unit}` : ''}`
        : `${current}${unit ? ` ${unit}` : ''}`
      : '';
    return {
      message,
      value,
      percent,
    };
  };

  const issueToolLabel = (issue: SymphonyLocalIssue) => {
    const workspace = issue.workspace && typeof issue.workspace === 'object'
      ? issue.workspace
      : {};
    const tool = String(workspace.tool || '').trim();
    const taskType = String(workspace.task_type || '').trim();
    return [tool, taskType].filter(Boolean).join('.') || String(issue.title || '异步 MCP 任务').trim();
  };

  // Owner-bound jobs use the runtime cancel button in JobWorkspacePanel.
  // The local tracker controls only apply to tracker records.
  const trackerActions = (issue?: SymphonyLocalIssue | null) =>
    !namedSite && !!issue && !remote().has(issue) && issue.workspace?.job_ref?.broker !== 'tcode-site';
  const canDelete = (issue?: SymphonyLocalIssue | null) => {
    if (!issue) return false;
    if (trackerActions(issue)) return isTerminalIssue(issue.state)
      || issue.state?.toLowerCase() === 'duplicate' || isUnresolvedSubmission(issue);
    return namedSite && issue.workspace?.job_ref?.broker === 'tcode-site'
      && isTerminalIssue(issue.state) && issue.workspace.action_policy?.delete === true;
  };
  // Only local tracker batches may stop active jobs as part of deletion.
  const canSelect = (issue: SymphonyLocalIssue) => trackerActions(issue) || canDelete(issue);
  const selectableIssues = createMemo(() => issues().filter(canSelect));
  const isCancellableIssue = (state?: string) => !isTerminalIssue(state) && state?.toLowerCase() !== 'duplicate';

  const extractSessionIdFromDescription = (description?: string) => {
    const text = String(description || '');
    const match = text.match(/session_id:\s*([^\n\r]+)/i);
    return match?.[1]?.trim() || '';
  };

  const syncTerminalIssueNotifications = (nextIssues: SymphonyLocalIssue[]) => {
    const currentSessionId = sessionStore.currentSessionId();
    if (!currentSessionId) return;
    const currentVisibleSessionIds = visibleSessionIds();

    const announced = announcedIssueKeys();
    const nextAnnounced = new Set(announced);
    const previousTerminalState = observedIssueTerminalState();
    const nextTerminalState = new Map(previousTerminalState);

    for (const issue of nextIssues) {
      const key = issueKey(issue);
      if (!key) continue;

      const terminal = isTerminalIssue(issue.state);
      const wasObserved = previousTerminalState.has(key);
      const wasTerminal = previousTerminalState.get(key) === true;
      nextTerminalState.set(key, terminal);

      if (!terminal) continue;

      if (!issueMatchesVisibleSessions(issue, currentVisibleSessionIds)) continue;
      if (nextAnnounced.has(key)) continue;

      if (!wasObserved || wasTerminal) {
        nextAnnounced.add(key);
        continue;
      }

      const summary = formatIssueChatSummary(issue);
      pushCompletionNotice(issue, summary);
      nextAnnounced.add(key);
    }

    if (nextAnnounced.size !== announced.size) {
      saveAnnouncedIssueKeys(nextAnnounced);
      setAnnouncedIssueKeys(nextAnnounced);
    }

    setObservedIssueTerminalState(nextTerminalState);
  };

  const loadIssues = async ({ silent = false, refreshSessions = false } = {}) => {
    if (!pageVisible()) return;
    const selection = selectedIssueModal();
    const turn = ++listing;
    listRequest?.abort();
    listRequest = namedSite ? new AbortController() : undefined;
    const signal = listRequest?.signal;
    refreshing = true;
    const currentSessionId = sessionStore.currentSessionId() || '';
    const workspace = currentWorkspaceId();
    const filterMode = issueFilterMode();
    const current = () => turn === listing && currentSessionId === (sessionStore.currentSessionId() || '')
      && workspace === currentWorkspaceId() && filterMode === issueFilterMode();
    if (!silent) setLoading(true);
    try {
      // Do not let an old session's child lookup replace the new filter or
      // expand an empty filter into an unscoped request.
      if (namedSite && ((filterMode === 'session' && !currentSessionId)
          || (filterMode === 'workspace' && !workspace))) return;
      const relatedSessionIds = props.overview ? new Set<string>() : refreshSessions || !visibleSessionIds().has(currentSessionId)
        ? await relatedSessions(currentSessionId) : visibleSessionIds();
      if (!current()) return;
      setVisibleSessionIds(relatedSessionIds);
      const page = (after?: number) => getSymphonyLocalIssues(
        500, props.overview ? '' : currentSessionId || '', {
          sessionIds: filterMode === 'session' ? relatedSessionIds : undefined,
          workspaceId: filterMode === 'workspace' ? workspace : undefined,
          account: !!props.overview || (namedSite && filterMode === 'all'), after, signal,
        },
      );
      let data = await page();
      const started = data.readStartedAt;
      const collected = new Map<string, SymphonyLocalIssue>();
      const cursors = new Set<number>();
      while (current() && !data.unavailable) {
        for (const issue of data.issues) if (!collected.has(issueKey(issue))) collected.set(issueKey(issue), issue);
        if (!data.next || cursors.has(data.next) || !(props.overview || filterMode === 'all')) break;
        cursors.add(data.next);
        data = await page(data.next);
      }
      if (!current()) return;
      if (data.unavailable) {
        if (data.denied) { closeIssue(); setIssues([]); setIssueSnapshot(''); setTotal(0); }
        setReadError(true);
        setVerified(new Map());
        return;
      }
      setReadError(false);
      setNow(Date.now());
      const allIssues = [...collected.values()];
      const nextIssues = sortIssuesForQueue(allIssues, relatedSessionIds);
      setPartial(!!data.has_more || data.total > allIssues.length);
      const nextSnapshot = issueListSignature(nextIssues);
      const issuesChanged = nextSnapshot !== issueSnapshot();
      if (issuesChanged) {
        setIssues(nextIssues);
        setIssueSnapshot(nextSnapshot);
      }
      // An unchanged list retains its original objects and keyboard focus.
      setVerified(handoffReads(localIssues(), started));
      if (selection) {
        const key = issueKey(selection);
        const latest = localIssues().find(row => issueKey(row) === key);
        const canRemove = namedSite && !partial() && !(props.focusRequest?.id === key && receiptSession(key));
        setSelectedIssueModal(current => reconcileOpenIssue(selection, current, latest, canRemove));
      }
      const availableKeys = new Set(nextIssues.filter(canSelect).map(issueKey).filter(Boolean));
      setSelectedIssueKeys((current) => {
        const next = new Set(Array.from(current).filter((key) => availableKeys.has(key)));
        return next.size === current.size ? current : next;
      });
      if (total() !== nextIssues.length) {
        setTotal(nextIssues.length);
      }
      if (!props.overview) syncTerminalIssueNotifications(nextIssues);
      if (!silent || issuesChanged) {
        setLastUpdatedAt(new Date().toLocaleTimeString());
      }
    } catch (e) {
      if (current()) { setReadError(true); setVerified(new Map()); }
      console.error('Failed to load symphony issues:', e);
    } finally {
      if (turn === listing) {
        refreshing = false;
        setLoading(false);
      }
    }
  };

  const toggleIssue = (issue: SymphonyLocalIssue) => {
    const key = issueKey(issue);
    if (!key) return;
    setExpandedIssue((prev) => (prev === key ? null : key));
  };

  const removeFromBoard = (keys: Set<string>) => {
    const remaining = localIssues().filter(issue => !keys.has(issueKey(issue)));
    setIssues(remaining);
    setIssueSnapshot(issueListSignature(remaining));
    setTotal(remaining.length);
    for (const key of keys) {
      dismissCompletionNotice(key);
      if (expandedIssue() === key) setExpandedIssue(null);
      const detail = selectedIssueModal();
      if (detail && issueKey(detail) === key) setSelectedIssueModal(null);
    }
    // Supersede any earlier poll and refill a limited page.
    void loadIssues({ silent: true });
  };

  const hideUnavailableJob = (job: string) => {
    if (!namedSite || !/^exec-[a-f0-9]{32}$/.test(job)) return;
    if (props.focusRequest?.id === job) closeIssue();
    // The original receipt may stay in chat after a dismissal. It cannot
    // keep a revoked result, summary or destructive controls on the board.
    removeFromBoard(new Set([job]));
    setSelectedIssueKeys(keys => new Set([...keys].filter(key => key !== job)));
    sessionStore.setStatus('任务结果已不可访问，已更新看板。');
  };

  const confirmRemoval = (count: number) => confirmAction(
    '只从任务看板移除，原会话和结果文件会保留。',
    { title: count === 1 ? '删除这条任务记录？' : `删除这 ${count} 条任务记录？`, tone: 'danger', confirmLabel: '删除记录' },
  );

  const deleteIssue = async (issue: SymphonyLocalIssue) => {
    const key = issueKey(issue);
    const localOnly = isUnresolvedSubmission(issue);
    if (!key || !canDelete(issue) || batchDeleting() || deletingIssue()) return;
    if (namedSite && !await confirmRemoval(1)) return;
    if (localOnly && !await confirmAction('此任务的远程提交状态无法确认。删除只移除本地记录，不代表远程计算已停止；删除后本应用不再自动核对该任务。已有产物不会被删除。如远端实际已启动，仍需在远程服务中核对并停止。确定删除本地记录吗？', { confirmLabel: '仅删除本地记录' })) return;
    try {
      setDeletingIssue(key);
      await deleteSymphonyLocalIssue({
        id: issue.id,
        identifier: issue.identifier,
        ...(localOnly ? { forget_unresolved_submission: true } : {}),
      }, props.overview ? issue.workspace : undefined);
      removeFromBoard(new Set([key]));
    } catch (e) {
      console.error('Failed to delete symphony issue:', e);
      await showFeedback(e instanceof Error ? e.message : String(e));
    } finally {
      setDeletingIssue(null);
    }
  };

  const batchDeleteSelectedIssues = async () => {
    const selectedKeys = selectedIssueKeys();
    const selectedIssues = selectableIssues().filter((issue) => selectedKeys.has(issueKey(issue)));
    if (selectedIssues.length === 0 || batchDeleting()) return;

    const unresolvedCount = selectedIssues.filter(isUnresolvedSubmission).length;
    const activeCount = selectedIssues.filter((issue) => isCancellableIssue(issue.state) && !isUnresolvedSubmission(issue)).length;
    const terminalCount = selectedIssues.length - activeCount - unresolvedCount;
    const detail = [
      `确认删除选中的 ${selectedIssues.length} 个异步任务吗？`,
      activeCount > 0 ? `其中 ${activeCount} 个运行中任务将先停止再删除。` : '',
      terminalCount > 0 ? `${terminalCount} 个已结束任务将直接删除。` : '',
      unresolvedCount > 0 ? `${unresolvedCount} 个提交状态待核对任务仅删除本地记录，不会停止可能已启动的远程计算；删除后不再自动核对，需自行在远程服务确认。` : '',
      '此操作只删除任务记录，不删除 Protein Run 结果目录。',
    ].filter(Boolean).join('\n');
    if (!(await (namedSite ? confirmRemoval(selectedIssues.length) : confirmAction(detail)))) return;

    try {
      setBatchDeleting(true);
      const response = await batchDeleteSymphonyLocalIssues(
        selectedIssues.map((issue) => ({ id: issue.id, identifier: issue.identifier, ...(isUnresolvedSubmission(issue) ? { forget_unresolved_submission: true } : {}) })),
        !namedSite,
      );
      const removedKeys = new Set(
        response.results
          .filter((item) => ['deleted', 'already_deleted', 'duplicate'].includes(item.status))
          .map((item) => item.identifier || item.id)
          .filter(Boolean),
      );
      removeFromBoard(removedKeys);

      const failedKeys = new Set(
        response.results
          .filter((item) => item.status === 'failed')
          .map((item) => item.identifier || item.id)
          .filter(Boolean),
      );
      setSelectedIssueKeys(failedKeys);
      if (failedKeys.size === 0) setIssueSelectionMode(false);

      if (response.failed_count > 0) {
        const failures = response.results
          .filter((item) => item.status === 'failed')
          .slice(0, 5)
          .map((item) => `${item.identifier || item.id}: ${item.error || '删除失败'}`)
          .join('\n');
        await showFeedback(`已删除 ${response.deleted_count} 个任务，${response.failed_count} 个失败。\n${failures}`);
      }
    } catch (e) {
      console.error('Failed to batch delete symphony issues:', e);
      await showFeedback(e instanceof Error ? e.message : String(e));
    } finally {
      setBatchDeleting(false);
    }
  };

  const cancelIssue = async (issue: SymphonyLocalIssue) => {
    const key = issueKey(issue);
    if (!trackerActions(issue) || !key || !isCancellableIssue(issue.state)) return;
    try {
      setCancellingIssue(key);
      const response = await updateSymphonyLocalIssue({
        id: issue.id,
        identifier: issue.identifier,
        state: 'Cancelled',
      }, props.overview ? issue.workspace : undefined);
      if (props.overview) { await loadIssues({silent:true}); return; }
      const nextIssue = response.issue
        ? { ...issue, ...response.issue }
        : {
            ...issue,
            state: 'Cancelled',
            updated_at: new Date().toISOString(),
          };
      setIssues((prev) =>
        prev.map((x) => {
          if (issueKey(x) !== key) return x;
          return nextIssue;
        })
      );
      if (selectedIssueModal() && issueKey(selectedIssueModal() as SymphonyLocalIssue) === key) {
        setSelectedIssueModal(nextIssue);
      }
    } catch (e) {
      console.error('Failed to cancel symphony issue:', e);
      void loadIssues({ silent: true });
      await showFeedback(e instanceof Error ? e.message : String(e));
    } finally {
      setCancellingIssue(null);
    }
  };

  const shouldPollIssues = () =>
    props.active !== false
    && !(namedSite && readingFocus())
    &&
    autoRefresh()
    && pageVisible()
    && !workspaceBrowserOpen();

  createEffect(() => {
    if (!shouldPollIssues()) return;
    const detail = selectedIssueModal();
    const intervalMs = (detail?.workspace?.handoff && !isTerminalIssue(detail.state) && !awaitingStationReview(detail))
      || activeIssues().some(issue => !awaitingStationReview(issue))
      ? ACTIVE_ISSUES_POLL_INTERVAL_MS
      : ISSUES_POLL_INTERVAL_MS;
    const timer = window.setInterval(() => {
      if (!refreshing) void loadIssues({ silent: true });
    }, intervalMs);
    onCleanup(() => window.clearInterval(timer));
  });

  // Opening a receipt already starts an authorized read of that exact job.
  // Defer the broad initial page until the list is visible. Normal polling
  // still reconciles an open detail, including lost access and stop requests.
  const listView = createMemo(() => {
    if (!pageVisible() || (namedSite && props.active === false)) return 'hidden';
    if (namedSite && (readingFocus() || (props.focusRequest && selectedIssueModal()))) return 'receipt';
    return 'list';
  });
  createEffect(on(
    [() => sessionStore.currentSessionId(), currentWorkspaceId, issueFilterMode, () => sessionStore.subagentsVersion(), listView],
    ([session, workspace, mode, , view], previous) => {
      const moved = !previous || previous[2] !== mode || previous[1] !== workspace
        || (mode === 'session' && previous[0] !== session);
      if (moved && namedSite) {
        setIssueSelectionMode(false); setExpandedIssue(null);
        setIssues([]); setIssueSnapshot(''); setTotal(0); setPartial(false);
        setReadError(false); setVerified(new Map()); setSelectedIssueModal(null);
      }
      if (view === 'list') {
        // Closing both the receipt and its panel should not start a scan of
        // the workspace. Explicit refresh and scope changes take precedence.
        if (!moved && previous?.[4] === 'receipt' && previous[0] === session) {
          const turn = listing;
          const timer = window.setTimeout(() => {
            if (turn === listing) void loadIssues({ silent: true, refreshSessions: true });
          }, 250);
          onCleanup(() => window.clearTimeout(timer));
        } else void loadIssues({ silent: !moved, refreshSessions: true });
      } else {
        listing++;
        listRequest?.abort();
        refreshing = false;
        setLoading(false);
        if (view === 'hidden') setVerified(new Map());
      }
    }
  ));

  return (
    <div class={boardOnly ? 'contents' : 'h-full min-w-0 flex flex-col bg-[#171c20]/92'}>
      <Show when={!boardOnly}>
      <QueueToolbar openLabel="打开看板" title={props.jobsOnly ? '异步任务' : '运行详情'} loading={loading()} auto={autoRefresh()}
        status={<span class="bench-count">{partial() ? '最近 ' : ''}{total()} 个任务</span>}
        onToggle={() => setAutoRefresh(prev => !prev)}
        onRefresh={() => void loadIssues({ refreshSessions: true })} onOpen={openIssuePanel}/>

      <Show when={readingFocus() && !selectedIssueModal()}>
        <div class="bench-empty" role="status">正在读取任务详情… <button type="button" class="underline" onClick={closeIssue}>取消打开</button></div>
      </Show>
      <Show when={readError()}><p class="bench-empty" role="status">暂时无法更新任务，正在恢复连接…</p></Show>
      <Show when={!props.jobsOnly && activeIssues().length > 0}>
        <div class="border-b border-[#2a3136] px-4 py-3">
          <section class="overflow-hidden rounded-2xl border border-[#38bdf8]/24 bg-[#10171c]">
            <button
              type="button"
              class="flex w-full items-center justify-between gap-3 px-3.5 py-3 text-left transition-colors hover:bg-[#151d22]"
              onClick={() => setActiveTasksOpen((prev) => !prev)}
              aria-expanded={activeTasksOpen()}
            >
              <div class="flex min-w-0 items-center gap-2.5">
                <span class="relative flex h-2.5 w-2.5 shrink-0">
                  <span class="absolute inline-flex h-full w-full animate-ping rounded-full bg-[#38bdf8] opacity-35" />
                  <span class="relative inline-flex h-2.5 w-2.5 rounded-full bg-[#38bdf8]" />
                </span>
                <div class="min-w-0">
                  <div class="text-xs font-semibold text-[#dce8ef]">运行中的异步任务</div>
                  <div class="mt-0.5 text-[10px] text-[#6f7d87]">后台运行，不占用主 Agent</div>
                </div>
              </div>
              <div class="flex shrink-0 items-center gap-2">
                <span class="rounded-full border border-[#38bdf8]/24 bg-[#38bdf8]/10 px-2.5 py-0.5 text-[11px] font-semibold text-[#8ed5ff]">
                  {activeIssues().length}
                </span>
                <svg
                  xmlns="http://www.w3.org/2000/svg"
                  class={`h-4 w-4 text-[#7f8b93] transition-transform ${activeTasksOpen() ? 'rotate-90' : ''}`}
                  fill="none"
                  viewBox="0 0 24 24"
                  stroke="currentColor"
                >
                  <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 5l7 7-7 7" />
                </svg>
              </div>
            </button>

            <Show when={activeTasksOpen()}>
              <div class="space-y-2 border-t border-[#2a3136] p-2.5">
                <For each={activeIssues()}>
                  {(issue) => {
                    const progress = () => issueProgress(issue);
                    return (
                      <button
                        type="button"
                        class="block w-full rounded-xl border border-[#2a3136] bg-[#151c21] px-3 py-2.5 text-left transition-colors hover:border-[#38bdf8]/30 hover:bg-[#182126]"
                        onClick={() => setSelectedIssueModal(issue)}
                      >
                        <div class="flex items-start justify-between gap-3">
                          <div class="min-w-0">
                            <div class="truncate text-xs font-semibold text-[#e6edf3]" title={issueToolLabel(issue)}>
                              {issueToolLabel(issue)}
                            </div>
                            <div class="mt-1 truncate font-mono text-[10px] text-[#6f9fba]">
                              {issue.identifier || issue.id}
                            </div>
                          </div>
                          <span class={`shrink-0 rounded-full px-2 py-0.5 text-[10px] ${issueStateClass(issue.state)}`}>
                            {issueStateLabel(issue.state, issue)}
                          </span>
                        </div>

                        <Show when={progress()}>
                          {(item) => (
                            <div class="mt-2.5">
                              <div class="flex items-center justify-between gap-3 text-[10px] text-[#9faeb7]">
                                <span class="min-w-0 truncate" title={item().message}>{item().message || '任务正在处理'}</span>
                                <Show when={item().value}>
                                  <span class="shrink-0 font-mono text-[#8ed5ff]">{item().value}</span>
                                </Show>
                              </div>
                              <Show when={item().percent !== undefined}>
                                <div class="mt-2 h-1.5 overflow-hidden rounded-full bg-[#26323a]">
                                  <div
                                    class="h-full rounded-full bg-gradient-to-r from-[#1f6feb] to-[#38bdf8] transition-[width] duration-300"
                                    style={{ width: `${item().percent || 0}%` }}
                                  />
                                </div>
                              </Show>
                            </div>
                          )}
                        </Show>

                        <Show when={!progress()}>
                          <div class="mt-2 text-[10px] text-[#7f8b93]">
                            {issue.workspace?.cancellation?.state === 'pending' ? '已请求取消，等待执行端确认。'
                              : awaitingStationReview(issue) ? '请核对本站任务状态，无需重复提交。'
                              : isUnresolvedSubmission(issue) ? '尚未确认远端是否接单，请勿重复提交。打开原任务核对。'
                              : issueKanbanStatus(issue) === 'todo' ? queueWarning(issue) || '等待执行器领取任务'
                              : '任务正在后台执行'}
                          </div>
                        </Show>
                      </button>
                    );
                  }}
                </For>
              </div>
            </Show>
          </section>
        </div>
      </Show>

      <Show when={!props.jobsOnly}><div class="px-4 pt-4">
        <HumanReviewPanel compact active={props.active !== false && pageVisible() && !workspaceBrowserOpen()} />
      </div>

      <div class="tcode-scrollbar flex-1 overflow-y-auto p-4 space-y-3">
        <WorkflowWorkspacePanel active={props.active !== false && pageVisible() && !workspaceBrowserOpen()} />
      </div>
      </Show>
      <Show when={props.jobsOnly}><div class="tcode-scrollbar min-h-0 flex-1 overflow-auto p-4 space-y-3">
        <Show when={!issues().length && !readError()}><p class="bench-empty">{loading() ? '正在读取任务…' : '暂无异步任务。打开看板可查看其他会话或工作区。'}</p></Show>
        <For each={issues()}>{issue => (
          <button type="button" class="bench-issue-row" title={issueKey(issue)} onClick={() => setSelectedIssueModal(issue)}>
            <span>{issue.title || issue.identifier || issue.id}
              <Show when={issue.created_at || issue.updated_at}>
                <small class="block bench-issue-meta">{formatTimestamp(issue.created_at || issue.updated_at)}</small>
              </Show>
              <Show when={hint(issue)}>{value => <small class="block mt-1">{value()}</small>}</Show>
            </span>
            <span class={issueStateClass(issue.state)}>{issueStateLabel(issue.state, issue)}</span>
          </button>
        )}</For>
      </div></Show>

      <Show when={completionNotices().length > 0}>
        <div class="fixed bottom-4 right-4 z-[94] flex w-[min(420px,calc(100vw-2rem))] flex-col gap-2">
          <For each={completionNotices()}>
            {(notice) => (
              <div role="status" class="bench-job-notice">
                <div class="flex items-center gap-2">
                  <span class="truncate text-sm font-semibold" title={notice.title}>{notice.title}</span>
                  <span class={`shrink-0 rounded-full px-2 py-0.5 text-[11px] ${issueStateClass(notice.state)}`}>
                    {issueStateLabel(notice.state)}
                  </span>
                </div>
                <Show when={notice.summary}>
                  <pre class="mt-2 max-h-24 overflow-auto whitespace-pre-wrap break-words text-xs">{notice.summary}</pre>
                </Show>
                <div class="mt-3 flex items-center gap-2">
                  <button type="button" class="btn btn-sm" onClick={() => openCompletionNotice(notice.key)}>查看任务</button>
                  <button type="button" class="btn btn-sm" onClick={() => dismissCompletionNotice(notice.key)}>稍后查看</button>
                </div>
              </div>
            )}
          </For>
        </div>
      </Show>

      </Show>
      <Show when={issuePanelOpen()}>
        <QueueDialog label={title()} empty={!props.overview && compactPanel()} onClose={closeIssuePanel}>
            <div class="bench-queue-header">
              <h2>{title()}</h2>
              <div class="flex items-center gap-2">
                <span class="rounded-full border border-[#3e484f] bg-[#171c20] px-3 py-1 text-[11px] text-[#9faeb7]">{boardText().counter}</span>
                <button
                  class="rounded-full border border-[#3e484f] bg-[#171c20] px-2.5 py-1.5 text-[11px] font-semibold text-[#8b949e] transition-colors hover:border-[#7bd0ff]/35 hover:text-[#8ed5ff] disabled:opacity-50"
                  onClick={() => { props.overview?.refresh(); void loadIssues({ refreshSessions: true }); }}
                  disabled={loading()}
                >
                  {loading() ? '刷新中...' : '刷新'}
                </button>
                <button class="rounded-full border border-[#3e484f] bg-[#171c20] px-2.5 py-1.5 text-[11px] font-semibold text-[#bdc8d1] transition-colors hover:border-[#7bd0ff]/35 hover:text-[#8ed5ff]" onClick={closeIssuePanel}>关闭</button>
              </div>
            </div>

            <div class="bench-queue-meta">
              <Show when={props.overview}>{overview => <>
                <div class="bench-job-filters">
                  <For each={[{value:'',name:'全部'}, {value:'local', name:'本机'}, ...overview().sources(),
                    {value:'external', name:'本机直连 MCP'}]}>
                    {choice => <button type="button" aria-pressed={source() === choice.value}
                      onClick={() => filterSource(choice.value)}
                      title={choice.value === 'external' ? '本机单独配置的远程 MCP。外部应用提交到站点的任务请在对应站点查看。' : choice.name}>
                      {choice.name}{'problem' in choice && choice.problem ? ' · ' + choice.problem : ''}
                    </button>}
                  </For>
                </div>
                <input type="search" class="bench-job-search" placeholder="搜索任务、项目或状态" aria-label="搜索全部任务"
                  value={query()} onInput={e => search(e.currentTarget.value)}/>
                <Show when={overview().busy() || overview().error() || readError()}>
                  <small role="status">{overview().error() || (readError() ? '本机任务暂不可用' : '正在更新…')}</small>
                </Show>
              </>}</Show>
              <Show when={!props.overview}>
              <div class="flex flex-wrap items-center gap-2">
                <For
                  each={[
                    { value: 'session' as const, label: '当前会话' },
                    { value: 'workspace' as const, label: '当前工作区' },
                    { value: 'all' as const, label: '全部可见' },
                  ]}
                >
                  {(filter) => (
                    <button
                      type="button"
                      class={`rounded-full border px-3 py-1.5 text-[11px] font-semibold transition-colors ${
                        issueFilterMode() === filter.value
                          ? 'border-[#7bd0ff]/35 bg-[#38bdf8]/12 text-[#8ed5ff]'
                          : 'border-[#3e484f] bg-[#171c20] text-[#8b949e] hover:border-[#7bd0ff]/25 hover:text-[#bdc8d1]'
                      }`}
                      aria-pressed={issueFilterMode() === filter.value}
                      onClick={() => setIssueFilterMode(filter.value)}
                      disabled={(filter.value === 'workspace' && !currentWorkspaceId()) || (filter.value === 'session' && !sessionStore.currentSessionId())}
                    >
                      {filter.label}
                    </button>
                  )}
                </For>
              </div>
              <div class="flex flex-wrap items-center justify-end gap-2">
                <Show
                  when={selectionMode()}
                  fallback={(
                    <Show when={selectableIssues().length}>
                      <button type="button" class="bench-queue-select" onClick={() => setIssueSelectionMode(true)}>
                        多选删除
                      </button>
                    </Show>
                  )}
                >
                  <span class="text-[11px] text-[#9faeb7]">已选 {selectedIssueKeys().size} 项</span>
                  <button
                    type="button"
                    class="rounded-full border border-[#3e484f] bg-[#171c20] px-3 py-1.5 text-[11px] font-semibold text-[#bdc8d1] disabled:opacity-50"
                    onClick={selectVisibleIssues}
                    disabled={!selectableIssues().length || batchDeleting()}
                    title={`单次最多选择 ${BATCH_DELETE_LIMIT} 项`}
                  >
                    {selectableIssues().length > BATCH_DELETE_LIMIT ? `选择前 ${BATCH_DELETE_LIMIT} 项` : namedSite ? '全选已结束' : '全选'}
                  </button>
                  <button
                    type="button"
                    class="rounded-full border border-[#3e484f] bg-[#171c20] px-3 py-1.5 text-[11px] font-semibold text-[#8b949e] disabled:opacity-50"
                    onClick={clearIssueSelection}
                    disabled={selectedIssueKeys().size === 0 || batchDeleting()}
                  >
                    清空
                  </button>
                  <button
                    type="button"
                    class="rounded-full border border-[#ff9c96]/32 bg-[#da3633]/18 px-3 py-1.5 text-[11px] font-semibold text-[#ffd0cb] transition-colors hover:bg-[#da3633]/28 disabled:cursor-not-allowed disabled:opacity-50"
                    onClick={() => void batchDeleteSelectedIssues()}
                    disabled={selectedIssueKeys().size === 0 || batchDeleting()}
                  >
                    {batchDeleting() ? '删除中...' : `删除已选 (${selectedIssueKeys().size})`}
                  </button>
                  <button
                    type="button"
                    class="rounded-full border border-[#3e484f] bg-[#171c20] px-3 py-1.5 text-[11px] font-semibold text-[#8b949e] disabled:opacity-50"
                    onClick={() => setIssueSelectionMode(false)}
                    disabled={batchDeleting()}
                  >
                    取消多选
                  </button>
                </Show>
                <div class="text-[11px] text-[#6f7d87]">
                  <Show when={issueFilterMode() === 'session'}><span class="inline-block max-w-48 truncate align-bottom">{sessionStore.currentSession()?.title || '当前会话'}</span></Show>
                  <Show when={issueFilterMode() === 'workspace'}>工作区：{currentWorkspaceId() || '-'}</Show>
                  <Show when={issueFilterMode() === 'all'}>当前用户可见范围</Show>
                  <Show when={lastUpdatedAt()}> · 更新于 {lastUpdatedAt()}</Show>
                </div>
              </div>
              </Show>
            </div>

            <div class="tcode-scrollbar bench-queue-body">
              <Show when={issues().length} fallback={
                <div class="bench-queue-empty">
                  <p role="status">{boardText().empty}</p>
                  <Show when={props.overview?.reconnect && boardText().action}>
                    <button type="button" class="bench-action mt-2" onClick={() => props.overview?.reconnect?.(source())}>{boardText().action}</button>
                  </Show>
                </div>
              }>
              <div class="bench-queue-columns">
                <For each={ISSUE_KANBAN_COLUMNS}>
                  {(column) => (
                    <section class="flex min-h-0 flex-col overflow-hidden rounded-2xl border border-[#2a3136] bg-[#13191d]"
                      data-empty={!issuesByKanbanStatus().get(column.status)?.length}>
                      <div class="flex items-center justify-between border-b border-[#2a3136] bg-[#10161a] px-3.5 py-3">
                        <div class={`flex items-center gap-2 text-sm font-semibold ${column.accent}`}>
                          <span class={`h-2.5 w-2.5 rounded-full ${column.dot}`} />
                          {column.label}
                        </div>
                        <span class="rounded-full border border-[#3e484f] bg-[#171c20] px-2.5 py-0.5 text-[11px] text-[#9faeb7]">
                          {issuesByKanbanStatus().get(column.status)?.length || 0}
                        </span>
                      </div>

                      <div class="tcode-scrollbar min-h-0 flex-1 space-y-3 overflow-y-auto p-3">
                        <Show
                          when={(issuesByKanbanStatus().get(column.status)?.length || 0) > 0}
                          fallback={<div class="rounded-2xl border border-dashed border-[#303539] px-4 py-8 text-center text-xs text-[#6f7d87]">暂无任务</div>}
                        >
                          <For each={(issuesByKanbanStatus().get(column.status) || []).map(issueKey)}>
                            {key => (
                              // Source changes, removals and column moves can retire
                              // a row before Solid has disposed its card effects.
                              <Show when={issuesByKey().get(key)}>{issue => (
                              <article class={`overflow-hidden rounded-2xl border bg-[#171c20] shadow-[0_12px_28px_rgba(0,0,0,0.16)] ${selectedIssueKeys().has(key) ? 'border-[#ff9c96]/55 ring-1 ring-[#ff9c96]/20' : 'border-[#2a3136]'}`}>
                                <div class="relative flex items-start">
                                  <Show when={selectionMode()}>
                                    <label
                                      class="flex shrink-0 cursor-pointer items-center self-stretch px-3 transition-colors hover:bg-[#1a2126]"
                                      title={canSelect(issue()) ? '选择此任务' : '请等待任务结束并保存结果'}
                                    >
                                      <input
                                        type="checkbox"
                                        class="h-4 w-4 cursor-pointer accent-[#da3633]"
                                        aria-label={`选择任务 ${key}`}
                                        checked={selectedIssueKeys().has(key)}
                                        disabled={!canSelect(issue()) || batchDeleting() || (selectedIssueKeys().size >= BATCH_DELETE_LIMIT && !selectedIssueKeys().has(key))}
                                        onChange={() => toggleIssueSelection(issue())}
                                      />
                                    </label>
                                  </Show>
                                  <button
                                    type="button"
                                    class="block min-w-0 flex-1 px-3.5 py-3 text-left transition-colors hover:bg-[#1a2126]"
                                    onClick={() => {
                                      const row = remote().get(issue());
                                      if (row) (row.open || row.origin)?.(); else toggleIssue(issue());
                                    }}
                                    aria-expanded={remote().has(issue()) ? undefined : expandedIssue() === key}
                                  >
                                  <div class="flex items-start justify-between gap-2">
                                    <span class="min-w-0 truncate text-xs text-[#7bd0ff]" title={issue().identifier || issue().id}>
                                      {props.overview ? route(issue()) : issue().identifier || issue().id}
                                    </span>
                                    <span class={`shrink-0 rounded-full px-2 py-0.5 text-[10px] ${issueStateClass(issue().state)}`}>
                                      {status(issue())}
                                    </span>
                                  </div>
                                  <div class="mt-2 line-clamp-3 text-sm font-semibold leading-5 text-[#f1f5f8]">{issue().title || '(未命名)'}</div>
                                  <Show when={hint(issue())}>{value => <small class="block mt-1">{value()}</small>}</Show>
                                  <div class="mt-3 flex items-center justify-between gap-2 text-[10px] text-[#6f7d87]">
                                    <span class="truncate" title={cardContext(issue())}>{cardContext(issue())}</span>
                                    <span>{formatTimestamp(issue().updated_at)}</span>
                                  </div>
                                  <div class="mt-2 flex items-center gap-1.5 text-[10px] text-[#8b949e]">
                                    <svg
                                      xmlns="http://www.w3.org/2000/svg"
                                      class={`h-3 w-3 transition-transform ${expandedIssue() === key ? 'rotate-90' : ''}`}
                                      fill="none"
                                      viewBox="0 0 24 24"
                                      stroke="currentColor"
                                    >
                                      <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 5l7 7-7 7" />
                                    </svg>
                                    {remote().has(issue()) ? remote().get(issue())?.open ? '查看原任务' : '返回本机会话'
                                      : expandedIssue() === key ? '收起详情' : '展开详情'}
                                  </div>
                                  </button>
                                  <Show when={namedSite && !selectionMode() && expandedIssue() !== key && canDelete(issue())}>
                                    <button type="button" class="bench-board-delete" title="删除任务记录"
                                      aria-label={`删除任务记录 ${key}`} disabled={!!deletingIssue() || batchDeleting()}
                                      onClick={() => void deleteIssue(issue())}>
                                      <svg aria-hidden="true" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
                                        <path d="M4 6h16M9 6V3h6v3M6 6l1 14h10M17 20l1-14M10 10v6m4-6v6" />
                                      </svg>
                                    </button>
                                  </Show>
                                </div>

                                <Show when={remote().get(issue())?.origin && remote().get(issue())?.open}>
                                  <button type="button" class="bench-job-origin" onClick={() => remote().get(issue())?.origin?.()}>返回本机会话</button>
                                </Show>
                                <Show when={!remote().has(issue()) && expandedIssue() === key}>
                                  <div class="space-y-3 border-t border-[#2a3136] bg-[#13191d] px-3.5 py-3">
                                    <For each={buildIssueDetailRows(issue())}>
                                      {(row) => (
                                        <div class="rounded-xl border border-[#2a3136] bg-[#10161a] px-3 py-2">
                                          <div class="text-[10px] text-[#6f7d87]">{row.label}</div>
                                          <div class="mt-1 break-words text-[11px] text-[#d5dde3]">{row.value}</div>
                                        </div>
                                      )}
                                    </For>
                                    <Show when={formatAsyncResultSummary(issue().result_summary).text}>
                                      <div>
                                        <div class="mb-1.5 text-[10px] text-[#8b949e]">结果</div>
                                        <div class="tcode-scrollbar max-h-40 overflow-auto whitespace-pre-wrap break-words rounded-xl border border-[#238636]/30 bg-[#0f1913] p-3 text-[11px] text-[#9ee6bb]"><IssueResult issue={issue()} lost={hideUnavailableJob} /></div>
                                      </div>
                                    </Show>
                                    <Show when={issue().error_summary}>
                                      <div>
                                        <div class="mb-1.5 text-[10px] text-[#8b949e]">错误</div>
                                        <div class="tcode-scrollbar max-h-40 overflow-auto whitespace-pre-wrap break-words rounded-xl border border-[#5a1e23] bg-[#201317] p-3 text-[11px] text-[#ffb6b0]">{issue().error_summary}</div>
                                      </div>
                                    </Show>
                                    <JobWorkspacePanel
                                      workspace={issue().workspace}
                                      questionContext={questionContext(issue())}
                                      onQuestionAttached={closeIssuePanel}
                                      title="任务工作区"
                                      onBrowserOpenChange={setWorkspaceBrowserOpen} onAccessLost={hideUnavailableJob}
                                      onActionComplete={() => {
                                        void loadIssues();
                                      }}
                                    />
                                    <div class="flex flex-wrap items-center gap-2 pt-1">
                                      <button
                                        class="rounded-full border border-[#3e484f] bg-[#171c20] px-3 py-2 text-[11px] font-semibold text-[#bdc8d1]"
                                        onClick={() => setSelectedIssueModal(issue())}
                                      >
                                        查看完整结果
                                      </button>
                                      <Show when={trackerActions(issue()) && isCancellableIssue(issue().state) && !isUnresolvedSubmission(issue())}>
                                        <button
                                          class="rounded-full border border-[#f1a02b]/28 bg-[#f1a02b]/12 px-3 py-2 text-[11px] font-semibold text-[#ffe1b3]"
                                          onClick={() => cancelIssue(issue())}
                                          disabled={cancellingIssue() === key}
                                        >
                                          {cancellingIssue() === key ? '正在确认...' : issue().workspace?.cancellation?.state === 'pending' ? '重试取消' : '停止任务'}
                                        </button>
                                      </Show>
                                      <Show when={canDelete(issue()) && !selectionMode()}>
                                        <button
                                          class="rounded-full border border-[#ff9c96]/28 bg-[#ff9c96]/12 px-3 py-2 text-[11px] font-semibold text-[#ffd0cb]"
                                          onClick={() => deleteIssue(issue())}
                                          disabled={deletingIssue() === key}
                                        >
                                          {deletingIssue() === key ? '删除中...' : isUnresolvedSubmission(issue()) ? '删除本地记录' : namedSite ? '删除任务记录' : '删除任务'}
                                        </button>
                                      </Show>
                                    </div>
                                  </div>
                                </Show>
                              </article>
                              )}</Show>
                            )}
                          </For>
                        </Show>
                      </div>
                    </section>
                  )}
                </For>
              </div>
              </Show>
            </div>
        </QueueDialog>
      </Show>

      <Show when={selectedIssueModal()}>
        <QueueDialog label="异步任务详情" detail onClose={closeIssue}>
            <div class="px-5 py-4 border-b border-[#2a3136] bg-[#10161a] flex items-center justify-between">
              <div class="min-w-0">
                <div class="text-xs text-[#8b949e] truncate">{selectedIssueModal()?.identifier || selectedIssueModal()?.id}</div>
                <div class="text-sm font-semibold text-[#e6edf3] truncate">{selectedIssueModal()?.title || '(未命名)'}</div>
              </div>
              <button class="rounded-full border border-[#3e484f] bg-[#171c20] px-3 py-2 text-xs font-semibold text-[#bdc8d1]" onClick={closeIssue}>关闭</button>
            </div>
            <div class="tcode-scrollbar min-h-0 p-5 space-y-4 overflow-auto">
              <div>
                <span class={`text-[11px] px-3 py-1 rounded-full ${issueStateClass(selectedIssueModal()?.state)}`}>
                  {issueStateLabel(selectedIssueModal()?.state, selectedIssueModal() || undefined)}
                </span>
                <Show when={selectedIssueModal() && hint(selectedIssueModal()!)}>
                  {value => <small class="ml-2" role="status">{value()}</small>}
                </Show>
              </div>
              <Show when={formatAsyncResultSummary(selectedIssueModal()?.result_summary).text}>
                <div>
                  <div class="text-xs text-[#8b949e] mb-1">协同队列结果（MCP）</div>
                  <pre class="tcode-scrollbar max-h-72 overflow-auto text-xs text-[#9ee6bb] whitespace-pre-wrap break-words bg-[#0d1216] border border-[#2a3136] rounded-2xl p-4"><IssueResult issue={selectedIssueModal() ?? undefined} lost={hideUnavailableJob} /></pre>
                </div>
              </Show>
              <Show when={selectedFinalResult()}>
                <div>
                  <div class="text-xs text-[#8b949e] mb-1">最终结果（技能）</div>
                  <pre class="text-xs text-[#9fdcff] whitespace-pre-wrap break-words bg-[#0d1216] border border-[#2a3136] rounded-2xl p-4">{selectedFinalResult()}</pre>
                </div>
              </Show>
              <Show when={selectedIssueModal()?.error_summary}>
                <div>
                  <div class="text-xs text-[#8b949e] mb-1">错误</div>
                  <pre class="text-xs text-[#ffb6b0] whitespace-pre-wrap break-words bg-[#201317] border border-[#5a1e23] rounded-2xl p-4">{selectedIssueModal()?.error_summary}</pre>
                </div>
              </Show>
              <JobWorkspacePanel
                workspace={selectedIssueModal()?.workspace}
                questionContext={questionContext(selectedIssueModal())}
                onQuestionAttached={() => { closeIssue(); closeIssuePanel(); }}
                title="任务工作区"
                onBrowserOpenChange={setWorkspaceBrowserOpen} onAccessLost={hideUnavailableJob}
                onActionComplete={() => {
                  void loadIssues();
                }}
              />
              <Show when={isUnresolvedSubmission(selectedIssueModal())}>
                <p class="text-xs text-[#ffe1b3]">远端是否接单尚未确认，请勿重复提交；无法凭本地记录确认停止。可以删除本地记录，但这不会停止可能已启动的远程计算。</p>
              </Show>
              <Show when={canDelete(selectedIssueModal()) && !selectionMode()}>
                <div class="pt-3 border-t border-[#2a3136]">
                  <button
                    class="rounded-full border border-[#ff9c96]/28 bg-[#ff9c96]/12 px-4 py-2 text-sm font-semibold text-[#ffd0cb]"
                    onClick={() => {
                      const issue = selectedIssueModal();
                      if (issue) void deleteIssue(issue);
                    }}
                    disabled={deletingIssue() === issueKey(selectedIssueModal() || ({} as SymphonyLocalIssue))}
                  >
                    {deletingIssue() === issueKey(selectedIssueModal() || ({} as SymphonyLocalIssue)) ? '删除中...' : isUnresolvedSubmission(selectedIssueModal()) ? '删除本地记录' : '删除任务记录'}
                  </button>
                </div>
              </Show>
              <Show when={trackerActions(selectedIssueModal()) && isCancellableIssue(selectedIssueModal()?.state) && !isUnresolvedSubmission(selectedIssueModal())}>
                <div class="pt-3 border-t border-[#2a3136]">
                  <Show when={selectedIssueModal()?.workspace?.cancellation?.state === 'pending'}>
                    <p class="mb-2 text-xs text-[#ffe1b3]" role="status">已请求停止，正在核对。执行端尚未确认，任务仍可能完成。</p>
                  </Show>
                  <button
                    class="rounded-full border border-[#f1a02b]/28 bg-[#f1a02b]/12 px-4 py-2 text-sm font-semibold text-[#ffe1b3]"
                    onClick={() => {
                      const issue = selectedIssueModal();
                      if (issue) void cancelIssue(issue);
                    }}
                    disabled={cancellingIssue() === issueKey(selectedIssueModal() || ({} as SymphonyLocalIssue))}
                  >
                    {cancellingIssue() === issueKey(selectedIssueModal() || ({} as SymphonyLocalIssue)) ? '正在确认...' : selectedIssueModal()?.workspace?.cancellation?.state === 'pending' ? '重试取消' : '停止此任务'}
                  </button>
                </div>
              </Show>
            </div>
        </QueueDialog>
      </Show>
    </div>
  );
}
