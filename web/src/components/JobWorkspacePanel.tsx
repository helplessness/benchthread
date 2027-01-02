import { Show, For, createEffect, createMemo, createSignal, onCleanup } from 'solid-js';
import { jobStatusLabel, toolDisplayLabel } from '../utils/userFacingLabels';
import { localJobResultRoot } from '../utils/jobResultLocation';
import { stationDeadline, stationProgress } from '../utils/symphonyIssueSnapshot';
import {
  cancelRuntimeJob,
  createJobPreviewTicket,
  getLegacyJobDetails,
  getRuntimeJob,
  getRuntimeJobEvents,
  isBuiltInJob,
  recoverJobArtifacts,
  resumeJob,
  retryJob,
  type RuntimeJob,
  type RuntimeJobEvent,
  type JobWorkspaceArtifact,
  type JobTimelineEntry,
  type JobWorkspaceArtifactSource,
  type JobWorkspacePreviewEntry,
  type JobWorkspace,
  type SymphonyIssueCancelAction,
} from '../api/client';
import FileBrowser from './FileBrowser';
import SiteFiles from './SiteFiles';
import ResultConversation from './ResultConversation';
import { namedSite } from '../siteSession';
import { accessLost, watchSiteResult } from '../api/viewAccess';
import { cancelStationExecution } from '../api/compute';
import { stations, type Station } from '../api/space';
import { QueueDialog } from './PanelToolbar';
import JobActionControls from './JobActionControls';
import ExecutionQuestionButton from './ExecutionQuestionButton';
import { taskQuestion, type TaskSnapshot } from './composer/executionReference';
import { sessionStore, type FilePreviewRequest } from '../stores/session';

interface JobWorkspacePanelProps {
  workspace?: JobWorkspace | null;
  title?: string;
  onBrowserOpenChange?: (open: boolean) => void;
  onActionComplete?: () => void;
  onAccessLost?: (id: string) => void;
  questionContext?: TaskSnapshot;
  onQuestionAttached?: () => void;
  hideQuestion?: boolean;
}

function formatPath(value?: string) {
  const text = String(value || '').trim();
  return text || '-';
}

function describeCancelAction(action: SymphonyIssueCancelAction) {
  const kind = String(action.kind || '').trim();
  const kindLabel =
    kind === 'adapter_runner'
      ? '子代理执行进程'
      : kind === 'job_protocol_process_group'
        ? '异步作业进程'
        : kind || '后台进程';
  const status = action.terminated ? '已终止' : '未终止';
  const details = [
    action.pid ? `PID ${action.pid}` : '',
    action.job_id ? `job ${action.job_id}` : '',
    action.process_id ? `process ${action.process_id}` : '',
  ].filter(Boolean).join(' · ');
  const reason = String(action.reason || '').trim();
  return [kindLabel, status, details, reason ? `原因: ${reason}` : '']
    .filter(Boolean)
    .join(' · ');
}

function formatTimestamp(value?: string) {
  const text = String(value || '').trim();
  if (!text) return '-';
  const parsed = new Date(text);
  if (Number.isNaN(parsed.getTime())) return text;
  return parsed.toLocaleString();
}

function describeLifecycleStatus(workspace: JobWorkspace) {
  return stationProgress(workspace)?.label ??
    jobStatusLabel(workspace.lifecycle_status || workspace.status || workspace.issue_state || workspace.tracker_status);
}

function relativePathFromRoot(path: string, root: string) {
  const normalizedPath = String(path || '').trim();
  const normalizedRoot = String(root || '').replace(/\/+$/, '').trim();
  if (!normalizedPath) return '';
  if (!normalizedRoot) return normalizedPath;
  if (normalizedPath === normalizedRoot) return '';
  if (normalizedPath.startsWith(`${normalizedRoot}/`)) {
    return normalizedPath.slice(normalizedRoot.length + 1);
  }
  return normalizedPath;
}

export function selectJobTimeline(
  workspace: JobWorkspace, jobId: string, runtime: JobTimelineEntry[], legacy: JobTimelineEntry[],
  station?: JobTimelineEntry[],
) {
  const siteTimeline = station ?? workspace.timeline;
  if (workspace.job_ref?.broker === 'tcode-site' && Array.isArray(siteTimeline)) {
    // The runtime cursor covers session actions. The site owns the execution history.
    const labels: Record<string, string> = {
      dispatching: '正在提交', accepted: '执行端已接收', cancel_pending: '已请求取消',
      published: '已完成，结果已保存', unknown: '等待执行端确认',
    };
    return siteTimeline.map(({ kind, at }) => ({
      kind, at, title: labels[kind || ''] || jobStatusLabel(kind), source: '本站',
    }));
  }
  const tracker = Array.isArray(workspace.timeline) ? workspace.timeline : [];
  if (runtime.length) {
    // The tracker can already know the task finished while the runtime
    // projection is still collecting the result.
    const terminal = tracker.find(entry => ['completed', 'failed', 'cancelled', 'terminated'].includes(entry.kind || ''));
    if (terminal && isBuiltInJob(jobId, workspace) && !runtime.some(entry => entry.kind === terminal.kind)) {
      const finishedAt = Date.parse(terminal.at || '');
      const next = runtime.findIndex(entry => Date.parse(entry.at || '') > finishedAt);
      return next < 0 ? [...runtime, terminal] : [...runtime.slice(0, next), terminal, ...runtime.slice(next)];
    }
    return runtime;
  }
  return legacy.length ? legacy : tracker;
}

function resolveWorkspaceJobId(workspace?: JobWorkspace | null) {
  if (!workspace) return '';
  return String(
    workspace.job_id ||
    workspace.job_ref?.job_id ||
    workspace.job_ref?.id ||
    ''
  ).trim();
}

// Only a complete, session-bound receipt already supplies both the result
// and its station timeline. Pending/cancellable jobs still need a live cursor.
// Manual bundle recovery requires the original run link. A standalone
// declared task uses its own result viewer. Leave legacy tasks unchanged.
export function supportsBundleRecovery(w: JobWorkspace) {
  if (w.job_ref?.broker === 'tcode-site') return false;
  return !w.input_file_contract?.literal_arguments || Boolean(w.protein_run?.workspace_id);
}

export function hasCompleteSiteReceipt(w: JobWorkspace) {
  return w.job_ref?.broker === 'tcode-site' && !!w.job_id && w.job_id === w.job_ref.job_id &&
    !!w.session_id && !!w.workspace_id && !w.site_execution && w.lifecycle_status === 'completed' &&
    w.action_policy?.cancel === false && !w.cancellation?.state && !!w.completed_at &&
    !!w.result_revision && Array.isArray(w.timeline) && w.timeline.length > 0;
}

// A completed receipt has no live cursor to refresh. Replacing an identical
// board row or updating a chat must not restart the user's disclosure read.
export function sameCompletedReceipt(a: JobWorkspace, b: JobWorkspace) {
  return hasCompleteSiteReceipt(a) && hasCompleteSiteReceipt(b) &&
    a.tenant_id === b.tenant_id && a.user_id === b.user_id &&
    a.workspace_id === b.workspace_id && a.workspace_generation === b.workspace_generation &&
    a.session_id === b.session_id && a.job_id === b.job_id && a.issue_identifier === b.issue_identifier &&
    a.result_revision === b.result_revision && a.completed_at === b.completed_at;
}

export default function JobWorkspacePanel(props: JobWorkspacePanelProps) {
  return <Show when={props.workspace?.execution_channel==='research'} fallback={<StandardWorkspace {...props}/>}>
    <LocalQuestionReceipt workspace={props.workspace!}/>
  </Show>;
}

// Research jobs do not enter the generic runtime monitor. The original
// question is the only owner of the approval, result and cancellation.
function LocalQuestionReceipt(props:{workspace:JobWorkspace}) {
  const steps=[
    ['approved_at','本次已同意'],['accepted_at','本机受理'],['started_at','开始计算'],
    ['returned_at','回执返回'],['settled_at','核账完成'],
  ] as const;
  const receipt=()=>props.workspace.research_receipt;
  const local=(n:number)=>new Date(n*1000).toLocaleString('zh-CN',{hour12:false});
  return <section aria-label="本机核对任务" class="rd rf-receipt">
    <Show when={props.workspace.issue_identifier}>{v=><p>本机受理号　{v()}</p>}</Show>
    <Show when={props.workspace.job_id}>{v=><p>作业号　{v()}</p>}</Show>
    <Show when={receipt()} fallback={<p>{jobStatusLabel(props.workspace.status||'')} · 结果和取消操作请回到原研究问题查看。</p>}>
      <ol><For each={steps}>{([key,label])=><Show when={receipt()?.[key]}>{at=>
        <li>{label} <time dateTime={new Date(at()*1000).toISOString()}>{local(at())}</time></li>
      }</Show>}</For></ol>
    </Show>
  </section>;
}

function StandardWorkspace(props: JobWorkspacePanelProps) {
  const [hydratedWorkspace, setHydratedWorkspace] = createSignal<JobWorkspace | null>(null);
  const [runtimeJob, setRuntimeJob] = createSignal<RuntimeJob | null>(null);
  const [runtimeEvents, setRuntimeEvents] = createSignal<RuntimeJobEvent[]>([]);
  const [runtimeJobError, setRuntimeJobError] = createSignal('');
  const [runtimeCancelLoading, setRuntimeCancelLoading] = createSignal(false);
  const [loadingWorkspace, setLoadingWorkspace] = createSignal(false);
  const [workspaceError, setWorkspaceError] = createSignal('');
  const [openingPreview, setOpeningPreview] = createSignal(false);
  const [actionLoading, setActionLoading] = createSignal<'retry' | 'resubmit' | 'resume' | 'copy' | ''>('');
  const [actionError, setActionError] = createSignal('');
  const [recoveryOpen, setRecoveryOpen] = createSignal(false);
  const [bundleReference, setBundleReference] = createSignal('');
  const [recovering, setRecovering] = createSignal(false);
  const [recoveryMessage, setRecoveryMessage] = createSignal('');
  const [recoveryError, setRecoveryError] = createSignal('');
  const [browserOpen, setBrowserOpen] = createSignal(false);
  const [browserMode, setBrowserMode] = createSignal<'workspace' | 'artifacts'>('workspace');
  const [browserRoot, setBrowserRoot] = createSignal('');
  const [browserArtifactRoot, setBrowserArtifactRoot] = createSignal('');
  const [browserInitialPath, setBrowserInitialPath] = createSignal('');
  const [browserDisplayPath, setBrowserDisplayPath] = createSignal('');
  const [browserPreviewRequest, setBrowserPreviewRequest] = createSignal<FilePreviewRequest | null>(null);
  let disposed = false;

  const effectiveWorkspace = createMemo<JobWorkspace>(() => ({
    ...(props.workspace || {}),
    ...(hydratedWorkspace() || {}),
  }));
  const effectiveJobId = createMemo(() => resolveWorkspaceJobId(effectiveWorkspace()));
  const siteJob = () => namedSite && effectiveWorkspace().job_ref?.broker === 'tcode-site';
  const accountExecution = () => siteJob() ? effectiveWorkspace().site_execution : undefined;
  const result = () => siteJob() ? effectiveWorkspace().artifact_catalog?.ref : undefined;
  const [withdrawn, setWithdrawn] = createSignal(false);
  const [fileSites, setFileSites] = createSignal<Station[]>([]);
  const closeResult = () => setFileSites([]);
  createEffect(() => {
    effectiveJobId();
    setWithdrawn(false);
    closeResult();
  });
  createEffect(() => {
    const job = effectiveJobId();
    if (!job || !result() || withdrawn()) return;
    onCleanup(watchSiteResult(job, () => {
      closeResult();
      setWithdrawn(true);
      props.onAccessLost?.(job);
    }));
  });
  const openResult = async () => {
    const job = effectiveJobId(), ref = result(), workspace = effectiveWorkspace().workspace_id;
    if (!job || (!workspace && !accountExecution()) || !ref) return;
    const sites = await stations(workspace || '', false).catch(() => []);
    if (disposed || withdrawn() || job !== effectiveJobId() || result()?.version !== ref.version) return;
    if (!sites.length) { setWorkspaceError('本站文件服务暂不可用'); return; }
    setFileSites(sites);
  };
  const recoveryAllowed = () => Boolean(supportsBundleRecovery(effectiveWorkspace()) && effectiveJobId() && effectiveWorkspace().issue_identifier
    && ['failed', 'cancelled', 'canceled', 'completed', 'done', 'closed'].includes(String(
      effectiveWorkspace().tracker_status || effectiveWorkspace().lifecycle_status || effectiveWorkspace().status || '',
    ).toLowerCase()));
  const recoverArtifacts = async () => {
    if (recovering() || !recoveryAllowed()) return;
    const sessionId = sessionStore.currentSessionId();
    const jobId = effectiveJobId();
    setRecovering(true); setRecoveryError(''); setRecoveryMessage('');
    try {
      const data = await recoverJobArtifacts(jobId, {
        session_id: effectiveWorkspace().session_id || sessionId || '',
        workspace_id: effectiveWorkspace().workspace_id || sessionStore.currentSession()?.workspace_id || '',
        tracker_identifier: effectiveWorkspace().issue_identifier || '', bundle_id: bundleReference().trim(),
      });
      if (sessionId !== sessionStore.currentSessionId() || jobId !== effectiveJobId()) return;
      setHydratedWorkspace({...effectiveWorkspace(), ...data.workspace});
      setRecoveryMessage(`已取回并校验 ${data.recovery.total_files} 个文件。原任务状态保留，未重新运行计算。`);
      props.onActionComplete?.();
    } catch (error) {
      if (sessionId === sessionStore.currentSessionId() && jobId === effectiveJobId()) setRecoveryError(error instanceof Error ? error.message : '取回失败，未重新提交计算');
    } finally { setRecovering(false); }
  };
  createEffect(() => {
    effectiveJobId();
    setRecoveryOpen(false); setBundleReference(''); setRecoveryMessage(''); setRecoveryError('');
  });

  const hasWorkspace = createMemo(() => {
    const workspace = effectiveWorkspace();
    return Boolean(
      workspace.job_id ||
      workspace.job_ref?.job_id ||
      workspace.job_ref?.id ||
      workspace.run_id ||
      workspace.workdir ||
      workspace.tool ||
      workspace.task_type ||
      workspace.issue_identifier ||
      workspace.session_id ||
      workspace.parent_session_id ||
      workspace.status ||
      workspace.issue_state ||
      workspace.lifecycle_status ||
      workspace.context_file ||
      workspace.log_file ||
      (workspace.orchestration && Object.keys(workspace.orchestration).length > 0) ||
      (workspace.tool_contract && Object.keys(workspace.tool_contract).length > 0) ||
      (workspace.action_policy && Object.keys(workspace.action_policy).length > 0) ||
      (Array.isArray(workspace.preview_ports) && workspace.preview_ports.length > 0) ||
      (Array.isArray(workspace.expected_artifacts) && workspace.expected_artifacts.length > 0) ||
      (Array.isArray(workspace.timeline) && workspace.timeline.length > 0) ||
      (workspace.input_snapshot && Object.keys(workspace.input_snapshot).length > 0) ||
      (workspace.input_summary && Object.keys(workspace.input_summary).length > 0)
    );
  });

  const firstArtifactEntry = createMemo<JobWorkspaceArtifact | null>(() => {
    const workspace = effectiveWorkspace();
    const entries = Array.isArray(workspace.artifact_entries) ? workspace.artifact_entries : [];
    if (entries.length > 0) {
      return entries[0];
    }
    const artifacts = Array.isArray(workspace.artifacts) && workspace.artifacts.length > 0
      ? workspace.artifacts
      : Array.isArray(workspace.expected_artifacts)
        ? workspace.expected_artifacts
        : [];
    const firstPath = String(artifacts[0] || '').trim();
    if (!firstPath) return null;
    return {
      path: firstPath,
      type: firstPath.includes('.') ? 'file' : 'directory',
    };
  });

  const firstArtifact = createMemo(() => {
    return String(firstArtifactEntry()?.path || '').trim();
  });

  const artifactSource = createMemo<JobWorkspaceArtifactSource>(() => {
    const source = effectiveWorkspace().artifact_source;
    return source && typeof source === 'object' ? source : {};
  });

  const previewEntries = createMemo<JobWorkspacePreviewEntry[]>(() => {
    const entries = effectiveWorkspace().preview_entries;
    return Array.isArray(entries) ? entries : [];
  });

  const firstPreviewPort = createMemo(() => {
    const ports = effectiveWorkspace().preview_ports || [];
    return ports.length > 0 ? Number(ports[0]) : 0;
  });

  const timelineEntries = createMemo<JobTimelineEntry[]>(() => {
    const builtIn = isBuiltInJob(effectiveJobId(), effectiveWorkspace());
    const canonical = runtimeEvents().map((event) => ({
      kind: builtIn ? event.status || event.phase : event.phase || event.status,
      at: event.created_at ? new Date(event.created_at * 1000).toISOString() : undefined,
      title: `${event.status || 'unknown'} · Cursor ${event.cursor}`,
      source: runtimeJob()?.provider || 'task-runtime',
      details: event.phase || '',
      metadata: event.metadata,
    }));
    return selectJobTimeline(
      effectiveWorkspace(), effectiveJobId(), canonical, hydratedWorkspace()?.timeline || [],
      accountExecution()?.timeline ?? runtimeJob()?.metadata?.site_timeline,
    );
  });

  const supportsResume = createMemo(() => {
    const workspace = effectiveWorkspace();
    return Boolean(workspace.resume_supported || String(workspace.resume_command || '').trim());
  });
  const actionPolicy = createMemo<Record<string, any>>(() => {
    const policy = effectiveWorkspace().action_policy;
    return policy && typeof policy === 'object' ? policy : {};
  });

  const isTerminalState = createMemo(() => {
    const normalized = String(
      effectiveWorkspace().lifecycle_status ||
      effectiveWorkspace().status ||
      effectiveWorkspace().issue_state ||
      ''
    ).trim().toLowerCase();
    return normalized === 'completed'
      || normalized === 'done'
      || normalized === 'closed'
      || normalized === 'failed'
      || normalized === 'cancelled'
      || normalized === 'canceled'
      || normalized === 'terminated';
  });

  const retryReason = createMemo(() => {
    const workspace = effectiveWorkspace();
    const policyRetry = actionPolicy().retry;
    if (policyRetry && typeof policyRetry === 'object') {
      return String(policyRetry.reason || '').trim();
    }
    const explicit = String(workspace.retry_reason || workspace.resubmit_reason || '').trim();
    if (explicit) return explicit;
    if (!effectiveJobId()) {
      return '当前任务还没有真正生成 job_id，通常仍停留在 Todo 或人工审核阶段。';
    }
    if (!isTerminalState()) {
      return `当前任务状态是 ${describeLifecycleStatus(workspace)}，只有终态任务才能重试。`;
    }
    return '';
  });

  const retryAvailable = createMemo(() => {
    const workspace = effectiveWorkspace();
    const policyRetry = actionPolicy().retry;
    if (policyRetry && typeof policyRetry === 'object') return Boolean(policyRetry.available);
    if (workspace.retry_available === false || workspace.resubmit_available === false) return false;
    return !retryReason();
  });

  const resumeReason = createMemo(() => {
    const workspace = effectiveWorkspace();
    const policyResume = actionPolicy().resume;
    if (policyResume && typeof policyResume === 'object') {
      return String(policyResume.reason || '').trim();
    }
    const explicit = String(workspace.resume_reason || '').trim();
    if (explicit) return explicit;
    if (!effectiveJobId()) {
      return '当前任务还没有真正生成 job_id，暂时不能恢复。';
    }
    if (!supportsResume()) {
      return '当前执行层没有声明 resume 能力，所以只能重试，不能恢复。';
    }
    if (!isTerminalState()) {
      return `当前任务状态是 ${describeLifecycleStatus(workspace)}，只有终态任务才能恢复。`;
    }
    return '';
  });

  const resumeAvailable = createMemo(() => {
    const workspace = effectiveWorkspace();
    const policyResume = actionPolicy().resume;
    if (policyResume && typeof policyResume === 'object') return Boolean(policyResume.available);
    if (workspace.resume_available === false) return false;
    return !resumeReason();
  });

  const dirname = (path: string) => path.split('/').slice(0, -1).join('/') || '/';

  const openBrowser = (
    path?: string,
    type?: 'file' | 'directory',
    mode: 'workspace' | 'artifacts' = 'workspace',
  ) => {
    const nextPath = String(path || '').trim();
    const workspaceRoot = String(effectiveWorkspace().workdir || '').trim();
    const artifactRoot = String(artifactSource().root || '').trim();
    let nextRoot = mode === 'artifacts' ? artifactRoot : workspaceRoot;
    let nextDisplayPath = nextPath || nextRoot;
    let preview: FilePreviewRequest | null = null;

    if (mode === 'artifacts') {
      if (nextPath) {
        const relativePath = relativePathFromRoot(nextPath, artifactRoot);
        if (type === 'directory') {
          preview = null;
          nextDisplayPath = nextPath;
          nextRoot = artifactRoot;
          setBrowserPreviewRequest(null);
          setBrowserInitialPath(relativePathFromRoot(nextPath, artifactRoot));
          setBrowserDisplayPath(nextDisplayPath);
          setBrowserArtifactRoot(artifactRoot);
          setBrowserRoot('');
          setBrowserMode('artifacts');
          setBrowserOpen(true);
          return;
        }
        preview = relativePath ? { path: relativePath, key: Date.now() } : null;
        nextDisplayPath = nextPath;
      }
      setBrowserArtifactRoot(artifactRoot);
      setBrowserInitialPath('');
      setBrowserRoot('');
      setBrowserMode('artifacts');
      setBrowserDisplayPath(nextDisplayPath || artifactRoot);
      setBrowserPreviewRequest(preview);
      setBrowserOpen(true);
      return;
    }

    if (nextPath) {
      if (type === 'directory') {
        nextRoot = nextPath;
      } else if (type === 'file') {
        nextRoot = dirname(nextPath);
        preview = { path: nextPath, key: Date.now() };
      } else if (nextPath.startsWith('/')) {
        nextRoot = dirname(nextPath);
        preview = { path: nextPath, key: Date.now() };
      } else {
        preview = { path: nextPath, key: Date.now() };
      }
    }

    setBrowserMode('workspace');
    setBrowserArtifactRoot('');
    setBrowserInitialPath('');
    setBrowserRoot(nextRoot || workspaceRoot);
    setBrowserDisplayPath(nextPath || workspaceRoot);
    setBrowserPreviewRequest(preview);
    setBrowserOpen(true);
  };

  const closeBrowser = () => {
    setBrowserOpen(false);
  };

  const openPreview = async (requestedPort?: number) => {
    const jobId = effectiveJobId();
    const port = requestedPort || firstPreviewPort();
    if (!jobId || !port) return;

    setOpeningPreview(true);
    try {
      const data = await createJobPreviewTicket(jobId, port);
      if (!data.open_url) {
        throw new Error('预览地址为空');
      }
      window.open(data.open_url, '_blank', 'noopener,noreferrer');
    } catch (error) {
      const msg = error instanceof Error ? error.message : String(error);
      sessionStore.setStatus(`打开预览失败: ${msg}`);
    } finally {
      setOpeningPreview(false);
    }
  };

  const openPreviewEntry = async (entry: JobWorkspacePreviewEntry) => {
    const kind = String(entry.type || '').trim();
    if (kind === 'service' && entry.port) {
      await openPreview(Number(entry.port));
      return;
    }
    const openUrl = String(entry.open_url || '').trim();
    if (!openUrl) return;
    window.open(openUrl, '_blank', 'noopener,noreferrer');
  };

  const actionScope = () => {
    const workspace = props.workspace;
    return JSON.stringify([
      sessionStore.currentSessionId(), workspace?.tenant_id, workspace?.user_id,
      workspace?.workspace_id, workspace?.session_id, workspace?.issue_identifier,
      resolveWorkspaceJobId(workspace),
    ]);
  };

  const handleJobAction = async (action: 'retry' | 'resubmit' | 'resume') => {
    const jobId = effectiveJobId();
    if (!jobId) return;
    const scope = actionScope();
    const isCurrent = () => !disposed && actionScope() === scope;
    const sourceWorkspace = effectiveWorkspace();
    const [label, accepted] = {
      retry: ['重试', '已重新提交任务'],
      resubmit: ['重新提交', '已按原参数新建任务'],
      resume: ['恢复', '已提交恢复任务'],
    }[action];
    setActionError('');
    setActionLoading(action);
    setWorkspaceError('');
    try {
      const payload = { reuse_issue: action !== 'resubmit' };
      const data = await (action === 'resume' ? resumeJob(jobId, payload) : retryJob(jobId, payload));
      if (!isCurrent()) return;
      const warning = data.tracker_update === 'conflict' || data.tracker_update === 'failed'
        ? '任务已受理，追踪记录未更新。'
        : '';
      setWorkspaceError(warning);
      sessionStore.setStatus(warning
        ? `${warning}新作业 ID 为 ${data.job_id}`
        : `${accepted}，新的 job_id: ${data.job_id}`);
      try {
        const details = await getLegacyJobDetails(data.job_id || jobId, data.workspace || sourceWorkspace);
        if (isCurrent()) setHydratedWorkspace(details);
      } catch (error) {
        if (isCurrent()) {
          const message = error instanceof Error ? error.message : String(error);
          setWorkspaceError(`${warning || '任务已受理。'}详情刷新失败：${message}`);
        }
      }
      if (isCurrent()) props.onActionComplete?.();
    } catch (error) {
      if (isCurrent()) {
        const message = error instanceof Error ? error.message : String(error);
        setActionError(message);
        sessionStore.setStatus(`${label}失败: ${message}`);
      }
    } finally {
      setActionLoading('');
    }
  };

  createEffect(() => {
    const workspace = props.workspace || null;
    // Do not let hydration of the previous snapshot mask a new tracker state.
    setHydratedWorkspace(null);
    setWorkspaceError('');
    const jobId = resolveWorkspaceJobId(workspace);
    if (!workspace || !jobId) {
      setLoadingWorkspace(false);
      return;
    }

    const controller = new AbortController();
    const { signal } = controller;
    onCleanup(() => controller.abort());
    setLoadingWorkspace(true);
    void getLegacyJobDetails(jobId, workspace, signal)
      .then((details) => {
        if (signal.aborted) return;
        setHydratedWorkspace(details);
        setActionError('');
      })
      .catch((error: Error) => {
        if (signal.aborted) return;
        setHydratedWorkspace(null);
        setWorkspaceError(error.message);
      })
      .finally(() => {
        if (!signal.aborted) setLoadingWorkspace(false);
      });
  });

  const lazyRuntime = createMemo(() => namedSite && hasCompleteSiteReceipt(effectiveWorkspace()));
  // Only the technical lookup is stable. The visible row, result rights,
  // cancellation controls and timeline always use the current projection.
  const runtimeSource = createMemo<JobWorkspace>(() => effectiveWorkspace(), {}, {
    equals: (a, b) => namedSite && sameCompletedReceipt(a, b),
  });
  const [showTechnical, setShowTechnical] = createSignal(false);
  let runtimeScope = '';
  createEffect(() => {
    const workspace = runtimeSource();
    const jobId = resolveWorkspaceJobId(workspace);
    const lazy = namedSite && hasCompleteSiteReceipt(workspace);
    const currentSession = lazy ? undefined : sessionStore.currentSession();
    const sessionId = String(
      workspace.session_id || currentSession?.session_id || '',
    ).trim();
    const workspaceId = String(
      workspace.workspace_id || currentSession?.workspace_id || '',
    ).trim();
    const scope = JSON.stringify([workspace.tenant_id, workspace.user_id, workspaceId, workspace.workspace_generation,
      sessionId, jobId, workspace.issue_identifier, workspace.job_ref?.broker, lazy && workspace.result_revision]);
    if (scope !== runtimeScope) {
      runtimeScope = scope;
      setShowTechnical(false);
      setRuntimeJob(null);
      setRuntimeEvents([]);
      setRuntimeJobError('');
    }
    if ((namedSite && workspace.job_ref?.broker === 'tcode-site' && workspace.site_execution) ||
      !jobId || !sessionId || !workspaceId) {
      return;
    }
    if (lazy && (!showTechnical() || withdrawn())) {
      setRuntimeJob(null);
      setRuntimeEvents([]);
      setRuntimeJobError('');
      return;
    }
    const request = new AbortController();
    const { signal } = request;
    void getRuntimeJob(jobId, sessionId, workspaceId, {
      trackerIdentifier: workspace.issue_identifier, signal,
    })
      .then(async (job) => {
        if (signal.aborted) return;
        if (!job) {
          setRuntimeJob(null);
          setRuntimeEvents([]);
          setRuntimeJobError('');
          return;
        }
        const eventPage = siteJob() && Array.isArray(job.metadata?.site_timeline)
          ? { events: [] } : await getRuntimeJobEvents(jobId, sessionId, workspaceId, 0, signal);
        if (signal.aborted) return;
        setRuntimeJob(job);
        setRuntimeEvents(eventPage.events);
        setRuntimeJobError('');
      })
      .catch((error) => {
        if (signal.aborted) return;
        setRuntimeJob(null);
        setRuntimeEvents([]);
        setRuntimeJobError(error instanceof Error ? error.message : '统一任务运行时不可用');
      });

    onCleanup(() => request.abort());
  });

  /** 使用当前 Owner 和最新 Cursor 取消统一 Job，并立即更新面板投影。 */
  const handleRuntimeCancel = async () => {
    const execution = accountExecution();
    if (execution) {
      if (runtimeCancelLoading() || !effectiveWorkspace().action_policy?.cancel) return;
      const id = effectiveJobId();
      setRuntimeCancelLoading(true);
      try {
        await cancelStationExecution(id, execution.attempt, execution.revision);
        if (!disposed && id === effectiveJobId()) setRuntimeJobError('');
      } catch (error) {
        if (!disposed && id === effectiveJobId()) setRuntimeJobError(error instanceof Error ? error.message : '请核对原任务。');
      } finally {
        if (!disposed && id === effectiveJobId()) {
          setRuntimeCancelLoading(false);
          props.onActionComplete?.();
        }
      }
      return;
    }
    const job = runtimeJob();
    const currentSession = sessionStore.currentSession();
    const sessionId = String(
      effectiveWorkspace().session_id || currentSession?.session_id || '',
    ).trim();
    const workspaceId = String(
      effectiveWorkspace().workspace_id || currentSession?.workspace_id || '',
    ).trim();
    if (!job || !sessionId || !workspaceId) return;
    setRuntimeCancelLoading(true);
    try {
      const updated = await cancelRuntimeJob(
        effectiveJobId(),
        sessionId,
        workspaceId,
        job.cursor,
        job.attempt && job.revision ? {
          attempt: job.attempt,
          expected_revision: job.revision,
          operation_id: `cancel-${job.attempt}-${job.revision}-${job.cursor}`,
        } : undefined,
      );
      if (disposed || job.job_id !== runtimeJob()?.job_id) return;
      setRuntimeJob(updated);
      props.onActionComplete?.();
      if (!siteJob()) {
        const eventPage = await getRuntimeJobEvents(effectiveJobId(), sessionId, workspaceId);
        if (disposed || job.job_id !== runtimeJob()?.job_id) return;
        setRuntimeEvents(eventPage.events);
      }
      setRuntimeJobError('');
      sessionStore.setStatus(updated.status === 'cancelled' ? '任务已取消'
        : updated.phase === 'cancel_pending' ? '已请求取消，等待执行端确认' : '任务状态已更新');
    } catch (error) {
      if (disposed || job.job_id !== runtimeJob()?.job_id) return;
      const message = error instanceof Error ? error.message : '取消任务失败';
      setRuntimeJobError(message);
      sessionStore.setStatus(`取消任务失败: ${message}`);
    } finally {
      setRuntimeCancelLoading(false);
    }
  };

  createEffect(() => {
    props.onBrowserOpenChange?.(browserOpen() || !!fileSites().length);
  });

  onCleanup(() => {
    disposed = true;
    props.onBrowserOpenChange?.(false);
  });

  const panelButtonClass = 'rounded-full border border-[#3e484f] bg-[#171c20] px-3 py-2 text-xs font-semibold text-[#bdc8d1] transition-colors hover:border-[#7bd0ff]/35 hover:text-[#8ed5ff] disabled:opacity-50';
  const previewButtonClass = 'rounded-full border border-[#38bdf8]/28 bg-[#38bdf8]/12 px-3 py-2 text-xs font-semibold text-[#8ed5ff] disabled:opacity-50';

  return (
    <Show when={!withdrawn() && hasWorkspace()} fallback={
      <Show when={withdrawn()}><div role="status" class="p-4 text-sm">{accessLost}</div></Show>
    }>
      <div class="overflow-hidden rounded-3xl border border-[#2a3136] bg-[#13191d] shadow-[0_14px_34px_rgba(0,0,0,0.16)]">
        <div class="flex items-center justify-between border-b border-[#2a3136] bg-[#10161a] px-4 py-4">
          <div>
            <div class="text-[11px] font-semibold uppercase tracking-[0.18em] text-[#7bd0ff]">
            {props.title || '任务工作区'}
            </div>
            <div class="mt-1 text-xs text-[#8b949e]">作业目录、时间线与恢复动作</div>
          </div>
          <Show when={loadingWorkspace()}>
            <div class="rounded-full border border-[#3e484f] bg-[#171c20] px-3 py-1 text-[11px] text-[#9faeb7]">同步中...</div>
          </Show>
        </div>

        <div class="space-y-3 p-4 text-[11px] text-[#c9d1d9]">
          <div>操作: {effectiveWorkspace().job_ref?.broker === 'tcode-site'
            ? props.questionContext?.title || effectiveWorkspace().tool || '本站计算'
            : toolDisplayLabel(effectiveWorkspace().tool || effectiveWorkspace().task_type)}</div>
          <div>状态: {describeLifecycleStatus(effectiveWorkspace())}</div>
          <Show when={stationProgress(effectiveWorkspace())?.expired}>
            <div>已到期限，任务是否停止仍待核实。请勿重复提交。</div>
          </Show>
          <Show when={!props.hideQuestion && !loadingWorkspace() && !accountExecution()}>
            <ExecutionQuestionButton question={taskQuestion({
              ...props.questionContext, workspace: effectiveWorkspace(), runtime: runtimeJob(),
            })} onAttached={props.onQuestionAttached}/>
          </Show>
          <Show when={isBuiltInJob(effectiveJobId(), effectiveWorkspace()) && effectiveWorkspace().lifecycle_status === 'completed' && (!siteJob() || result())}>
            <div role="status">{
              effectiveWorkspace().transfer_state === 'catalog' || effectiveWorkspace().artifact_catalog?.source === 'site'
                ? '结果在原站点的个人文件中，可按需保存到本机。'
                : effectiveWorkspace().artifact_catalog && !effectiveWorkspace().artifact_recovery
                  ? '结果清单已就绪，文件可按需取回。'
                  : effectiveWorkspace().transfer_state === 'ready' ? '结果已就绪' : '计算已完成，结果待取回，无需重新提交。'
            }</div>
          </Show>
          <div class="flex flex-wrap gap-2 border-t border-[#2a3136] pt-3">
            <button
              class={panelButtonClass}
              onClick={() => openBrowser()}
              disabled={!effectiveWorkspace().workdir}
            >
              查看工作区
            </button>
            <button
              class={panelButtonClass}
              onClick={() => openBrowser(effectiveWorkspace().log_file)}
              disabled={!effectiveWorkspace().log_file}
            >
              查看日志
            </button>
            <button
              class={panelButtonClass}
              onClick={() => {
                if (result()) { void openResult(); return; }
                const localRoot = localJobResultRoot(effectiveWorkspace());
                if (localRoot) {
                  openBrowser(localRoot, 'directory', 'workspace');
                  setBrowserInitialPath(localRoot);
                  return;
                }
                openBrowser(
                  firstArtifactEntry()?.path || artifactSource().root || effectiveWorkspace().workdir,
                  firstArtifactEntry()?.type,
                  effectiveJobId() && artifactSource().browse_api === 'job_artifacts' ? 'artifacts' : 'workspace'
                );
              }}
              disabled={!result() && !firstArtifact() && !effectiveWorkspace().workdir}
            >
              查看结果文件
            </button>
            <Show when={siteJob() && !!effectiveJobId() && effectiveWorkspace().result_revision} keyed>{revision =>
              <ResultConversation job={effectiveJobId()!} revision={revision} buttonClass={panelButtonClass}
                workspace={effectiveWorkspace().workspace_id} result={result()} close={props.onQuestionAttached}/>
            }</Show>
            <Show when={result() && fileSites().length}>
              <QueueDialog label="任务结果" detail onClose={closeResult}>
                <SiteFiles desktop={false} workspace={effectiveWorkspace().workspace_id || ''}
                  sites={fileSites()} result={result()} executionId={effectiveJobId()} fromJob leave={closeResult}/>
              </QueueDialog>
            </Show>
            <Show when={firstPreviewPort() > 0 && effectiveJobId()}>
              <button
                class={previewButtonClass}
                onClick={() => void openPreview()}
                disabled={openingPreview()}
              >
                {openingPreview() ? '打开中...' : '打开预览'}
              </button>
            </Show>
            <Show when={effectiveJobId() && !siteJob()}>
              <JobActionControls
                loading={actionLoading()}
                retryAvailable={retryAvailable()}
                retryReason={retryReason()}
                resumeAvailable={resumeAvailable()}
                resumeReason={resumeReason()}
                onRetry={() => void handleJobAction('retry')}
                onResubmit={() => void handleJobAction('resubmit')}
                onResume={() => void handleJobAction('resume')}
              />
            </Show>
            <Show when={recoveryAllowed()}><button type="button" class={panelButtonClass} onClick={() => setRecoveryOpen(!recoveryOpen())} aria-expanded={recoveryOpen()}>取回已有产物</button></Show>
          </div>

          <Show when={effectiveWorkspace().recovery?.state === 'retry_wait' && effectiveWorkspace().recovery?.error}>
            {message => <p role="status" class="text-sm">{message()}</p>}
          </Show>
          <Show when={recoveryOpen()}>
            <div class="space-y-2 rounded-xl border border-current/20 p-3" aria-busy={recovering()}>
              <p class="text-sm">仅下载并校验已生成的文件，不重新运行计算；保留原任务的超时或失败记录。产物包必须带有当前任务与运行的归属信息。</p>
              <label class="block text-sm">产物包引用
                <input class="input input-bordered mt-1 w-full" value={bundleReference()} disabled={recovering()} onInput={e => setBundleReference(e.currentTarget.value)} placeholder="粘贴已有产物包引用" />
              </label>
              <button type="button" class={panelButtonClass} disabled={recovering() || !/^bundle_[A-Za-z0-9_-]{1,100}$/.test(bundleReference().trim())} onClick={() => void recoverArtifacts()}>{recovering() ? '正在下载并校验…' : '取回文件，不重新运行'}</button>
              <Show when={recoveryError()}><p role="alert" class="text-sm">{recoveryError()}</p></Show>
              <Show when={recoveryMessage()}><p role="status" class="text-sm">{recoveryMessage()}</p></Show>
            </div>
          </Show>
          <Show when={effectiveWorkspace().artifact_recovery}><p class="text-sm">已取回 {effectiveWorkspace().artifact_recovery?.total_files} 个已有文件；原任务状态保持不变。</p></Show>

          <Show when={effectiveWorkspace().submitted_at}><div>提交时间: {formatTimestamp(effectiveWorkspace().submitted_at)}</div></Show>
          <Show when={effectiveWorkspace().started_at}><div>开始时间: {formatTimestamp(effectiveWorkspace().started_at)}</div></Show>
          <Show when={stationDeadline(effectiveWorkspace())}>{deadline =>
            <div>执行期限: {deadline()}</div>
          }</Show>
          <Show when={effectiveWorkspace().completed_at}><div>完成时间: {formatTimestamp(effectiveWorkspace().completed_at)}</div></Show>
          <Show when={effectiveWorkspace().cancelled_at}><div>取消时间: {formatTimestamp(effectiveWorkspace().cancelled_at)}</div></Show>
          <Show when={effectiveWorkspace().retry_of || effectiveWorkspace().resume_of}>
            <div>
              任务谱系:
              {' '}
              {formatPath(
                effectiveWorkspace().resume_of
                  ? `从 ${effectiveWorkspace().resume_of} 恢复`
                  : `从 ${effectiveWorkspace().retry_of} 重试`
              )}
            </div>
          </Show>
          <Show when={effectiveWorkspace().review_lineage && Object.keys(effectiveWorkspace().review_lineage || {}).length > 0}>
            <div>
              审核轨迹:
              {' '}
              {formatPath(
                `${String(effectiveWorkspace().review_lineage?.identifier || '').trim()} ${String(effectiveWorkspace().review_lineage?.status || '').trim()}`
              )}
            </div>
          </Show>
          <Show when={accountExecution() && !isTerminalState() && effectiveWorkspace().action_policy?.cancel}>
            <button type="button" class={panelButtonClass} disabled={runtimeCancelLoading()} onClick={() => void handleRuntimeCancel()}>
              {runtimeCancelLoading() ? '取消中...' : '取消任务'}
            </button>
          </Show>
          <Show when={lazyRuntime() || !!runtimeJob()}>
            <div class="space-y-2 border-t border-[#2a3136] pt-2">
              <Show when={!siteJob() && !isTerminalState() && runtimeJob()}>
                {job => <div>执行状态：{describeLifecycleStatus({ status: job().status })}</div>}
              </Show>
              <details open={showTechnical()} onToggle={event => setShowTechnical(event.currentTarget.open)}>
                <summary class="cursor-pointer">高级：运行时技术信息</summary>
                <Show when={runtimeJob()} fallback={!runtimeJobError() && <div role="status">正在读取…</div>}>
                  {jobAccessor => <>
                    <div>最近一次运行时记录：{jobAccessor().phase || '-'}</div>
                    <div>Provider: {jobAccessor().provider}</div>
                    <div>Cursor: {jobAccessor().cursor}</div>
                    <div>Workspace Owner: {jobAccessor().owner.workspace_id}</div>
                  </>}
                </Show>
              </details>
              <Show when={runtimeJob()}>{jobAccessor =>
                <Show when={!isTerminalState() && jobAccessor().cancellation_supported && !['completed', 'failed', 'cancelled'].includes(jobAccessor().status)}>
                  <button
                    class={panelButtonClass}
                    onClick={() => void handleRuntimeCancel()}
                    disabled={runtimeCancelLoading()}
                  >
                    {runtimeCancelLoading() ? '取消中...' : '取消任务'}
                  </button>
                </Show>
              }</Show>
            </div>
          </Show>
          <Show when={workspaceError()}>{message => (
            <div role="alert" class="rounded-2xl border border-[#5a1e23] bg-[#201317] p-3 text-[#ffb6b0]">{message()}</div>
          )}</Show>
          <Show when={runtimeJobError()}>
            <div class="rounded-2xl border border-[#5a1e23] bg-[#201317] p-3 text-[10px] text-[#ffb6b0] whitespace-pre-wrap break-words">
              统一任务运行时: {runtimeJobError()}
            </div>
          </Show>
          <Show when={previewEntries().length > 0}>
            <div class="space-y-2 border-t border-[#2a3136] pt-2">
              <div class="text-[10px] text-[#8b949e]">可用预览</div>
              <For each={previewEntries()}>
                {(entry) => (
                  <div class="flex items-center justify-between gap-2">
                    <div class="min-w-0 truncate" title={entry.path ? formatPath(entry.path) : undefined}>
                      {entry.label || (entry.path ? formatPath(entry.path).split('/').pop() : entry.type || '预览')}
                      <Show when={entry.port}> · 端口 {entry.port}</Show>
                    </div>
                    <button
                      class={previewButtonClass + " shrink-0 whitespace-nowrap"}
                      onClick={() => void openPreviewEntry(entry)}
                    >
                      打开
                    </button>
                  </div>
                )}
              </For>
            </div>
          </Show>
          <Show when={timelineEntries().length > 0}>
            <details class="space-y-2 border-t border-[#2a3136] pt-2">
              <summary class="cursor-pointer">任务时间线（{timelineEntries().length}）</summary>
              <div class="space-y-1">
                <For each={timelineEntries()}>
                  {(entry) => (
                    <div class="rounded-2xl border border-[#2a3136] bg-[#171c20] px-3 py-2">
                      <div class="text-[10px] text-[#e6edf3]">{entry.title || entry.kind || '事件'}</div>
                      <div class="text-[10px] text-[#8b949e]">
                        {formatTimestamp(entry.at)} · {entry.source || '-'}
                      </div>
                      <Show when={String(entry.details || '').trim()}>
                        <div class="text-[10px] text-[#c9d1d9] whitespace-pre-wrap break-words">{entry.details}</div>
                      </Show>
                    </div>
                  )}
                </For>
              </div>
            </details>
          </Show>
          <Show when={effectiveWorkspace().cancel_actions && (effectiveWorkspace().cancel_actions || []).length > 0}>
            <div class="space-y-1 border-t border-[#2a3136] pt-2">
              <div class="text-[10px] text-[#8b949e]">停止结果</div>
              <For each={effectiveWorkspace().cancel_actions || []}>
                {(action) => <div>{describeCancelAction(action)}</div>}
              </For>
            </div>
          </Show>
          <Show when={['retry', 'resume', 'cancel', 'continue'].some(name => actionPolicy()[name] && typeof actionPolicy()[name] === 'object')}>
            <details class="space-y-1 border-t border-[#2a3136] pt-2">
              <summary class="cursor-pointer">高级：动作策略与不可用原因</summary>
              <For each={['retry', 'resume', 'cancel', 'continue']}>
                {(name) => {
                  const action = actionPolicy()[name];
                  if (!action || typeof action !== 'object') return null;
                  return (
                    <div>
                      {name}: {action.available ? '可用' : '不可用'}
                      <Show when={String(action.reason || '').trim()}>
                        {' · '}{String(action.reason || '').trim()}
                      </Show>
                    </div>
                  );
                }}
              </For>
            </details>
          </Show>

          <Show when={!siteJob() && effectiveJobId() && retryReason()}>
            <div class="text-[10px] text-[#d29922]">
              当前不可重试: {retryReason()}
            </div>
          </Show>
          <Show when={!siteJob() && effectiveJobId() && !retryReason() && resumeReason()}>
            <div class="text-[10px] text-[#8b949e]">
              恢复不可用: {resumeReason()}
            </div>
          </Show>
          <Show when={!effectiveJobId()}>
            <div class="text-[10px] text-[#8b949e]">
              当前任务还没有真正生成 `job_id`，通常说明仍处于 Todo 或人工审核阶段，所以暂时不能重试。
            </div>
          </Show>
          <Show when={actionError()}>
            <div class="rounded-2xl border border-[#5a1e23] bg-[#201317] p-3 text-[10px] text-[#ffb6b0] whitespace-pre-wrap break-words">
              最近一次操作失败: {actionError()}
            </div>
          </Show>

          <Show when={browserOpen()}>
            <div class="fixed inset-0 z-[110] flex items-center justify-center bg-black/60 p-4 backdrop-blur-sm" onClick={closeBrowser}
              onKeyDown={event => {
                if (event.key !== 'Escape' || event.defaultPrevented || event.isComposing) return;
                event.stopPropagation(); event.preventDefault();
                if (!event.repeat) closeBrowser();
              }}>
              <div
                class="h-[82vh] w-full max-w-6xl overflow-hidden rounded-[28px] border border-[#2a3136] bg-[#11171b] shadow-[0_28px_80px_rgba(0,0,0,0.46)]"
                onClick={(e) => e.stopPropagation()}
              >
                <div class="flex items-center justify-between border-b border-[#2a3136] bg-[#10161a] px-5 py-4">
                  <div class="truncate text-sm font-semibold text-[#e6edf3]">
                    {formatPath(browserDisplayPath() || browserRoot() || effectiveWorkspace().workdir)}
                  </div>
                  <button class={panelButtonClass} onClick={closeBrowser}>关闭</button>
                </div>
                <div class="h-[calc(82vh-56px)]">
                  <FileBrowser
                    workspaceId={browserMode() === 'workspace' ? effectiveWorkspace().workspace_id : undefined}
                    workdir={browserMode() === 'workspace' ? (browserRoot() || effectiveWorkspace().workdir) : undefined}
                    jobId={browserMode() === 'artifacts' ? effectiveJobId() : undefined}
                    artifactRoot={browserMode() === 'artifacts' ? (browserArtifactRoot() || artifactSource().root) : undefined}
                    initialPath={browserInitialPath() || undefined}
                    previewRequest={browserPreviewRequest()}
                  />
                </div>
              </div>
            </div>
          </Show>
        </div>
      </div>
    </Show>
  );
}
