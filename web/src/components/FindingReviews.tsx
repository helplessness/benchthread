import { For, Show, createEffect, createMemo, createSignal, on, onCleanup } from 'solid-js';
import {
  decisionLabels, relationLabels, getReviewSource, listFindingReviews, recordFindingReview,
  type FindingReview, type ReviewDetail, type ReviewInput, type ReviewSnapshot, type ReviewSource,
} from '../api/findingReviews';
import type { ResearchFinding } from '../api/research';
import { currentReviewAdvice, groupReviews, reviewAdviceLabel, reviewState } from '../utils/findingReviews';
import { researchStatusLabel } from '../utils/userFacingLabels';
import FeedbackDialog, { confirmAction } from './FeedbackDialog';
import { sessionStore } from '../stores/session';
import FindingFollowUp from './FindingFollowUp';
import './FindingReviews.css';

type Context = { researchId: string; workspaceId?: string; readOnly?: boolean;
  followUp?:string; onFollowUp?:(id:string)=>void };
type Selection = { finding: ResearchFinding; key?: string };

function ReviewEditor(props: Context & {
  selection: Selection; snapshot: ReviewSnapshot; onClose: () => void; onSaved: () => void;
}) {
  const { finding, key } = props.selection;
  const catalog = [...props.snapshot.sources].sort((a, b) => {
    const linked = (item: ReviewSource) => Number(item.kind === 'evidence' && finding.evidence_ids.includes(item.key.slice(9)));
    return linked(b) - linked(a);
  });
  const [selected, setSelected] = createSignal(key || '');
  const [source, setSource] = createSignal<ReviewDetail>();
  const priorExcerpt = props.snapshot.reviews.find(item =>
    item.finding_id === finding.finding_id && item.source_key === key)?.statement_excerpt;
  const initialExcerpt = priorExcerpt && finding.statement.includes(priorExcerpt) ? priorExcerpt : finding.statement;
  const [excerpt, setExcerpt] = createSignal(initialExcerpt);
  const [relation, setRelation] = createSignal<ReviewInput['relation']>('references');
  const [decision, setDecision] = createSignal<ReviewInput['decision']>('defer');
  const [reason, setReason] = createSignal('');
  const [requestFollowUp, setRequestFollowUp] = createSignal(false);
  const [line, setLine] = createSignal(0);
  const session = sessionStore.currentSessionId();
  const tracking = () => requestFollowUp() && decision() !== 'keep' && session && props.onFollowUp;
  const [error, setError] = createSignal('');
  const [busy, setBusy] = createSignal(false);
  const [retry, setRetry] = createSignal(0);
  const previous = createMemo(() => props.snapshot.reviews.find(item =>
    item.finding_id === finding.finding_id && item.source_key === selected()));
  const writable = () => !props.readOnly && !props.snapshot.read_only;
  const exact = () => Boolean(excerpt().trim() && finding.statement.includes(excerpt().trim()));
  const eligible = () => writable() && exact() && source()?.status === 'active' && source()?.content.trim() && reason().trim();
  let disposed = false;
  onCleanup(() => { disposed = true; });
  createEffect(on([selected, retry], ([id]) => {
    setError(''); setSource(undefined); setLine(0);
    if (!id) return;
    let active = true;
    onCleanup(() => { active = false; });
    getReviewSource(props.researchId, props.workspaceId, id).then(item => {
      if (active && item.key === id) setSource(item);
    }).catch(cause => { if (active) setError(cause instanceof Error ? cause.message : '来源读取失败'); });
  }));
  const save = async () => {
    const item = source();
    if (!eligible() || !item || busy() || session !== sessionStore.currentSessionId()) return;
    setBusy(true); setError('');
    try {
      await recordFindingReview(props.researchId, props.workspaceId, finding.finding_id, {
        finding_revision: finding.current_revision, statement_excerpt: excerpt().trim(),
        source_key: item.key, source_version: item.version, relation: relation(), decision: decision(),
        reason: reason().trim(), expected_review_id: previous()?.review_id || '',
        ...(tracking() ? {request_session_id:session!,source_line:line()} : {}),
      });
      if (!disposed) {
        if (tracking()) window.dispatchEvent(new Event('tcode-finding-review-changed'));
        props.onSaved();
      }
    } catch (cause) { if (!disposed) setError(cause instanceof Error ? cause.message : '保存复核记录失败'); }
    finally { setBusy(false); }
  };
  const hasJudgment = () => requestFollowUp() || !!reason().trim() || relation() !== 'references' || decision() !== 'defer';
  const changeSource = async (select: HTMLSelectElement) => {
    const next = select.value;
    if (next === selected()) return;
    if (hasJudgment()) {
      select.value = selected();
      if (!await confirmAction('换用另一份材料会清空关系、处理意见和判断理由，保留结论原句。', {
        title: '切换关联材料？', confirmLabel: '清空判断并切换',
      }) || disposed) return;
    }
    setReason(''); setSelected(next); setRelation('references'); setDecision('defer'); setRequestFollowUp(false);
  };
  const close = async () => {
    if (busy()) return;
    if ((hasJudgment() || excerpt() !== initialExcerpt) && !await confirmAction('关闭后不会保存本次判断，正式结论不变。', {
      title: '放弃未保存的复核？', confirmLabel: '放弃复核',
    })) return;
    if (!disposed) props.onClose();
  };
  return <FeedbackDialog title="核对结论与来源" eyebrow={`结论 · 第 ${finding.current_revision} 版`}
    closeButton busy={busy()} onClose={close}
    icon={<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M14 3H5v18h14V8l-5-5v5h5M8.5 14l2.5 2.5 4.5-5"/></svg>}>
    <div class="finding-editor">
      <label>结论原句
        <textarea rows="2" value={excerpt()} maxlength="4000" disabled={busy() || !writable()}
          onInput={e => setExcerpt(e.currentTarget.value)} />
      </label>
      <small>{exact() ? '可删去无关部分，只保留需要复核的连续原文。' : '请保留结论中的原文。'}</small>
      <label>关联材料
        <select disabled={busy() || Boolean(key)} value={selected()} onChange={e => changeSource(e.currentTarget)}>
          <option value="">选择已登记的批次或课题证据</option>
          <For each={catalog}>{item => <option value={item.key}>{item.title} · {item.locator || item.version.slice(0, 8)}</option>}</For>
        </select>
      </label>
      <Show when={previous()}>{prior => <div class="review-prior">
        <b>上次判断 · {relationLabels[prior().relation]} · {decisionLabels[prior().decision]}</b>
        <blockquote>{prior().statement_excerpt}</blockquote>
        <div>{prior().source_locator} · {prior().source_version.slice(0, 12)}</div>
        <p>{prior().reason}</p>
      </div>}</Show>
      <Show when={selected() && !source() && !error()}><p role="status">正在核对当前版本…</p></Show>
      <Show when={source()}>{item => <div class="review-source">
        <b>{item().label || '登记快照'} · {item().title}</b>
        <div>{item().locator} · {item().version.slice(0, 12)}</div>
        <p>{item().content}</p>
        <Show when={item().content_truncated}><small>仅显示来源开头，请对照完整资料。</small></Show>
        <Show when={item().notice || item().status !== 'active'}><p role="alert">{item().notice || '当前来源已不可用。'}</p></Show>
      </div>}</Show>
      <Show when={writable()}>
        <div class="review-fields">
          <label>这份材料与原句的关系
            <select value={relation()} disabled={busy()} onChange={e => setRelation(e.currentTarget.value as ReviewInput['relation'])}>
              <For each={Object.entries(relationLabels)}>{([id, label]) => <option value={id}>{label}</option>}</For>
            </select>
          </label>
          <label>处理意见
            <select value={decision()} disabled={busy()} onChange={e => setDecision(e.currentTarget.value as ReviewInput['decision'])}>
              <For each={Object.entries(decisionLabels)}>{([id, label]) => <option value={id}>{label}</option>}</For>
            </select>
          </label>
        </div>
        <label>判断理由
          <textarea rows="2" value={reason()} maxlength="2000" disabled={busy()} onInput={e => setReason(e.currentTarget.value)}
            placeholder="哪些条件影响判断？还有哪些解释？"/>
        </label>
        <Show when={props.onFollowUp && session && decision() !== 'keep' && source()?.status === 'active'}>
          <label class="review-track"><input type="checkbox" checked={requestFollowUp()} disabled={busy()}
            onChange={e => setRequestFollowUp(e.currentTarget.checked)}/> 加入本会话待复核，稍后逐条退修</label>
          <Show when={tracking() && !source()?.content_truncated && source()?.content.includes('\n')}>
            <label>定位材料行
              <select disabled={busy()} value={line()} onChange={e => setLine(Number(e.currentTarget.value))}>
                <option value="0">整段材料</option>
                <For each={source()!.content.split(/\r?\n/)}>{(row,n) => <Show when={row.trim()}>
                  <option value={n()+1}>第 {n()+1} 行 · {row.slice(0,100)}</option>
                </Show>}</For>
              </select>
            </label>
          </Show>
        </Show>
        <small>记录随课题共享。保留历次判断，正式结论不变。</small>
      </Show>
      <Show when={error()}><p role="alert">{error()} <button disabled={busy()} onClick={() => setRetry(v => v + 1)}>重新读取</button></p></Show>
      <footer class="feedback-dialog-actions">
        <button type="button" disabled={busy()} onClick={close}>关闭</button>
        <Show when={writable()}><button type="button" class="feedback-primary" disabled={busy() || !eligible()} onClick={save}>保存复核记录</button></Show>
      </footer>
    </div>
  </FeedbackDialog>;
}

export default function FindingReviews(props: Context & {
  findings: ResearchFinding[]; listRef: (el: HTMLDivElement) => void;
  onDraft: (prompt: string) => void; onReload: () => void;
}) {
  const [snapshot, setSnapshot] = createSignal<ReviewSnapshot>();
  const [selection, setSelection] = createSignal<Selection>();
  const [onlyChanged, setOnlyChanged] = createSignal(false);
  const [error, setError] = createSignal('');
  const [refresh, setRefresh] = createSignal(0);
  // A session summary may be replaced during editing. Only change the
  // review scope when the project or workspace ID actually changes.
  const projectId = createMemo(() => props.researchId);
  const workspaceId = createMemo(() => props.workspaceId);
  createEffect(on([projectId, workspaceId, refresh], ([id, workspace]) => {
    let active = true;
    onCleanup(() => { active = false; });
    setError(''); setSelection(undefined); setSnapshot(undefined);
    listFindingReviews(id, workspace).then(items => {
      if (active) setSnapshot(items);
    }).catch(cause => { if (active) setError(cause instanceof Error ? cause.message : '复核记录读取失败'); });
  }));
  const changedFollowUp = () => {
    window.dispatchEvent(new Event('tcode-finding-review-changed'));
    setRefresh(n => n + 1);
  };
  const index = createMemo(() => groupReviews(snapshot()));
  const history = (id: string) => Array.from(index().byFinding.get(id)?.values() || []);
  const change = (entry: FindingReview, finding: ResearchFinding) =>
    reviewState(entry, finding.current_revision, index().sources.get(entry.source_key));
  const impact = (finding: ResearchFinding) => snapshot()?.impacts?.find(row=>
    row.finding_id===finding.finding_id && row.revision===finding.current_revision);
  const changed = createMemo(() => props.findings.filter(finding => impact(finding)?.stale ||
    history(finding.finding_id).some(items => change(items[0], finding))));
  const findingLabel = (item: ResearchFinding) => {
    if (impact(item)?.stale) return '依据变化 · 需复核';
    if (!['active', 'context_limited'].includes(item.status)) return researchStatusLabel(item.status);
    const advice = snapshot() ? currentReviewAdvice(history(item.finding_id), item.current_revision) : item.review_advisory;
    return reviewAdviceLabel(advice) || (item.status === 'active' ? '当前版本' : researchStatusLabel(item.status));
  };
  const canWrite = () => !props.readOnly && snapshot()?.read_only === false;
  const draft = (item: FindingReview) => props.onDraft(
    `请核对以下复核意见，给出修订建议，保留不同解释。仅起草文字，不修改正式结论。\n原句：${item.statement_excerpt}\n材料：${item.source_title} · ${item.source_locator} · ${item.source_version.slice(0, 12)}\n复核意见：${item.reason}`);
  return <section class="finding-reviews rounded-2xl border p-5">
    <div class="review-toolbar">
      <h2 class="text-lg font-semibold">结论</h2>
      <Show when={snapshot()}>
        <button type="button" aria-pressed={onlyChanged()} onClick={() => setOnlyChanged(value => !value)}>
          {onlyChanged() ? '显示全部' : '版本有变化'} · {onlyChanged() ? props.findings.length : changed().length}
        </button>
      </Show>
      <button type="button" onClick={props.onReload}>刷新</button>
    </div>
    <Show when={error()}><p role="alert">无法更新复核记录。{error()}</p></Show>
    <Show when={snapshot()?.read_only && !props.readOnly}><small>当前只读。请检查课题归档状态和研究设置中的知识关联。</small></Show>
    <div ref={props.listRef} class="research-scroll-content mt-4 space-y-3">
      <For each={onlyChanged() ? changed() : props.findings}
        fallback={<p>{onlyChanged() ? '暂无已记录的来源或结论版本变化。' : '当前还没有经过证据关联的正式结论。'}</p>}>
        {item => <article class="rounded-xl border p-4">
          <div class="review-toolbar">
            <small>第 {item.current_revision} 版 · 已关联证据 {item.evidence_ids.length} 条</small>
            <small>{findingLabel(item)}</small>
          </div>
          <p class="review-statement">{item.statement}</p>
          <Show when={impact(item)}>{entry=><div class="review-entry" data-changed={entry().stale}>
            <strong>{entry().stale?'引用已变化，请核对结论':'已核对引用'}</strong>
            <For each={entry().sources}>{s=><p>{s.title} · 版本 {s.version}</p>}</For>
          </div>}</Show>
          <For each={snapshot()?.reviews.filter(review => review.finding_id === item.finding_id &&
              review.follow_up?.session_id === sessionStore.currentSessionId() && props.onFollowUp)}>
            {entry => <button class="review-record-link" type="button" onClick={() => props.onFollowUp?.(entry.review_id)}>
              {entry.follow_up!.closed ? '查看退修记录' : '继续退修'} · {entry.source_title} · 第 {entry.finding_revision} 版
              {entry.follow_up!.total ? ' · ' + entry.follow_up!.done + '/' + entry.follow_up!.total : ''}
            </button>}
          </For>
          <For each={history(item.finding_id)}>{entries => {
            const latest = entries[0];
            const current = () => index().sources.get(latest.source_key);
            const warning = () => change(latest, item);
            return <div class="review-entry" data-changed={Boolean(warning())}>
              <div class="review-toolbar">
                <b>{latest.source_title}</b>
                <Show when={warning()} fallback={<small>{relationLabels[latest.relation]} · {decisionLabels[latest.decision]}</small>}>
                  <b>需复核 · {warning()}</b>
                </Show>
              </div>
              <Show when={latest.statement_excerpt !== item.statement}>
                <blockquote>{latest.statement_excerpt}</blockquote>
              </Show>
              <Show when={warning()}><p>上次判断 · {relationLabels[latest.relation]} · {decisionLabels[latest.decision]}</p></Show>
              <small>上次 · {latest.source_locator || '无定位'} · {latest.source_version.slice(0, 12)}</small>
              <Show when={current() && warning()}><small>当前 · {current()?.locator || '无定位'} · {current()?.version.slice(0, 12)}</small></Show>
              <p>{latest.reason}</p>
              <div class="review-toolbar">
                <Show when={current()}><button type="button" onClick={() => setSelection({finding: item, key: latest.source_key})}>
                  {warning() ? '对照当前版本' : canWrite() ? '重新核对这份材料' : '查看材料'}
                </button></Show>
                <Show when={canWrite() && !warning() && !latest.follow_up && latest.decision === 'revise'}>
                  <button type="button" onClick={() => draft(latest)}>起草修订</button>
                </Show>
              </div>
              <Show when={entries.length > 1}><details>
                <summary>历史判断 · {entries.length - 1} 条</summary>
                <For each={entries.slice(1)}>{prior => <div class="review-prior">
                  <b>{relationLabels[prior.relation]} · {decisionLabels[prior.decision]}</b>
                  <small>{new Date(prior.created_at).toLocaleString()} · {prior.source_locator} · {prior.source_version.slice(0, 12)}</small>
                  <blockquote>{prior.statement_excerpt}</blockquote><p>{prior.reason}</p>
                </div>}</For>
              </details></Show>
            </div>;
          }}</For>
          <Show when={snapshot() && canWrite()}>
            <Show when={snapshot()?.sources.length} fallback={<small>可先关联课题证据，或在实验中登记含读数的快照。</small>}>
              <Show when={snapshot()?.sources.some(source => source.status === 'active' &&
                !index().byFinding.get(item.finding_id)?.has(source.key))}>
                <button type="button" onClick={() => setSelection({finding: item})}>
                  {history(item.finding_id).length ? '用其他材料核对' : '核对原句与证据'}
                </button>
              </Show>
            </Show>
          </Show>
        </article>}
      </For>
    </div>
    <Show when={props.followUp && props.workspaceId && props.onFollowUp && sessionStore.currentSessionId() && props.followUp} keyed>
      {id => <FindingFollowUp target={{review_id:id, workspace_id:props.workspaceId!, research_id:props.researchId,
        session_id:sessionStore.currentSessionId()!}} close={() => props.onFollowUp?.('')} changed={changedFollowUp}/>}
    </Show>
    <Show when={selection()} keyed>{chosen =>
      <ReviewEditor researchId={props.researchId} workspaceId={props.workspaceId} readOnly={props.readOnly}
        onFollowUp={props.onFollowUp} selection={chosen} snapshot={snapshot()!} onClose={() => setSelection(undefined)}
        onSaved={() => { setSelection(undefined); setRefresh(n => n + 1); }}/>
    }</Show>
  </section>;
}
