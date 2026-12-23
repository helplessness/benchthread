import { fileForm, resolveField, type Property } from './computeFiles';
import { capabilities, siteName, siteOrigin, siteUser } from '../siteSession';
import type { Entry, Receipt, Station } from './space';

export type Location = Station & { instance: string };
export type Target = {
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
  result?: { sum?: number };
  time_limits: { total_deadline_ms?: number; queue_deadline_ms?: number };
  run_deadline_ms?: number;
};
export type Pending = Pick<Job, 'request_id' | 'target_id' | 'request_digest'>;
type Page = { jobs: Job[]; pending?: Pending[]; next: number | null };

const messages: Record<string, string> = {
  access_denied: '当前账号无权进行这项操作',
  authentication_required: '请登录原站点账号，再找回任务',
  resource_unavailable: '暂无可见记录，请核对站点和账号',
  capacity_exceeded: '站点队列或空间已满，请稍后再试',
  protection_pending: '站点正在核对提交记录，稍后再查即可',
  maintenance_restricted: '站点维护中，请稍后再查',
  temporarily_unavailable: '站点暂时不可用，请稍后查询',
  invalid_contract: '工具配置已变化，请重新选择',
  size_limit: '提交的内容过大，请减少后重试',
  forbidden: '当前账号没有此计算权限',
  unsupported_capability: '此工具不支持该操作',
  queue_full: '站点队列已满，稍后再试',
  version_conflict: '任务状态已变化，请刷新后再确认',
  idempotency_conflict: '请求内容有变化，请核对原任务',
  contract_changed: '站点工具已更新，请重新选择',
  input_changed: '文件版本已变更，请重新选择',
  file_unavailable: '站点文件不可用，请重新选择',
  file_access_denied: '此账号没有站点文件使用权限',
  not_found: '原站点暂无可见记录，请核对账号和站点',
  invalid_request: '请核对计算参数',
  insufficient_storage: '站点空间不足，暂时无法接收新任务',
  site_unavailable: '站点暂时无法处理新任务',
};
export class JobError extends Error {
  constructor(
    public readonly status: number,
    code: string,
    public readonly preflightRefused = false
  ) {
    super(
      preflightRefused
        ? '计算服务暂时无法连接，这次未受理。请稍后再试。'
        : messages[code] || (status === 403 ? '此账号无权执行该操作' : '暂时无法确认，请刷新后核对')
    );
  }
}

export const terminal = (job: Job) => ['succeeded', 'failed', 'cancelled'].includes(job.execution_state);
// Select a compact editor by the published contract, never a server or tool name.
function integersField(item: Target) {
  const fields = item.input_schema?.required;
  if (!Array.isArray(fields) || fields.length !== 1) return;
  const field = fields[0],
    prop = item.input_schema.properties?.[field];
  if (prop?.type === 'array' && prop.items?.type === 'integer') return field;
}

export function supportedForm(item: Target) {
  if (!Array.isArray(item.files) || item.context_revision) return false;
  if (!['json', 'artifact-bundle-v1'].includes(item.output?.contract)) return false;
  return item.files.length ? fileForm(item).length > 0 : !!integersField(item);
}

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
  job: Job | undefined,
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
    !job.request_id ||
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

export function jobStatus(job: Job) {
  if (job.execution_state === 'succeeded')
    return job.publication_state === 'pending' ? '已算完，待发布' : '已完成';
  if (job.execution_state === 'cancelled') return job.stop_origin === 'deadline' ? '到期已停止' : '已取消';
  if (job.execution_state === 'failed')
    return job.reason_code === 'expired_before_send' ? '排队超时，未执行' : '执行失败';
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
    if (!res.ok) throw new JobError(res.status, '');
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
  const client = computeClient(site, false, '', '');
  signal.addEventListener('abort', client.close, { once: true });
  try { return await client.targets(); }
  finally { signal.removeEventListener('abort', client.close); client.close(); }
}

export function computeClient(station: Location, desktop: boolean, workspace: string, session: string) {
  const channel = new AbortController();
  const { signal } = channel;
  const target = { site: station.site, binding: station.binding };
  async function call<T>(
    action: string,
    path: string,
    fields: Record<string, unknown> = {},
    data?: object
  ): Promise<T> {
    const content = desktop ? { action, target, workspace_id: workspace, ...fields } : data;
    const headers: Record<string, string> = {};
    if (!desktop && session && action === 'submit') headers['X-TCode-Session'] = session;
    if (content) headers['Content-Type'] = 'application/json';
    const res = await fetch(desktop ? '/api/desktop/compute' : '/api/v1/compute/' + path, {
      method: content ? 'POST' : 'GET',
      signal,
      redirect: 'error',
      cache: 'no-store',
      headers,
      body: content ? JSON.stringify(content) : undefined,
    });
    const raw = await res.json();
    if (signal.aborted) throw new JobError(409, '');
    const status = desktop && res.ok ? raw.status : res.status;
    if (![200, 201].includes(status)) {
      const reason = desktop ? raw.reason : raw.reason_code;
      const preflight =
        action === 'submit' &&
        status === 503 &&
        reason === 'temporarily_unavailable' &&
        raw.acceptance === 'rejected' &&
        typeof raw.request_id === 'string' &&
        raw.request_id === (data as { request_id?: string })?.request_id;
      throw new JobError(status, reason, preflight);
    }
    return desktop ? raw.value : raw;
  }
  function verify(job: Job) {
    if (
      job.instance_id !== station.instance ||
      job.acceptance !== 'accepted' ||
      !job.execution_id ||
      !job.request_id ||
      !job.request_digest ||
      !Array.isArray(job.allowed_actions) ||
      job.attempt !== 1 ||
      !Number.isSafeInteger(job.revision) ||
      job.revision < 1 ||
      !Number.isSafeInteger(job.accepted_ms) ||
      job.accepted_ms < 0 ||
      job.accepted_ms > 8.64e15
    )
      throw new JobError(409, '');
    return job;
  }
  return {
    signal,
    close: () => channel.abort(),
    targets: async () => (await call<{ targets: Target[] }>('targets', 'targets')).targets,
    list: async (after = 0) => {
      const page = await call<Page>('jobs', 'jobs?after=' + after + '&limit=10', { after });
      page.jobs.forEach(verify);
      return page;
    },
    request: async (key: string, reconcile = false) => {
      const job = verify(
        await call<Job>(reconcile ? 'reconcile' : 'request', 'requests/' + encodeURIComponent(key), { key })
      );
      if (job.request_id !== key) throw new JobError(409, '');
      return job;
    },
    submit: async (task: { request_id: string }, local?: {instruction: string; follow_up: boolean}) => {
      if (local) throw new JobError(403, "forbidden");
      const receipt = await call<Job>('submit', 'jobs', { task, session_id: session }, task);
      // A malformed "success" is not proof that the site refused to execute.
      try {
        const job = verify(receipt);
        if (job.request_id === task.request_id) return job;
      } catch {
        // No second POST. Reconcile the original request.
      }
      throw new JobError(202, 'protection_pending');
    },
    cancel: async (job: Job) => {
      const decision = {
        attempt: job.attempt,
        expected_revision: job.revision,
        action: 'cancel',
        operation_id: 'cancel-' + job.attempt + '-' + job.revision,
      };
      const key = job.execution_id;
      return call('cancel', 'jobs/' + encodeURIComponent(key) + '/actions', { key, decision }, decision);
    },
  };
}

export function numbers(text: string) {
  const pieces = text.trim().split(/[\s,，]+/);
  if (pieces.length > 100 || !pieces.every((s) => /^-?\d+$/.test(s) && Math.abs(Number(s)) <= 1000000))
    throw Error('请输入 1 至 100 个整数，每个数的绝对值不超过 100 万');
  return pieces.map(Number);
}

// Only SDK manifests (text keys, strings and safe integer sizes). Sort keys in UTF-16 order.
function manifestJSON(item: unknown): string {
  if (Array.isArray(item)) return '[' + item.map(manifestJSON).join(',') + ']';
  if (item && typeof item === 'object')
    return (
      '{' +
      Object.keys(item)
        .sort()
        .map((key) => JSON.stringify(key) + ':' + manifestJSON((item as Record<string, unknown>)[key]))
        .join(',') +
      '}'
    );
  return JSON.stringify(item);
}

export async function parameters(target: Target, text: string, selected: Record<string, Receipt[]> = {}) {
  if (!supportedForm(target)) throw Error('当前页面暂不支持此工具的参数');
  if (!target.files.length) return { parameters: { [integersField(target)!]: numbers(text) }, inputs: [] };
  const fields = fileForm(target);
  const inputs = [];
  let origin: string | undefined;
  const parameters: Record<string, unknown> = {};
  if (Object.keys(selected).some((key) => !fields.some((f) => f.pointer === key)))
    throw Error('文件选项已变化，请重新选择');
  for (const field of fields) {
    const entries = selected[field.pointer] ?? [];
    if (!entries.length && field.optional) continue;
    if (!entries.length) throw Error('请选择已上传到该站点的文件');
    const use = resolveField(field, entries);
    const values = [];
    for (const { ref, size, manifest } of entries) {
      const scope = JSON.stringify([ref.service_id, ref.space_id]);
      if (!ref.service_id || !ref.space_id || (origin && origin !== scope))
        throw Error('请选择同一站点、同一账号下的文件');
      origin = scope;
      const single = ref.kind === 'artifact';
      const id = single ? 'artifact_id' : 'bundle_id';
      const hash = single
        ? manifest.files[0].sha256
        : Array.from(
            new Uint8Array(
              await crypto.subtle.digest('SHA-256', new TextEncoder().encode(manifestJSON(manifest)))
            ),
            (b) => b.toString(16).padStart(2, '0')
          ).join('');
      const pointer = use.multiple ? use.pointer + '/' + values.length : use.pointer;
      values.push({ kind: ref.kind, [id]: ref[id] });
      inputs.push({ pointer, ref, size, sha256: 'sha256:' + hash });
      if (inputs.length > 64) throw Error('一次最多选择 64 个文件或目录');
    }
    parameters[use.pointer.slice(1)] = use.multiple ? values : values[0];
  }
  if (!inputs.length) throw Error('请至少选择一个站点文件');
  return { parameters, inputs };
}
