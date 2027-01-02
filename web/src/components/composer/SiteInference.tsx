import { createEffect, createMemo, createSignal, For, onCleanup, onMount, Show, untrack } from 'solid-js';
import { cancelLogin, knownSite, loginAgain, type Connection } from '../../desktop-app/SiteConnections';
import { benchAccount, membership, openBenchAccount } from '../../desktop-app/benchThread';
import SiteImageSelection, { type Crop } from './SiteImageSelection';
import './SiteInference.css';
import type { ModelOption } from '../../api/catalog';
import { resourceSummary, type Quota, type ResourceMark } from '../../api/resourceCatalog';
import type { AttachedFile } from '../../stores/composer';
import { isImageAttachment } from './messagePayload';
import { Portal } from 'solid-js/web';
import { cloudWorkspace, namedSite, siteRequest } from '../../siteSession';
import { fileSession, stations, type Entry } from '../../api/space';

type Target = {
  catalog?: ResourceMark;
  ref: string; id: string; version: string; name: string; label: string; account: string; tenant: string;
  site: string; origin: string; recipient: string; official: boolean; tools: boolean; inputs: string[];
};
type Scope = { workspace_id: string; session_id: string };
type Choice = { selected: Target | null; epoch: string; local_model?: string };
type Group = { balance?: Quota; official?: boolean; site: string; label: string; origin: string; models: Target[]; error?: string };
type Catalog = Choice & { groups: Group[] };
type Context = { text: string; files: AttachedFile[]; message: string; request_id: string; allowReports: boolean; effort?: string };
type TextConsent = { key: string; reports: boolean };
type View = {
  approval: { rid: string; proof: string; full_access?: boolean }; target: Target;
  messages: { role: string; content: string; image?: string }[];
  history: Record<string, string>; history_count: number; template: string;
};
type Receipt = { request_id?: string; inference_id?: string; origin?: string; status: string; reason_code?: string; remote_status?: string; remote_error?: string };
const errors: Record<string, string> = {
  credential_expired: '授权已过期，请重新登录原站点。', authorization_revoked: '模型授权已变化，请重新选择。',
  state_lock_busy: '本机会话正忙，请稍后查看本次结果。不会自动重发。',
  upstream_unavailable: '站点无法连接模型服务，请稍后再试或联系站点管理员。',
  rate_limited: '站点或上游限额已用尽。没有切换模型，请稍后重试。',
  outcome_unknown: '推理中断，结果待核实。请勿重复发送。', cancelled: '本次推理已停止。',
  duplicate: '已有此请求的回执，请勿重复提交。', write_failed: '请检查本机文件和写入权限。',
  unavailable: '暂时无法连接所选站点。', context_stale: '会话、模型或文件已变化，请重新核对。',
  permission_denied: '所选资料不可外发，请移除后重试。', too_large: '内容过大，请缩小发送范围。',
  unsupported_input: '仅支持当前工作区中可见的小型文本文件和选区有效的 PNG。请核对文件与区域。',
};
const states: Record<string, string> = {
  reserved: '待核实', accepted: '已受理', dispatch: '正在推理', confirming: '等待本机确认', executing: '正在执行',
  completed: '已完成', executed: '本机已执行', refused: '本机已拒绝', failed: '失败', interrupted: '已中断',
  cancelled: '已停止', unknown: '结果待核实，请勿重复提交', not_found: '暂无推理回执',
};

// The remote receipt covers the inference only. Approval and writing are local.
export function receiptSummary(r: Receipt): string {
  if (r.remote_status === 'completed') {
    if (r.status === 'failed') return r.reason_code === 'write_failed'
      ? '站点已生成建议，本机写入失败。'
      : '站点已完成推理，本机未完成本轮操作。不会自动重发。';
    if (r.status === 'unknown') return '站点已完成推理，本机结果待核实。请勿重复提交。';
  }
  const local = states[r.status] || '待核实';
  return r.remote_status && r.remote_status !== r.status
    ? local + ' · 站点' + (states[r.remote_status] || '待核实')
    : local;
}

async function post<T>(name: string, data: object): Promise<T> {
  if (namedSite) {
    try { return await siteRequest<T>('auth/external/resources/inference/' + name, data); }
    catch (e) { throw Error(errors[e instanceof Error ? e.message : ''] || '无法核对本站模型，请刷新后重试。'); }
  }
  const res = await fetch('/api/desktop/inference/' + name, {
    method: 'POST', cache: 'no-store', signal: AbortSignal.timeout(63000),
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw Error(errors[body.detail] || '无法核对模型与外发范围。请保留草稿，刷新后重试。');
  }
  return res.json();
}

function groupName(t: Target) {
  const site = t.official ? '官方云端' : '自建 · ' + t.label + ' · ' + new URL(t.origin).host;
  return t.catalog ? site + ' · 账号授权 · ' + t.catalog.payer : site;
}

function option(t: Target): ModelOption {
  return { id: t.ref, model_id: t.id, provider_id: '',
    name: t.catalog?.label ?? t.name,
    provider_name: groupName(t), supports_images: t.inputs.includes('png') };
}

// Only the new text can vary. Re-check the locally assembled body and
// immutable receiver on every send. Reuse neither a proof nor a site token.
export function textConsentKey(context: Context, view: View, epoch: string): string | undefined {
  const [message] = view.messages;
  if (context.files.length || context.text !== context.message || !context.text ||
    view.history_count !== 0 || !/^[a-f0-9]{64}$/.test(view.template) ||
    view.messages.length !== 1 || message.role !== 'user' || message.content !== context.text ||
    message.image !== undefined || Object.keys(message).length !== 2) return;
  const { ref, site, origin, account, tenant, recipient, id, version } = view.target;
  return JSON.stringify([epoch, ref, site, origin, account, tenant, recipient, id, version,
    context.allowReports, view.template]);
}

function preview(scope: Scope, choice: Choice, context: Context, reports: boolean, history: string[],
    conversation: boolean, sources: boolean, crop?: Crop) {
  const files = context.files.map(file => ({ path: file.path, sha256: file.uploadSha256,
    crop: /\.png$/i.test(file.path || '') ? crop : undefined }));
  return post<View>('preview', { ...scope, epoch: choice.epoch, ref: choice.selected!.ref,
    message: context.message, request_id: context.request_id,
    selection: { files, text: context.text, reports, history, agent: true, conversation, sources,
      ...(context.effort && {reasoning_effort: context.effort}) } });
}

// Account sign-in and choosing a catalog model cover ordinary conversation
// only. Self-hosted sites keep their per-recipient consent and file checks.
export const managedModel = (target?: Target | null) => !!(target?.official && target.catalog);

export function siteAttachmentError(inputs: string[], files: AttachedFile[]) {
  const images = files.filter(isImageAttachment);
  if (images.length && !inputs.includes('png')) return '当前模型不支持图片。请移除图片或切换到支持图片的模型。';
  if (images.length > 1) return '一次只能发送一张图片的选区。';
  if (images.length && !/\.png$/i.test(images[0].path || '')) return '图片仅支持 PNG 格式，请重新选择。';
  if (files.length > 4) return '一次最多发送 4 个附件。';
}

// Side tabs have their own epoch and one-use approval. Never borrow the
// parent's proof, history, files, memory, report permission or provider.
export async function sideApproval(scope: Scope, text: string, request_id: string, expected: string, effort?: string) {
  const choice = await post<Choice>('choices', { ...scope, local_only: true });
  if ((choice.selected?.ref || choice.local_model || '') !== expected) {
    throw Error('旁支模型已变更，请核对后重新发送。');
  }
  if (!choice.selected) return { sideEpoch: choice.epoch, siteTurn: undefined };
  if (!managedModel(choice.selected)) throw Error('该站点暂不支持独立旁支。');
  const context = { text, message: text, files: [], request_id, allowReports: false, effort };
  const view = await preview(scope, choice, context, false, [], true, false);
  if (!directText(context, view, choice, !!view.approval.full_access)) {
    throw Error('旁支内容已变化，请核对后重新发送。');
  }
  return { sideEpoch: choice.epoch, siteTurn: view.approval };
}

export function directText(context: Context, view: View, choice: Choice, full: boolean, grant?: TextConsent) {
  if (!choice.selected || view.approval.full_access !== full) return false;
  const key = textConsentKey(context, view, choice.epoch);
  if (!key || key !== textConsentKey(context, { ...view, target: choice.selected }, choice.epoch)) return false;
  return grant ? key === grant.key : full || managedModel(choice.selected);
}

export function createSiteModels(scope: () => Scope | undefined, fullAccess: () => boolean = () => false,
    side = false) {
  const key = createMemo(() => JSON.stringify(scope()));
  const [data, setData] = createSignal<Catalog>();
  const [problem, setProblem] = createSignal('');
  // Ephemeral and per open composer. Never put a grant in the saved draft,
  // the database, local storage, or the cross-window connection record.
  const [consent, remember] = createSignal<TextConsent>();
  const [details, showDetails] = createSignal(false);
  const [catalogState, setCatalogState] = createSignal<'loading'|'ready'|'failed'>('loading');
  const loaded = () => catalogState() !== 'loading';
  const [askForText, setAskForText] = createSignal(false);
  const [readSources, setSources] = createSignal(false);
  const sources = () => !side && (managedModel(selected()) ? !!selected()?.tools : readSources());
  const [dialogue, setDialogue] = createSignal<boolean>();
  const conversation = () => dialogue() ?? managedModel(selected());
  const direct = () => managedModel(selected()) || !!consent() || (fullAccess() && !askForText());
  const [allowReports, changeReports] = createSignal(true);
  const [receipt, setReceipt] = createSignal<Receipt>();
  const [pending, setPending] = createSignal<Context>();
  const [catalogKey, setCatalogKey] = createSignal('');
  const active = () => catalogKey() === key() ? data() : undefined;
  const groups = () => active()?.groups ?? [];
  const selected = () => {
    const saved = active()?.selected;
    if (!saved?.catalog) return saved;
    return groups().flatMap(group => group.models).find(model => model.ref === saved.ref) || saved;
  };
  const options = createMemo(() => groups().flatMap(g => g.models.map(option)));
  const missing = () => !!selected() && !options().some(item => item.id === selected()?.ref);
  const blocked = () => !!scope() && (!active() || missing() || !!problem());
  // A model choice belongs to this composer and session. Never overwrite
  // the user's local or subscription preference with a remote-only level.
  const policy = () => !missing() && managedModel(selected()) ? selected()?.catalog?.reasoning : undefined;
  const [overrides, setOverrides] = createSignal(new Map<string, { epoch:string; value:string }>());
  const effort = () => {
    const options = policy(), saved = overrides().get(key());
    if (!options) return;
    return saved && saved.epoch === active()?.epoch && options.efforts.includes(saved.value)
      ? saved.value : options.default;
  };
  function chooseEffort(value: string) {
    const epoch = active()?.epoch;
    if (!epoch || !policy()?.efforts.includes(value) || blocked()) return;
    settle();
    setOverrides(previous => new Map(previous).set(key(), {epoch, value}));
  }
  let serial = 0, checking = 0;
  let complete: ((decision?: View['approval']) => void) | undefined;

  function settle(decision?: View['approval']) {
    ++checking;
    complete?.(decision);
    complete = undefined;
    setPending(undefined);
  }
  function resetConsent() {
    remember(undefined);
    showDetails(false);
    settle();
  }
  async function refresh() {
    const args = scope(), stamp = key(), token = ++serial;
    if (!args) return;
    try {
      // The restored tab can briefly precede workspace and account
      // hydration. Retry only the read-only catalog, never a model POST.
      const snapshot = await post<Catalog>('choices', { ...args, local_only: true }).catch(async error => {
        await new Promise(resolve => setTimeout(resolve, 450));
        if (key() !== stamp || serial !== token) throw error;
        return post<Catalog>('choices', { ...args, local_only: true });
      });
      if (key() !== stamp || serial !== token) return;
      // A slow or unreachable site must not block a known local selection.
      if (!active() || active()?.epoch !== snapshot.epoch) {
        resetConsent();
        setCatalogKey(stamp);
        setCatalogState('loading');
        setData(snapshot);
        setProblem('');
      }
      const result = await post<Catalog>('choices', args).catch(() => undefined);
      if (key() !== stamp || serial !== token) return;
      if (!result) {
        resetConsent();
        setData(snapshot);
        setCatalogState('failed');
        return;
      }
      if (result.epoch !== data()?.epoch || (result.selected && !result.groups.some(
        g => g.models.some(t => t.ref === result.selected?.ref)))) resetConsent();
      setData(result);
      setCatalogKey(stamp);
      setProblem('');
      setCatalogState('ready');
    } catch {
      if (key() === stamp && serial === token) {
        resetConsent();
        setCatalogState('failed');
        setProblem('无法确认此会话的模型。请刷新后再发送。');
      }
    }
  }
  async function select(ref: string, local_model?: string) {
    const stamp = key(), args = scope(), old = active();
    if (!old || !args) throw Error('工作区尚未就绪');
    ++serial;
    const choice = await post<Choice>('select', { ...args, epoch: old.epoch, ref, local_model });
    if (stamp !== key()) return false;
    ++serial;
    resetConsent();
    setCatalogState('ready');
    setData({ ...old, local_model: undefined, ...choice });
    setReceipt(undefined);
    setProblem('');
    return true;
  }
  let balanceTimer: number | undefined;
  async function refreshAfterReply() {
    const stamp = key(), epoch = active()?.epoch;
    if (!namedSite || !epoch || !managedModel(selected())) return;
    window.clearTimeout(balanceTimer);
    const update = async (retries: number) => {
      if (stamp !== key() || epoch !== active()?.epoch) return;
      await refresh();
      if (retries && stamp === key() && epoch === active()?.epoch && groups().some(group => group.official && group.balance?.settling)) {
        balanceTimer = window.setTimeout(() => void update(retries - 1), 1200);
      }
    };
    await update(3);
  }
  async function lookup(request_id = '') {
    const args = scope(), stamp = key(), epoch = active()?.epoch;
    if (!args) return;
    const current = () => key() === stamp && epoch === active()?.epoch;
    try {
      const result = await post<Receipt>('status', { ...args, request_id });
      if (current() && (!request_id || result.request_id === request_id)) {
        if (['authorization_revoked', 'credential_expired', 'context_stale'].includes(
            result.reason_code || result.remote_error || '')) resetConsent();
        setReceipt(result);
      }
    } catch {
      if (current()) setReceipt({ status: 'unknown' });
    }
  }
  async function confirm(context: Context) {
    const args = scope(), choice = active(), grant = consent();
    if (complete || !args || !choice?.selected || blocked()) return;
    context = { ...context, effort: effort() };
    setReceipt(undefined);
    if (direct() && !context.files.length && context.message === context.text) {
      // The editor can change during a local read. Another click, logout
      // or revocation must never complete an earlier pending request.
      const stamp = key(), token = ++checking;
      const reports = grant?.reports ?? (allowReports() && context.allowReports && choice.selected.tools);
      const view = await preview(args, choice, context, reports, [], conversation(), sources()).catch(() => undefined);
      if (token !== checking || grant !== consent() || key() !== stamp || active()?.epoch !== choice.epoch ||
          blocked() || selected()?.ref !== choice.selected.ref || context.effort !== effort()) return;
      if (direct() && view && directText(context, view, choice, fullAccess(), grant)) return view.approval;
      if (managedModel(choice.selected)) {
        setReceipt({status:'failed', reason_code:'context_stale'});
        return;
      }
      remember(undefined);
      setAskForText(true);
    }
    ++checking;
    return new Promise<View['approval'] | undefined>(resolve => {
      complete = resolve;
      showDetails(false);
      setPending(context);
    });
  }
  const epoch = createMemo(() => active()?.epoch);
  createEffect(() => {
    fullAccess();
    epoch();
    key();
    untrack(() => { setAskForText(false); setSources(false); changeReports(true); setDialogue(undefined); resetConsent(); });
  });
  // An exclusive-grant change can replace the recipient without changing the
  // session key. Block send and discard all transient permissions immediately.
  function invalidateSource(keepPreferences = false) {
    ++serial;
    if (!keepPreferences) setOverrides(new Map());
    resetConsent();
    setProblem('');
    setCatalogState('loading');
    setData(undefined);
    setReceipt(undefined);
  }
  createEffect(() => {
    key();
    // A tab change discards pending approvals, but preserves its intensity
    // for the same selection epoch while this composer remains mounted.
    untrack(() => { invalidateSource(true); void refresh(); });
  });
  onMount(() => {
    const listener = () => { resetConsent(); void refresh(); };
    window.addEventListener('tcode:site-connections', listener);
    window.addEventListener('tcode:benchthread-balance', refresh);
    onCleanup(() => {
      window.removeEventListener('tcode:site-connections', listener);
      window.removeEventListener('tcode:benchthread-balance', refresh);
      window.clearTimeout(balanceTimer);
      ++serial;
      settle();
    });
  });
  return { selected, missing, blocked, options, groups, confirm, pending, active, refresh, invalidateSource, refreshAfterReply, select, lookup,
    receipt, scope, settle, direct, fullAccess, details, showDetails, loaded, catalogState,
    conversation, sources, side, reasoning: { policy, effort, choose:chooseEffort },
    allowReports, setReports(value: boolean) {
      ++checking;
      setAskForText(true);
      remember(undefined);
      changeReports(value);
    },
    changeScope(keep: boolean, read: boolean) {
      ++checking;
      remember(undefined);
      setAskForText(true);
      setDialogue(keep);
      setSources(read);
    },
    stopDirect() { setAskForText(true); resetConsent(); },
    remember(value: TextConsent) { setAskForText(false); remember(value); },
    warning: () => problem() || '正在核对会话模型…' };
}

type Models = ReturnType<typeof createSiteModels>;

const displayModel = (target: Target) => target.catalog?.label || target.name;

export function deliveryText(target: Target, direct: boolean) {
  const model = displayModel(target);
  return (direct ? `本会话的纯文字消息将直接发送给 ${model}。`
    : `每条文字消息发送给 ${model} 前，都会请你确认。`)
    + '发送文件或图片前，需要单独确认。';
}

function ModelAccount(props: { target: Target }) {
  return <Show when={props.target.catalog}>{mark =>
    <span class="site-recipient">{props.target.official
      ? '使用' + mark().payer + '模型额度'
      : resourceSummary(mark(), 'model')}</span>}
  </Show>;
}

function ProcessingDetails(props: { target: Target }) {
  return <Show when={props.target.official} fallback={<>
    <div class="site-lookup"><bdi>{props.target.origin}</bdi> · 本站账号 <bdi>{props.target.account}</bdi></div>
    <div>站点声明的处理方 · {props.target.recipient}</div>
  </>}>
    <details><summary>数据处理详情</summary><div>模型服务由 <bdi>{props.target.recipient}</bdi> 提供。</div></details>
  </Show>;
}

export function siteNotice(label: string, status: Connection['status'] | undefined, group: Group | undefined,
    loaded: boolean, busy: boolean) {
  if (busy || status === 'authorizing') return { message: '请完成站点登录', action: '取消登录' };
  if (status === 'review') return { message: label + ' 的身份已变化', action: '管理连接' };
  if (status === 'reauth') return { message: label + ' 需要登录', action: '登录' };
  if (status === 'checking' || !loaded) return { message: '正在连接 ' + label, action: '' };
  if (status === 'offline') return { message: label + ' 暂时离线', action: '重试' };
  if (!status || group?.error === 'credential_expired') return { message: '请核对 ' + label + ' 的连接', action: '管理连接' };
  if (!group || group.error === 'unavailable') return { message: label + ' · 模型暂不可用', action: '重试' };
  if (group.error === 'authorization_revoked') return { message: label + ' · 未授权使用此模型', action: '刷新' };
  return group.models.length ? { message: '请重新选择模型', action: '选择模型' }
    : { message: label + ' 暂无可用模型', action: '刷新' };
}

type CloudState = {
  status: 'running' | 'approval' | 'writing' | 'completed' | 'cancelled' | 'refused' | 'failed' | 'unknown' | 'not_found';
  steps?: number; report?: {name: string; ref: Entry['ref']}; previous_report?: boolean;
};
const cloudProgress = {
  running:'云端正在处理', approval:'云端正在等待你的批准', writing:'正在保存云端报告',
  cancelled:'云端任务已停止', refused:'已拒绝写入云端文件', failed:'云端任务未完成',
  unknown:'结果待核对，请勿重复发送', completed:'', not_found:'',
};

function CloudProgress(props: { scope: Scope; running: boolean }) {
  const [state, update] = createSignal<CloudState>();
  const [error, warn] = createSignal('');
  const [busy, lock] = createSignal(false);
  createEffect(() => {
    const args = props.scope, running = props.running;
    let stopped = false, timer: number | undefined;
    const read = async () => {
      const current = await post<CloudState>('status', args).catch(() => undefined);
      if (stopped) return;
      if (current) update(current);
      if (running || current && ['running','approval','writing'].includes(current.status)) {
        timer = window.setTimeout(read, 2400);
      }
    };
    void read();
    onCleanup(() => { stopped = true; window.clearTimeout(timer); });
  });
  async function download(item: NonNullable<CloudState['report']>) {
    if (busy()) return;
    lock(true);
    warn('');
    const scope = props.scope;
    try {
      const [station] = await stations(scope.workspace_id, false);
      if (!station) throw Error();
      const client = fileSession(scope.workspace_id, station, false);
      try {
        await client.open();
        const file = await client.info(item.ref);
        if (file.manifest.files.length !== 1 || file.name !== item.name || props.scope.session_id !== scope.session_id)
          throw Error();
        await client.download(file, 0, () => {});
      } finally { client.close(); }
    } catch { warn('无法取回报告，请核对云端文件和访问权限。'); }
    finally { lock(false); }
  }
  return <Show when={state()}>{value => <>
    <Show when={cloudProgress[value().status]}>{note =>
      <p class="mb-2 text-sm text-base-content/75" role="status">{note()}{value().status === 'running' && (value().steps || 0) > 1 ? ' · 第 ' + value().steps + ' 步' : ''}</p>}
    </Show>
    <Show when={value().report}>{file =>
      <button type="button" class="btn btn-sm mb-2 max-w-full" disabled={busy()} onClick={() => void download(file())}>
        {busy() ? '正在取回' : value().previous_report ? '下载上次报告' : '下载报告'} <bdi>{file().name}</bdi>
      </button>}
    </Show>
    <Show when={error()}><p role="alert">{error()}</p></Show>
  </>}</Show>;
}

export function SitePanel(props: { models: Models; choose: () => void; running?: boolean }) {
  const m = props.models;
  const [inspect, setInspect] = createSignal(false);
  const [connecting, setConnecting] = createSignal<'login' | 'refresh'>();
  const [failure, setFailure] = createSignal('');
  createEffect(() => {
    m.active()?.epoch;
    if (m.pending() || !m.receipt() || !m.details()) setInspect(false);
  });
  createEffect(() => { m.selected()?.ref; setFailure(''); });
  const notice = () => {
    const t = m.selected();
    if (!t || !m.blocked()) return;
    if (t.official && (namedSite || benchAccount().configured)) {
      if (!m.loaded()) return { message: '正在核对官方模型', action: '' };
      if (!namedSite && !membership()) return { message: '请登录后重新选择官方模型', action: '登录 BenchThread' };
      return { message: '当前官方模型的权益或版本已变化，请重新选择', action: '选择模型' };
    }
    return siteNotice(t.label, knownSite(t.site, t.origin)?.status,
      m.groups().find(g => g.site === t.site && g.origin === t.origin), m.loaded(), connecting() === 'login');
  };
  async function recover() {
    const t = m.selected(), action = notice()?.action;
    if (!t || !action) return;
    if (action === '取消登录') {
      await cancelLogin(t.site).catch(() => setFailure('未能取消，请重试'));
      return;
    }
    if (connecting()) return;
    setFailure('');
    if (action === '登录 BenchThread') { openBenchAccount(); return; }
    if (action === '管理连接') { window.dispatchEvent(new Event('tcode:manage-sites')); return; }
    if (action === '选择模型') { props.choose(); return; }
    setConnecting(action === '登录' ? 'login' : 'refresh');
    try {
      if (action === '登录' && await loginAgain(t.site, t.origin)) return;
      await m.refresh();
    } catch (err) {
      if (m.selected()?.ref === t.ref && !(err instanceof Error && err.message.includes('取消')))
        setFailure(action === '登录' ? '登录未完成，请重试' : '连接未完成，请重试');
    } finally { setConnecting(undefined); }
  }
  const issue = () => {
    const r = m.receipt();
    if (!r || r.status === 'refused') return '';
    if (r.remote_status === 'completed' && (r.status === 'unknown' ||
        (r.status === 'failed' && r.reason_code === 'unavailable'))) return inspect() ? '' : receiptSummary(r);
    return errors[r.reason_code || r.remote_error || ''] || (r.status === 'unknown' ? states.unknown : '');
  };
  return <Show when={m.selected()}>{target => (
    <aside class="site-delivery" aria-label="当前推理接收方">
      <Show when={cloudWorkspace() && m.scope()?.session_id} keyed>{_id =>
        <CloudProgress scope={m.scope()!} running={!!props.running} />}
      </Show>
      <Show when={m.pending()} keyed fallback={<>
        <Show when={notice()} fallback={<>
          <Show when={issue()}>{reason => <p role="alert" class="break-words">{reason()}</p>}</Show>
          <Show when={m.details() && !managedModel(target())}>
            <Portal><dialog class="site-delivery site-model-details" aria-label="模型权限"
              ref={el => queueMicrotask(() => { if (el.isConnected) el.showModal(); })}
              onClose={() => m.showDetails(false)}>
              <div class="site-detail-row"><strong>模型权限</strong>
                <button type="button" class="site-link" onClick={() => m.showDetails(false)}>完成</button>
              </div>
              <div>{namedSite ? deliveryText(target(), m.direct()).split('。')[0] + '。' : deliveryText(target(), m.direct())}</div>
              <ModelAccount target={target()} />
              <ScopeSettings models={m} />
              <ProcessingDetails target={target()} />
              <div class="site-detail-row">
                <Show when={m.direct()}><button type="button" class="site-link" onClick={m.stopDirect}>改为逐条确认</button></Show>
                <button type="button" class="site-link" aria-expanded={inspect()} onClick={async () => {
                  if (inspect()) { setInspect(false); return; }
                  await m.lookup();
                  if (m.receipt() && !m.pending()) setInspect(true);
                }}>{inspect() ? '收起回执' : '上次回执'}</button>
              </div>
              <Show when={inspect() && m.receipt()}>{r => <div class="site-lookup" role="status">
                {receiptSummary(r())}
                <Show when={r().inference_id}>{id =>
                  <details><summary>查看回执编号</summary><code>{id()}</code></details>
                }</Show>
              </div>}</Show>
            </dialog></Portal>
          </Show>
        </>}>{state => (
          <div class="site-model-notice" role="status">
            <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor"
              stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
              <path d="M6 18a5 5 0 1 1 .5-10A7 7 0 0 1 20 10a4 4 0 0 1-1 8"/>
              <path d="M12 12v4m0 3h.01"/>
            </svg>
            <span>{failure() || state().message}</span>
            <Show when={state().action}>
              <button type="button" disabled={connecting() === 'refresh'} onClick={() => void recover()}>{state().action}</button>
            </Show>
          </div>
        )}</Show>
      </>}>{context => <SiteReview context={context} models={m} />}</Show>
    </aside>
  )}</Show>;
}

function ScopeSettings(props: { models: Models; changed?: () => void; busy?: boolean }) {
  const m = props.models;
  function update(dialogue: boolean, read: boolean) {
    m.changeScope(dialogue, read);
    props.changed?.();
  }
  return <div class="grid gap-1">
    <label class="flex items-center gap-2"><input type="checkbox" checked={m.conversation()} disabled={props.busy}
      onChange={e => update(e.currentTarget.checked, m.sources())} />
      继续当前对话，带上与该模型最近的 6 轮问答</label>
    <Show when={m.selected()?.tools}>
      <label class="flex items-center gap-2"><input type="checkbox" checked={m.sources()} disabled={props.busy}
        onChange={e => update(m.conversation(), e.currentTarget.checked)} />
        允许按需查询记忆和知识库，将相关结果发给当前模型</label>
      <Show when={!namedSite}>
        <label class="flex items-center gap-2"><input type="checkbox" checked={m.allowReports()}
          onChange={e => m.setReports(e.currentTarget.checked)} />
          {m.fullAccess() ? '允许在本机新建报告，不覆盖已有文件' : '允许模型建议生成报告，写入前单独确认'}</label>
      </Show>
    </Show>
  </div>;
}

export function SiteReview(props: { context: Context; models: Models }) {
  const m = props.models, context = props.context, choice = m.active()!, target = choice.selected!;
  const scope = m.scope()!;
  const [view, setView] = createSignal<View>();
  const hasFiles = context.files.length > 0;
  const [history, setHistory] = createSignal<string[]>([]);
  const reports = () => m.allowReports() && context.allowReports && target.tools;
  const [crop, setCrop] = createSignal<Crop>({ x: 0, y: 0, width: 0, height: 0 });
  const [error, setError] = createSignal('');
  const [busy, setBusy] = createSignal(false);
  const picture = context.files.find(file => /\.png$/i.test(file.path || ''));
  const [rendered, setRendered] = createSignal('');
  const image = () => view()?.messages.find(part => part.image)?.image;
  const ready = () => !!view() && !busy() && !error() && (!picture || !!image() && rendered() === image());
  let revision = 0;
  async function update() {
    const token = ++revision;
    setBusy(true);
    setError('');
    try {
      const result = await preview(scope, choice, context, reports(), history(), m.conversation(), m.sources(), crop());
      if (token === revision && result.target.ref === target.ref) setView(result);
    } catch (e) {
      if (token === revision) setError(e instanceof Error ? e.message : '核对失败，请重试。');
    } finally {
      if (token === revision) setBusy(false);
    }
  }
  onMount(() => {
    if (!picture) void update();
    const escape = (e: KeyboardEvent) => { if (e.key === 'Escape') m.settle(); };
    window.addEventListener('keydown', escape);
    onCleanup(() => { revision++; window.removeEventListener('keydown', escape); });
  });

  const grantKey = () => !history().length && view() ? textConsentKey(context, view()!, choice.epoch) : undefined;
  function send(direct = false) {
    const current = view(), key = grantKey();
    if (!current || !ready() || (direct && !key) || m.pending() !== context || choice.epoch !== m.active()?.epoch ||
        m.selected()?.ref !== target.ref || m.blocked()) return;
    if (direct && key) m.remember({ key, reports: reports() });
    m.settle(current.approval);
  }

  const fileNames = context.files.map(f => f.name).join('、');
  const approval = <>
    <button class="btn btn-sm site-cancel" type="button" title="取消并保留草稿" aria-label="取消并保留草稿" onClick={() => m.settle()}>取消</button>
    <Show when={grantKey()}>
      <button class="btn btn-sm" type="button" disabled={!ready()} onClick={() => send()}>仅此一次</button>
    </Show>
    <button class="btn btn-sm btn-primary" type="button" disabled={!ready()} onClick={() => send(!!grantKey())}
      title={grantKey() ? deliveryText(target, true) : undefined}>
      {picture && context.files.length === 1 ? '发送消息和选区' : hasFiles ? '发送消息和附件' : grantKey() ? '本会话允许' : '仅发送本轮'}
    </button>
  </>;
  const progress = <>
    <Show when={busy()}><p role="status">正在本机核对内容…</p></Show>
    <Show when={error()}><p role="alert">{error()}</p></Show>
  </>;
  const earlier = <Show when={!m.conversation() && Object.keys(view()?.history || {}).length}>
      <details class="site-history site-detail-content">
        <summary>另选之前的消息{history().length ? '（已选 ' + history().length + ' 条）' : ''}</summary>
        <For each={Object.entries(view()?.history || {})}>{([id, text]) =>
          <label class="mt-2 flex items-start gap-2 break-all">
            <input type="checkbox" disabled={busy()} checked={history().includes(id)} onChange={e => {
              setHistory(e.currentTarget.checked ? [...history(), id] : history().filter(key => key !== id));
              void update();
            }}/><span class="whitespace-pre-wrap" textContent={text} />
          </label>}</For>
      </details>
    </Show>;

  return <section class="site-review-inline" aria-label="确认接收方与发送内容" data-site-review={hasFiles ? 'files' : 'text'}>
    <div class="site-review-summary">
      <div class="site-route">
        <strong>发给 {target.official ? '' : target.label + ' · '}{displayModel(target)}</strong>
        <Show when={!target.official}><span>{new URL(target.origin).host}</span></Show>
      </div>
      <Show when={!target.official}><span class="site-recipient">站点声明的处理方 · {target.recipient}</span></Show>
      <ModelAccount target={m.selected() || target} />
    </div>
    <div class="site-scope">
      <Show when={hasFiles}>
        <span class="site-file" title={fileNames}>
          {picture ? (context.files.length > 1 ? '图片选区和 ' + (context.files.length - 1) + ' 个文本全文' : picture.name + ' · 仅选区')
            : context.files[0].name + (context.files.length > 1 ? ' 等 ' + context.files.length + ' 个文件' : '') + ' 全文'}
        </span>
      </Show>
      <span>{m.side ? '仅本旁支的对话' : m.conversation() ? '含最近对话' : '仅本轮'}{history().length ? ' · 另选 ' + history().length + ' 条消息' : ''}
        {m.sources() ? ' · 按需发送记忆和知识库查询结果' : ''}
        {reports() ? (view()?.approval.full_access ? ' · 可新建报告' : ' · 写报告前确认') : ''}</span>
    </div>
    <footer>{approval}</footer>
    <Show when={picture}>{source => (
      <div class="site-crop-row">
        <SiteImageSelection path={source().path!} workspace={scope.workspace_id}
          sideSessionId={m.side ? scope.session_id : undefined} box={crop()} busy={busy()}
          change={value => { ++revision; setBusy(false); setError(''); setView(undefined); setRendered(''); setCrop(value); }}
          image={image()} preview={() => void update()} rendered={setRendered}/>
      </div>
    )}</Show>
    {earlier}
    {progress}
  </section>;
}
