import { For, Show, createEffect, createSignal, onCleanup } from 'solid-js';
import { getHumanReviewQueue, type HumanReviewItem } from '../api/humanReview';
import type { ToolCall } from '../stores/session';
import { toolDisplayLabel } from '../utils/userFacingLabels';

export type ReviewReference = { reviewId: string; reviewIdentifier: string };
export function reviewReferences(calls: ToolCall[], previous: ReviewReference[] = []): ReviewReference[] {
  // Solid's For keys by object identity. A fresh chat snapshot should not
  // remount every unchanged card and restart its initial queue request.
  const prior = new Map(previous.map(ref => [ref.reviewId || ref.reviewIdentifier, ref]));
  const seen = new Set<string>();
  return calls.flatMap(call => {
    const data = call.metadata || {};
    if (!data.human_review_required) return [];
    const reviewId = String(data.id || data.issue_id || '');
    const reviewIdentifier = String(data.identifier || data.issue_identifier || '');
    const key = reviewId || reviewIdentifier;
    if (!key || seen.has(key)) return [];
    seen.add(key);
    const old = prior.get(key);
    return [old && old.reviewId === reviewId && old.reviewIdentifier === reviewIdentifier
      ? old : {reviewId, reviewIdentifier}];
  });
}

export function revisionOnly(review: HumanReviewItem) {
  // Older native goal reviews left the original action queued even after recording feedback.
  return review.status === 'approved' && review.execution_disposition === 'revise_before_execute'
    && Boolean(review.review_data?.goal_tool_execution) && review.resume_status === 'queued';
}

export function needsNewPreview(review: HumanReviewItem | null | undefined): boolean {
  const data = review?.review_data;
  return Boolean(data && ('boltz_research' in data ||
    ((data.trigger === 'experiment_run' || data.review_decision?.trigger === 'experiment_run') && !data.experiment_run)));
}

export function reviewPhase(review: HumanReviewItem): string {
  if (review.status === 'pending_review' && needsNewPreview(review)) return '旧版申请，请核对原回执后重新申请';
  if (review.status === 'pending_review') return '等待审核';
  if (review.status === 'rejected') return '已拒绝';
  if (['deleted', 'cancelled', 'canceled'].includes(review.status)) return '已取消';
  const nativeStatus = review.resume_result?.native_tool_status;
  if (nativeStatus === 'running') return '已批准，操作已实际开始';
  if (nativeStatus === 'completed') return '已批准，操作已完成';
  if (nativeStatus === 'failed') return '已批准，但操作执行失败';
  if (['cancelled', 'canceled', 'terminated'].includes(nativeStatus)) return '已批准，操作已取消';
  if (review.resume_result?.reason === 'review_resume_outcome_unknown') return '已批准，执行状态待核对，请勿重复提交';
  if (review.resume_status === 'failed') return '已批准，但提交或恢复失败';
  if (revisionOnly(review)) return '已要求修改，原操作未执行';
  const result = review.resume_result || {};
  if ((result.started === true || (review.review_data?.experiment_run && result.approved_action?.identifier))
      && ['queued', 'deduped'].includes(result.approved_action?.status)) return '审核已通过，任务已受理';
  if (review.status === 'approved' && ['queued', 'running'].includes(review.resume_status || '')) return '已批准，等待恢复';
  if (review.status === 'approved' && review.resume_status === 'skipped') {
    if (result.reason === 'goal_budget_exhausted') return '已批准，目标预算已耗尽，未执行';
    if (result.reason === 'goal_not_active') return '已批准，目标已暂停或结束，未执行';
    if (result.reason === 'revision_requested') return '已要求修改，原操作未执行';
    if (result.reason === 'review_model_unavailable') return '已批准，模型不可用，任务未提交。请先选择已授权的模型';
    return '已批准，本次未自动恢复';
  }
  if (review.status === 'approved') return '已批准，执行状态待确认';
  return '审核状态待确认';
}

// Show the resolved scope checked at execution, never the model's suggested service name.
export function fileReviewDetails(review?: HumanReviewItem | null) {
  if (review?.tool_server !== 'tcode-native' || !review.review_data?.goal_tool_execution) return;
  const importing = review.tool_name === 'artifact_import';
  if (!importing && review.tool_name !== 'artifact_browse') return;
  const access = review.review_data.file_access;
  const source = typeof access?.read === 'string' && /^artifact:([\w.-]+)\/(.*)$/u.exec(access.read);
  if (!source || (importing ? !source[2] || typeof access.write !== 'string' || !access.write : access.write != null)) return;
  const service = source[1];
  const path = source[2] || '/';
  const rows = [{label:'来源服务', value:service}, {label:importing ? '远程文件' : '远程目录', value:path}];
  if (importing) {
    rows.push({label:'保存到', value:access.write});
  } else {
    const {offset = 0, limit = 10, name_prefix} = review.tool_args || {};
    if (typeof name_prefix === 'string' && name_prefix) rows.push({label:'名称开头', value:name_prefix});
    if (Number.isSafeInteger(offset) && offset >= 0 && Number.isSafeInteger(limit) && limit > 0 && limit <= 100)
      rows.push({label:'查看范围', value:`从第 ${offset + 1} 项开始，最多 ${limit} 项`});
  }
  return {
    rows, service, path,
    action: importing ? '批准本次导入' : '批准本次查看',
    scope: importing ? '仅导入这一份文件，不覆盖同名文件。' : '仅读取这一页目录清单，不读取文件内容。',
  };
}

const privateKey = /^(?:_|\$)|token|password|passwd|api[_-]?key|secret|credential|authorization|cookie|header|endpoint|private[_-]?key|connection[_-]?string|^auth$|^env$/i;
function displayableKey(key: unknown): key is string {
  return typeof key === 'string' && /^[\p{L}\p{N}_.-]{1,96}$/u.test(key) && !privateKey.test(key);
}

// Only the reviewer sees the detailed values. Neither the card nor its labels
// are an authorization source. Approval always uses the stored arguments.
export function computationDetails(review: HumanReviewItem) {
  return JSON.stringify(review.tool_args || {}, (key, value) => {
    if (privateKey.test(key)) return '[已隐藏]';
    if (typeof value === 'string' && /^(?:[a-z][a-z0-9+.-]*:\/\/|[/\\]|[a-z]:[/\\]|Bearer\s)/i.test(value)) return '[已隐藏地址]';
    return value;
  }, 2);
}

export function reviewSummary(review: HumanReviewItem): Array<{label: string; value: string}> {
  const file = fileReviewDetails(review);
  if (file) return file.rows.slice(0, 2);
  const link = review.review_data?.experiment_run;
  if (link) {
    const rows: Array<{label: string; value: string}> = [];
    for (const [label, id] of [['实验', link.research_experiment_id], ['来源运行', link.source_protein_run_id]]) {
      if (typeof id === 'string' && /^[\w.-]{1,160}$/.test(id)) rows.push({label, value:id});
    }
    if (Array.isArray(link.supplied)) {
      const fields = link.supplied.filter(displayableKey);
      if (fields.length) rows.push({label:'本次指定', value:fields.slice(0, 16).join('、') + (fields.length > 16 ? '…' : '')});
    }
    return rows;
  }
  const raw = review.tool_args || {};
  // A free-form string may contain a path, token or document. Keep compact
  // cards to field names, shapes and bounded numeric/boolean values.
  const fields = Object.entries(raw).filter(([name]) => displayableKey(name));
  const rows = fields.slice(0, 12).map(([label, value]) => ({
    label,
    value: value === null ? 'null'
      : typeof value === 'boolean' || Number.isFinite(value) ? String(value)
      : Array.isArray(value) ? value.length + ' 项'
      : typeof value === 'object' ? '对象' : '文本',
  }));
  if (fields.length > rows.length) rows.push({label:'其余参数', value:String(fields.length - rows.length) + ' 项'});
  return rows;
}

export default function HumanReviewCard(props: { reference: ReviewReference; sessionId: string; parentId?: string }) {
  const [review, setReview] = createSignal<HumanReviewItem>();
  const [error, setError] = createSignal('');
  const [loading, setLoading] = createSignal(false);
  let reload = () => {};
  createEffect(() => {
    const target = {...props.reference, sessionId: props.sessionId};
    let disposed = false, inflight = false;
    setReview(undefined); setError('');
    const load = async () => {
      if (disposed || inflight) return;
      inflight = true; setLoading(true);
      try {
        const result = await getHumanReviewQueue('', 1, target);
        if (!disposed) { setReview(result.reviews[0]); setError(result.reviews.length ? '' : '当前无法找到这份审核记录，请打开审核详情核对。'); }
      } catch { if (!disposed) setError('审核状态加载失败，请重试；未执行任何批准操作。'); }
      finally { inflight = false; if (!disposed) setLoading(false); }
    };
    reload = () => void load();
    void load();
    const timer = setInterval(() => {
      const item = review();
      if (!document.hidden && (!item || item.status === 'pending_review' ||
        (!revisionOnly(item) && ['queued', 'running'].includes(item.resume_status || '')))) void load();
    }, 5000);
    onCleanup(() => { disposed = true; clearInterval(timer); });
  });
  const open = () => window.dispatchEvent(new CustomEvent('tcode-reveal-human-review-panel', {
    detail: props.parentId ? {...props.reference, sideSessionId: props.sessionId, parentId: props.parentId} : props.reference,
  }));
  const file = () => fileReviewDetails(review());
  const label = () => file() ? '文件访问审批' : review()?.review_data?.goal_computation || review()?.review_data?.experiment_run || review()?.review_data?.trigger === 'routed_submission' ? '计算审核申请' : '操作审核申请';
  return <section class="tcode-review-notice my-2 rounded-lg border px-3 py-2" data-status={error() || review()?.resume_status === 'failed' ? 'failed' : review()?.status || 'loading'} aria-label={label()}>
    <div class="flex flex-wrap items-center justify-between gap-2">
      <strong class="min-w-0 text-xs">{review() ? toolDisplayLabel(review()!.tool_name) : label()}</strong>
      <span role="status" class="tcode-review-notice-status text-[11px]">{error() ? '状态未知' : review() ? reviewPhase(review()!) : '正在加载审核状态…'}</span>
      <button type="button" onClick={open} class="shrink-0 rounded-md border px-2 py-1 text-xs">{review()?.status === 'pending_review' ? '查看并审核' : '审核详情'}</button>
    </div>
    <Show when={review()}>{item => <>
      <Show when={file()}>{info => <div class="mt-1 break-all text-xs text-[var(--tcode-text-muted)]">
        <bdi>{info().service}</bdi> · <bdi>{info().path}</bdi>
      </div>}</Show>
      <Show when={!file()}>
      <details class="mt-1 text-xs"><summary class="cursor-pointer text-[var(--tcode-text-muted)]">参数与操作范围</summary>
      <div class="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs"><For each={reviewSummary(item())}>{row => <span>{row.label}：{row.value}</span>}</For></div>
      <p class="mt-2 text-xs">{item().review_data?.goal_computation || item().review_data?.experiment_run || item().review_data?.trigger === 'routed_submission' ? '请打开审核详情核对目标和完整参数。批准仅适用于本次计算。重跑或后续计算需要再次确认，资源成本与时长未确认。' : '请查看本次操作的输入和影响范围。'}</p>
      <Show when={item().resume_status === 'failed'}><p role="alert" class="mt-2 text-xs">系统不会自动重提。请查看审核详情中的恢复状态。</p></Show>
      </details>
      </Show>
    </>}</Show>
    <Show when={error()}><p role="alert" class="mt-2 text-xs">{error()} <button type="button" disabled={loading()} onClick={() => reload()} class="underline">重试</button></p></Show>
  </section>;
}
