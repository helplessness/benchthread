import { createEffect, createMemo, createSignal, For, onCleanup, onMount, Show, untrack } from 'solid-js';
import { cancelLogin, knownSite, loginAgain, type Connection } from '../../desktop-app/SiteConnections';
import SiteImageSelection, { type Crop } from './SiteImageSelection';
import './SiteInference.css';
import type { ModelOption } from '../../api/catalog';
import type { AttachedFile } from '../../stores/composer';

type Target = {
  ref: string; id: string; version: string; name: string; label: string; account: string; tenant: string;
  site: string; origin: string; recipient: string; official: boolean; tools: boolean; inputs: string[];
};
type Scope = { workspace_id: string; session_id: string };
type Choice = { selected: Target | null; epoch: string };
type Group = { site: string; label: string; origin: string; models: Target[]; error?: string };
type Catalog = Choice & { groups: Group[] };
type Context = { text: string; files: AttachedFile[]; message: string; request_id: string; allowReports: boolean };
type TextConsent = { key: string; reports: boolean };
type View = {
  approval: { rid: string; proof: string; full_access?: boolean }; target: Target;
  messages: { role: string; content: string; image?: string }[];
  history: Record<string, string>; tools: { name: string; description: string }[];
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
  return (t.official ? '官方云端' : '自建 · ' + t.label) + ' · ' + new URL(t.origin).host;
}

function option(t: Target): ModelOption {
  return { id: t.ref, model_id: t.id, provider_id: '', name: t.name,
    provider_name: groupName(t), supports_images: t.inputs.includes('png') };
}

// Only the new text can vary. Re-check the locally assembled body and
// immutable receiver on every send. Reuse neither a proof nor a site token.
export function textConsentKey(context: Context, view: View, epoch: string): string | undefined {
  const [system, message] = view.messages;
  if (context.files.length || context.text !== context.message || !context.text ||
    view.messages.length !== 2 || system.role !== 'system' || system.image !== undefined ||
    Object.keys(system).length !== 2 || message.role !== 'user' || message.content !== context.text ||
    message.image !== undefined || Object.keys(message).length !== 2) return;
  const { ref, site, origin, account, tenant, recipient, id, version } = view.target;
  return JSON.stringify([epoch, ref, site, origin, account, tenant, recipient, id, version,
    context.allowReports, system.content, view.tools]);
}

function preview(scope: Scope, choice: Choice, context: Context, reports: boolean, history: string[], crop?: Crop) {
  const files = context.files.map(file => ({ path: file.path,
    crop: /\.png$/i.test(file.path || '') ? crop : undefined }));
  return post<View>('preview', { ...scope, epoch: choice.epoch, ref: choice.selected!.ref,
    message: context.message, request_id: context.request_id, selection: { files, text: context.text, reports, history } });
}

// Full local access does not extend to files, history or a newly introduced
// recipient. Bind ordinary Enter-to-send to the visible, verified model.
export function directText(context: Context, view: View, choice: Choice, full: boolean, grant?: TextConsent) {
  if (!choice.selected || view.approval.full_access !== full) return false;
  const key = textConsentKey(context, view, choice.epoch);
  if (!key || key !== textConsentKey(context, { ...view, target: choice.selected }, choice.epoch)) return false;
  return grant ? key === grant.key : full;
}

export function createSiteModels(scope: () => Scope | undefined, fullAccess: () => boolean = () => false) {
  const key = createMemo(() => JSON.stringify(scope()));
  const [data, setData] = createSignal<Catalog>();
  const [problem, setProblem] = createSignal('');
  // Ephemeral and per open composer. Never put a grant in the saved draft,
  // the database, local storage, or the cross-window connection record.
  const [consent, remember] = createSignal<TextConsent>();
  const [details, showDetails] = createSignal(false);
  const [loaded, setLoaded] = createSignal(false);
  const [askForText, setAskForText] = createSignal(false);
  const direct = () => !!consent() || (fullAccess() && !askForText());
  const [receipt, setReceipt] = createSignal<Receipt>();
  const [pending, setPending] = createSignal<Context>();
  const [catalogKey, setCatalogKey] = createSignal('');
  const active = () => catalogKey() === key() ? data() : undefined;
  const selected = () => active()?.selected;
  const groups = () => active()?.groups ?? [];
  const options = createMemo(() => groups().flatMap(g => g.models.map(option)));
  const missing = () => !!selected() && !options().some(item => item.id === selected()?.ref);
  const blocked = () => !!scope() && (!active() || missing() || !!problem());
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
        setLoaded(false);
        setData(snapshot);
        setProblem('');
      }
      const result = await post<Catalog>('choices', args).catch(() => undefined);
      if (key() !== stamp || serial !== token) return;
      setLoaded(true);
      if (!result) {
        resetConsent();
        setData(snapshot);
        return;
      }
      if (result.epoch !== data()?.epoch || (result.selected && !result.groups.some(
        g => g.models.some(t => t.ref === result.selected?.ref)))) resetConsent();
      setData(result);
      setCatalogKey(stamp);
      setProblem('');
    } catch {
      if (key() === stamp && serial === token) {
        resetConsent();
        setProblem('无法确认此会话的模型。请刷新后再发送。');
      }
    }
  }
  async function select(ref: string) {
    const stamp = key(), args = scope(), old = active();
    if (!old || !args) throw Error('工作区尚未就绪');
    ++serial;
    const choice = await post<Choice>('select', { ...args, epoch: old.epoch, ref });
    if (stamp !== key()) return false;
    ++serial;
    resetConsent();
    setLoaded(true);
    setData({ ...old, ...choice });
    setReceipt(undefined);
    setProblem('');
    return true;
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
    setReceipt(undefined);
    if (direct() && !context.files.length && context.message === context.text) {
      // The editor can change during a local read. Another click, logout
      // or revocation must never complete an earlier pending request.
      const stamp = key(), token = ++checking;
      const reports = grant?.reports ?? (context.allowReports && choice.selected.tools);
      const view = await preview(args, choice, context, reports, []).catch(() => undefined);
      if (token !== checking || grant !== consent() || key() !== stamp || active()?.epoch !== choice.epoch ||
          blocked() || selected()?.ref !== choice.selected.ref) return;
      if (direct() && view && directText(context, view, choice, fullAccess(), grant)) return view.approval;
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
  createEffect(() => {
    fullAccess();
    key();
    untrack(() => { setAskForText(false); resetConsent(); });
  });
  createEffect(() => {
    key();
    untrack(() => {
      resetConsent();
      setProblem('');
      setLoaded(false);
      setData(undefined);
      setReceipt(undefined);
      void refresh();
    });
  });
  onMount(() => {
    const listener = () => { resetConsent(); void refresh(); };
    window.addEventListener('tcode:site-connections', listener);
    onCleanup(() => {
      window.removeEventListener('tcode:site-connections', listener);
      ++serial;
      settle();
    });
  });
  return { selected, missing, blocked, options, groups, confirm, pending, active, refresh, select, lookup,
    receipt, scope, settle, direct, fullAccess, details, showDetails, loaded,
    stopDirect() { setAskForText(true); resetConsent(); },
    remember(value: TextConsent) { setAskForText(false); remember(value); },
    warning: () => problem() || '正在核对会话模型…' };
}

type Models = ReturnType<typeof createSiteModels>;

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

export function SitePanel(props: { models: Models; choose: () => void }) {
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
      <Show when={m.pending()} keyed fallback={<>
        <Show when={notice()} fallback={<>
          <Show when={issue()}>{reason => <p role="alert" class="break-words">{reason()}</p>}</Show>
          <Show when={m.details()}>
            <div class="site-model-details">
              <div class="site-detail-row"><strong>{target().label} · {target().name}</strong>
                <button type="button" class="site-link" onClick={() => m.showDetails(false)}>收起</button>
              </div>
              <div class="site-lookup"><bdi>{target().origin}</bdi> · <bdi>{target().account}</bdi> / {target().tenant}</div>
              <div>处理方（站点声明） · {target().recipient}</div>
              <div class="site-detail-row">
                <span>{m.direct() ? '本会话文字直接发送' : '发送前逐条确认'}，附件需单独确认。</span>
                <Show when={m.direct()}><button type="button" class="site-link" onClick={m.stopDirect}>改为逐条确认</button></Show>
                <button type="button" class="site-link" aria-expanded={inspect()} onClick={async () => {
                  if (inspect()) { setInspect(false); return; }
                  await m.lookup();
                  if (m.receipt() && !m.pending()) setInspect(true);
                }}>{inspect() ? '收起回执' : '上次回执'}</button>
              </div>
              <Show when={inspect() && m.receipt()}>{r => <div class="site-lookup" role="status">
                {receiptSummary(r())}<Show when={r().inference_id}> · {r().inference_id}</Show>
              </div>}</Show>
            </div>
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
      </>}>{context => <Review context={context} models={m} />}</Show>
    </aside>
  )}</Show>;
}

function Review(props: { context: Context; models: Models }) {
  const m = props.models, context = props.context, choice = m.active()!, target = choice.selected!;
  const scope = m.scope()!;
  const [view, setView] = createSignal<View>();
  const hasFiles = context.files.length > 0;
  const [expanded, setExpanded] = createSignal(false);
  const [history, setHistory] = createSignal<string[]>([]);
  const [reports, setReports] = createSignal(context.allowReports && target.tools);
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
      const result = await preview(scope, choice, context, reports(), history(), crop());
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

  const reportOption = () => <Show when={target.tools && context.allowReports}>
    <label class="flex cursor-pointer items-center gap-2">
      <input type="checkbox" checked={reports()} disabled={busy() || !view()}
        onChange={e => { setReports(e.currentTarget.checked); void update(); }}/>
      {view()?.approval.full_access ? '允许在本机新建报告，不覆盖已有文件' : '允许建议新建报告，写入前单独批准'}
    </label>
  </Show>;
  const fileNames = context.files.map(f => f.name).join('、');
  const approval = <>
    <button class="btn btn-sm site-cancel" type="button" title="取消并保留草稿" aria-label="取消并保留草稿" onClick={() => m.settle()}>取消</button>
    <Show when={grantKey()}>
      <button class="btn btn-sm" type="button" disabled={!ready()} onClick={() => send()}>仅此一次</button>
    </Show>
    <button class="btn btn-sm btn-primary" type="button" disabled={!ready()} onClick={() => send(!!grantKey())}
      title={grantKey() ? '本会话后续纯文字直接发送，附件始终单独确认' : undefined}>
      {picture && context.files.length === 1 ? '发送消息和选区' : hasFiles ? '发送消息和附件' : grantKey() ? '本会话文字直发' : '仅发送本轮'}
    </button>
  </>;
  const progress = <>
    <Show when={busy()}><p role="status">正在本机核对内容…</p></Show>
    <Show when={error()}><p role="alert">{error()}</p></Show>
  </>;
  const previewDetails = <>
    <For each={view()?.messages.slice(1) ?? []}>{part =>
      <div class="site-message">
        <pre class="whitespace-pre-wrap break-all font-sans">{part.content}</pre>
        <Show when={part.image}><img class="mt-2 max-w-full" alt="即将发送的选区" src={'data:image/png;base64,' + part.image}/></Show>
      </div>}</For>
    <p class="break-all">{target.origin} · {target.account} / {target.tenant}</p>
    <p>会话保存在本机。不会附带记忆、知识库、工具结果或实时屏幕。</p>
    <Show when={Object.keys(view()?.history || {}).length}>
      <details class="site-history">
        <summary>可选历史（已选 {history().length}）</summary>
        <For each={Object.entries(view()?.history || {})}>{([id, text]) =>
          <label class="mt-2 flex items-start gap-2 break-all">
            <input type="checkbox" disabled={busy()} checked={history().includes(id)} onChange={e => {
              setHistory(e.currentTarget.checked ? [...history(), id] : history().filter(key => key !== id));
              void update();
            }}/>{text}
          </label>}</For>
      </details>
    </Show>
    {reportOption()}
    <Show when={view()}>{current => <>
      <details>
        <summary>系统指令与工具说明</summary>
        <p class="mt-2 whitespace-pre-wrap">{current().messages[0]?.content}</p>
        <Show when={current().tools.length}><pre class="whitespace-pre-wrap break-all">{JSON.stringify(current().tools, null, 2)}</pre></Show>
      </details>
    </>}</Show>
  </>;

  return <section class="site-review-inline" aria-label="确认接收方与发送内容" data-site-review={hasFiles ? 'files' : 'text'}>
    <div class="site-review-summary">
      <div class="site-route">
        <strong>发给 {target.label} · {target.name}</strong>
        <span>{new URL(target.origin).host}</span>
      </div>
      <span class="site-recipient">站点声明的处理方 · {target.recipient}</span>
    </div>
    <div class="site-scope">
      <Show when={hasFiles}>
        <span class="site-file" title={fileNames}>
          {picture ? (context.files.length > 1 ? '图片选区和 ' + (context.files.length - 1) + ' 个文本全文' : picture.name + ' · 仅选区')
            : context.files[0].name + (context.files.length > 1 ? ' 等 ' + context.files.length + ' 个文件' : '') + ' 全文'}
        </span>
      </Show>
      <span>{history().length ? '已选 ' + history().length + ' 条历史' : hasFiles ? '不带历史' : '仅本条消息'}</span>
      <button type="button" class="site-link" disabled={!!picture && !view()} aria-expanded={expanded()}
        onClick={() => setExpanded(!expanded())}>{expanded() ? '收起预览' : '查看发送内容'}</button>
    </div>
    <footer>{approval}</footer>
    <Show when={picture}>{source => (
      <div class="site-crop-row" hidden={expanded()}>
        <SiteImageSelection path={source().path!} workspace={scope.workspace_id} box={crop()} busy={busy()}
          change={value => { ++revision; setBusy(false); setError(''); setView(undefined); setRendered(''); setCrop(value); }}
          image={image()} preview={() => void update()} rendered={setRendered}/>
      </div>
    )}</Show>
    <div class="site-detail-content" hidden={!expanded()}>{previewDetails}</div>
    {progress}
  </section>;
}
