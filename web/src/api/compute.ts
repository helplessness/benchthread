import type { Property } from './computeFiles';
import type { ResourceMark } from './resourceCatalog';
import { capabilities, siteName, siteOrigin, siteScope, siteUser } from '../siteSession';
import type { Entry, Station } from './space';

export type Location = Station & { instance: string };
export type Target = {
  catalog?: ResourceMark;
  target_id: string;
  target_version: string;
  contract_digest: string;
  label: string;
  tool: string;
  output: { contract: 'json' | 'artifact-bundle-v1' };
  files: { pointer: string; kind: string }[];
  context_revision?: string;
  input_schema: {
    required?: string[];
    properties?: Record<string, Property>;
    oneOf?: { required?: string[] }[];
    anyOf?: { required?: string[] }[];
  };
};
export type Job = {
  execution_id: string;
  request_id: string;
  request_digest: string;
  instance_id: string;
  source: 'site' | 'desktop' | 'integration';
  local_link?: { reference: string; later: boolean };
  submitted_via?: 'web' | 'desktop' | 'integration';
  acceptance: string;
  accepted_ms: number;
  attempt: number;
  revision: number;
  target_label: string;
  target_server?: string;
  target_tool?: string;
  target_id: string;
  execution_state: string;
  check_state: string;
  handoff_state: string;
  publication_state: string;
  allowed_actions: string[];
  stop_origin?: string;
  reason_code?: string;
  result_available?: boolean;
  artifact?: { ref: Entry['ref']; count: number };
  result?: Record<string, unknown>;
  time_limits: { total_deadline_ms?: number; queue_deadline_ms?: number };
  run_deadline_ms?: number;
};
export type Handoff = Pick<Job,
  'execution_id' | 'instance_id' | 'acceptance' | 'attempt' | 'revision' |
  'execution_state' | 'handoff_state' | 'check_state' | 'stop_origin' | 'time_limits' | 'run_deadline_ms'
> & ({ request_id: string } | { request_key: string });

const terminal = (job: Handoff) => ['succeeded', 'failed', 'cancelled'].includes(job.execution_state);
// The current machine alone knows whether another local step was requested.
// Server state or a remote model selection alone cannot make that assertion.
const hints = {
  none: '',
  unknown: '暂时无法确认，请按原号核实',
  uploading: '文件尚未传完，请保持电脑运行',
  verifying: '正在确认服务器接管',
  needs_local: '此步骤仍需要本机',
  independent: '本次云端计算可以在关机后继续',
  later: '本次计算可继续，本机步骤待重开',
} as const;

export function handoff(
  job: Handoff | undefined,
  local: {
    upload?: boolean;
    needsLocal?: boolean;
    later?: boolean;
    stale?: boolean;
    remoteModelOnly?: boolean;
  } = {},
  now = Date.now()
): keyof typeof hints {
  if (local.remoteModelOnly || (job && terminal(job))) return 'none';
  if (local.stale) return 'unknown';
  if (local.upload) return 'uploading';
  const valid = (deadline?: number) =>
    typeof deadline === 'number' && Number.isSafeInteger(deadline) && deadline > now;
  if (
    !job ||
    job.acceptance !== 'accepted' ||
    job.attempt !== 1 ||
    !Number.isSafeInteger(job.revision) ||
    job.revision < 1 ||
    !job.execution_id ||
    !job.instance_id ||
    ('request_id' in job ? !job.request_id : !/^sha256:[0-9a-f]{64}$/.test(job.request_key)) ||
    job.check_state !== 'known' ||
    job.stop_origin ||
    !['queued', 'dispatching', 'running'].includes(job.execution_state) ||
    !['verifying', 'needs_local', 'independent'].includes(job.handoff_state) ||
    !valid(job.time_limits?.total_deadline_ms) ||
    ((job.run_deadline_ms != null || job.execution_state === 'running') && !valid(job.run_deadline_ms)) ||
    (job.execution_state === 'queued' && !valid(job.time_limits.queue_deadline_ms))
  )
    return 'unknown';
  if (local.needsLocal || job.handoff_state === 'needs_local') return 'needs_local';
  if (job.handoff_state === 'verifying') return 'verifying';
  if (job.execution_state === 'queued') return 'unknown';
  return local.later ? 'later' : 'independent';
}

export const handoffText = (state: keyof typeof hints) => hints[state];

// This GET rechecks the current account, returns only the stored public
// result, and never contacts a provider. Do not parse a clipped list summary.
export async function readStationResult(id: string, revision: number, signal: AbortSignal) {
  const scope = siteScope();
  const instance = siteUser()?.instance_id;
  if (!scope || !instance || !/^exec-[0-9a-f]{32}$/.test(id) || !Number.isSafeInteger(revision) || revision < 1)
    throw Error('任务已变化');
  const response = await fetch('/api/v1/compute/jobs/' + id, {
    cache: 'no-store', redirect: 'error', credentials: 'same-origin', signal,
  });
  if ([403, 404].includes(response.status)) return null;
  if (!response.ok) throw Error('暂时无法读取任务');
  const job: Job = await response.json();
  signal.throwIfAborted();
  if (scope !== siteScope() || job.instance_id !== instance || job.execution_id !== id ||
      job.revision !== revision || job.execution_state !== 'succeeded' || job.check_state !== 'known' ||
      job.handoff_state !== 'finished' || job.artifact || job.result_available === false ||
      !job.result || typeof job.result !== 'object' || Array.isArray(job.result)) return null;
  return JSON.stringify(job.result, null, 2);
}

/** An execution with no session belongs to its account. Never borrow the open session's cursor. */
export async function cancelStationExecution(id: string, attempt: number, revision: number) {
  if (!/^exec-[a-f0-9]{32}$/.test(id)) throw Error('任务标识已变化，请刷新。');
  const response = await fetch('/api/v1/compute/jobs/' + id + '/actions', {
    method: 'POST', redirect: 'error', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action: 'cancel', attempt, expected_revision: revision, operation_id: crypto.randomUUID() }),
  });
  if (!response.ok) throw Error(response.status === 409 ? '任务状态已更新，请核对后再操作。' : '取消未确认，请核对原任务。');
}

export type PreExecutionReason = 'expired_before_send' | 'invalid_arguments';

export function preExecutionLabel(reason?: string) {
  if (reason === 'expired_before_send') return '排队超时，未执行';
  if (reason === 'invalid_arguments') return '参数未通过校验，未执行';
}

export function jobStatus(job: Job) {
  if (job.execution_state === 'succeeded')
    return job.publication_state === 'pending' ? '已算完，待发布' : '已完成';
  if (job.execution_state === 'cancelled') return job.stop_origin === 'deadline' ? '到期已停止' : '已取消';
  if (job.execution_state === 'failed' && job.check_state === 'known')
    return preExecutionLabel(job.reason_code) ?? '执行失败';
  if (job.stop_origin) return job.stop_origin === 'deadline' ? '到期待核实' : '取消待确认';
  if (job.check_state !== 'known') return '待核实';
  if (job.execution_state === 'dispatching' && job.handoff_state === 'verifying') return '正在交接';
  return (
    ({ queued: '排队中', dispatching: '已派发', running: '计算中' } as Record<string, string>)[
      job.execution_state
    ] || '待核实'
  );
}

export async function computeSites(desktop: boolean, signal: AbortSignal): Promise<Location[]> {
  if (desktop) {
    const res = await fetch('/api/desktop/compute', {
      method: 'POST',
      signal,
      cache: 'no-store',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: 'sites' }),
    });
    if (!res.ok) throw Error('无法读取已连接的站点');
    return (await res.json()).sites;
  }
  const user = siteUser();
  return capabilities()?.compute && user?.tenant_id
    ? [
        {
          site: 'current',
          binding: '',
          account: user.email,
          tenant: user.tenant_name || user.tenant_id,
          label: siteName() || location.hostname,
          origin: siteOrigin(),
          instance: user.instance_id!,
        },
      ]
    : [];
}

// Listed by the current site's account. This endpoint has no local MCP
// configuration and never receives a desktop workspace or a submit payload.
export async function siteTargets(signal: AbortSignal) {
  const [site] = await computeSites(false, signal);
  signal.throwIfAborted();
  if (!site) throw Error('站点连接已变化，请重新选择。');
  const response = await fetch('/api/v1/compute/targets', {signal, redirect: 'error', cache: 'no-store'});
  if ([408, 502, 503, 504].includes(response.status)) throw new DOMException('当前连接较慢，文件仍保留在本机', 'NetworkError');
  if (!response.ok) throw Error('无法获取本站可用的工具');
  const data = await response.json();
  signal.throwIfAborted();
  if (siteUser()?.instance_id !== site.instance || !Array.isArray(data.targets)) throw Error('站点连接已变化，请重新选择。');
  return data.targets as Target[];
}

export type DirectTool = {service: string; name: string; title: string; files: boolean};

export async function siteDirectTools(signal: AbortSignal): Promise<DirectTool[]> {
  const response = await fetch('/api/v1/workbench', {method:'POST', signal, cache:'no-store', redirect:'error',
    headers:{'Content-Type':'application/json'}, body:JSON.stringify({action:'direct_tools'})});
  if (!response.ok) throw Error('无法读取直连工具');
  const data = await response.json();
  signal.throwIfAborted();
  if (!Array.isArray(data.result) || data.instance_id !== siteUser()?.instance_id) throw Error('站点连接已变化');
  return data.result;
}
