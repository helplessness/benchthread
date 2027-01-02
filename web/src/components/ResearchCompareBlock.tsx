import ResearchRecordDetails from './ResearchRecordDetails';
import { confirmAction } from './FeedbackDialog';
import { For, Show, createEffect, createMemo, createResource, createSignal, createUniqueId, on } from 'solid-js';
import { comparisonRequest, displayCell, visibleRows, type Comparison, type Evidence, type CandidateDecision, type DecisionRecord, type DecisionHistory } from '../api/researchCompare';
import type { ResearchCompareBlock as Block } from '../utils/contentBlocks';
import { sessionStore } from '../stores/session';
import { createResultView, ResultButtons, ResultExport, useSmartViewer } from './SmartResult';
import { addSmartReference } from '../stores/composer';
import './CanvasBlock.css';
import './ResearchCompareBlock.css';

export default function ResearchCompareBlock(props: { block: Block; allowSessionActions?: boolean }) {
  const viewer = useSmartViewer();
  const view = createResultView();
  const contentId = createUniqueId();
  const [comparison, { refetch }] = createResource(() => props.block, async b => {
    const result = await comparisonRequest<Comparison>(b.run_id, b.session_id, b.result_digest);
    if (result.run_id !== b.run_id || result.result_digest !== b.result_digest) throw Error('研究结果已变更');
    return result;
  });
  const data = () => comparison.error ? undefined : comparison();
  const [query, setQuery] = createSignal('');
  const [withSources, setWithSources] = createSignal(false);
  const [sortKey, setSortKey] = createSignal('');
  const [descending, setDescending] = createSignal(false);
  const [selected, setSelected] = createSignal<string[]>([]);
  const [reason, setReason] = createSignal('');
  const [active, setActive] = createSignal('');
  const [evidence, setEvidence] = createSignal<Evidence>();
  const [busy, setBusy] = createSignal(false);
  const [notice, setNotice] = createSignal('');
  const [error, setError] = createSignal('');
  const [question, setQuestion] = createSignal('');
  const [decisions, setDecisions] = createSignal<CandidateDecision[]>([]);
  const [decisionRecord, setDecisionRecord] = createSignal<DecisionRecord | null>(null);
  const [researchId, setResearchId] = createSignal('');
  const selectionSnapshot = () => JSON.stringify([[...selected()].sort(), reason()]);
  const decisionSnapshot = () => JSON.stringify([researchId(), decisions()
    .map(d => [d.candidate_id, d.state, d.reason]).sort(([a], [b]) => a.localeCompare(b))]);
  const [savedSelection, setSavedSelection] = createSignal(selectionSnapshot());
  const [savedDecisions, setSavedDecisions] = createSignal(decisionSnapshot());
  const decisionDirty = createMemo(() => decisionSnapshot() !== savedDecisions());
  const [historyCursor, setHistoryCursor] = createSignal(0);
  const [historyRevision, setHistoryRevision] = createSignal(0);
  const [historyResource, { refetch: reloadHistory }] = createResource(
    () => ({ block: props.block, before: historyCursor() }),
    ({block, before}) => comparisonRequest<DecisionHistory>(block.run_id, block.session_id, block.result_digest, '/decisions/history', undefined, {before_revision: String(before)}),
  );
  const history = () => historyResource.error ? undefined : historyResource();
  const historicalDecision = createMemo(() => history()?.records.find(r => r.revision === historyRevision()));
  createEffect(() => { props.block; setHistoryCursor(0); setHistoryRevision(0); });
  const canAct = () => props.allowSessionActions !== false && sessionStore.currentSessionId() === props.block.session_id && !busy() && !comparison.loading && !comparison.error;
  const rows = createMemo(() => visibleRows(data(), query(), withSources(), sortKey(), descending()));
  const actionLabel = (key: string) => {
    const actions = data()?.actions;
    return actions && Object.prototype.hasOwnProperty.call(actions, key) ? actions[key] : key;
  };
  const candidate = createMemo(() => rows().find(c => c.candidate_id === active()));
  const detailId = createUniqueId();
  const [sourceError, setSourceError] = createSignal('');
  let trigger: HTMLButtonElement | undefined;
  let detail: HTMLElement | undefined;
  createEffect(() => {
    if (active() && !candidate()) { setActive(''); setEvidence(undefined); setSourceError(''); }
  });
  createEffect(on(data, value => {
    if (!value) return;
    setSortKey(value.sort?.key || ''); setDescending(value.sort?.order === 'desc');
    setActive(''); setEvidence(undefined); setSourceError('');
    setSelected(value.selection_status === 'current' ? (value.selection?.items.map(i => i.item_id) || []) : []);
    setReason(value.selection_status === 'current' ? value.selection?.inputs.reason || '' : '');
    const record = value.decision_state.record;
    setDecisionRecord(record);
    setDecisions(value.decision_state.status === 'current' ? record?.decisions || [] : []);
    setResearchId(record?.research_id || '');
    setSavedSelection(selectionSnapshot());
    setSavedDecisions(decisionSnapshot());
  }));
  const reload = async () => {
    if ((selectionSnapshot() !== savedSelection() || decisionDirty()) &&
        !await confirmAction('重新读取会覆盖未保存的候选选择、理由和研究决策。', {
          title: '放弃更改并重新读取？', confirmLabel: '放弃并重新读取',
        })) return;
    setError(''); setNotice('');
    void refetch();
  };
  const decision = (id: string) => decisions().find(d => d.candidate_id === id);
  const changeDecision = (id: string, state: string, reason = decision(id)?.reason || '') => {
    if (!canAct()) return;
    setDecisions(ds => [...ds.filter(d => d.candidate_id !== id), ...(state ? [{ candidate_id: id, state: state as CandidateDecision['state'], reason }] : [])]);
  };
  const saveDecisions = async () => {
    if (!canAct()) return;
    setBusy(true); setError(''); setNotice('');
    try {
      const record = await comparisonRequest<DecisionRecord>(props.block.run_id, props.block.session_id, props.block.result_digest, '/decisions', {
        result_digest: props.block.result_digest, decisions: decisions(), research_id: researchId(), expected_revision: decisionRecord()?.revision || 0,
      });
      setDecisionRecord(record); setSavedDecisions(decisionSnapshot());
      setHistoryCursor(0); setHistoryRevision(0); void reloadHistory();
      setNotice(`研究决策第 ${record.revision} 版已保存到研究经验账本。决策仅记录用户选择，不会启动计算。`);
    } catch (e) { setError(e instanceof Error ? e.message : '决策保存失败'); }
    finally { setBusy(false); }
  };
  const toggle = (id: string) => setSelected(ids => ids.includes(id) ? ids.filter(i => i !== id) : [...ids, id]);
  const showCandidate = (id: string, button: HTMLButtonElement) => {
    trigger = button;
    setActive(id); setEvidence(undefined); setSourceError('');
    requestAnimationFrame(() => {
      if (!detail?.isConnected) return;
      detail.scrollTop = 0;
      detail.focus({ preventScroll: true });
      detail.scrollIntoView({ block: 'start', behavior: 'instant' });
    });
  };
  const closeCandidate = () => {
    setActive('');
    requestAnimationFrame(() => {
      if (!trigger?.isConnected) return;
      trigger.focus({ preventScroll: true });
      trigger.scrollIntoView({ block: 'center', inline: 'nearest', behavior: 'instant' });
    });
  };
  const save = async () => {
    if (!canAct() || !selected().length) return false;
    setBusy(true); setError(''); setNotice('');
    try {
      await comparisonRequest(props.block.run_id, props.block.session_id, props.block.result_digest, '/selection', {
        result_digest: props.block.result_digest, candidate_ids: selected(), reason: reason(),
      });
      setSavedSelection(selectionSnapshot());
      setNotice('选择和理由已保存到会话，尚未代表采用或验证。');
      return true;
    } catch (e) { setError(e instanceof Error ? e.message : '保存失败'); return false; }
    finally { setBusy(false); }
  };
  const ask = async () => {
    const sessionId = props.block.session_id, runId = props.block.run_id, digest = props.block.result_digest;
    const ids = [...selected()], input = question().trim();
    if (decisionDirty() || !input || !await save() || sessionStore.currentSessionId() !== sessionId || props.block.run_id !== runId || props.block.result_digest !== digest) return;
    const text = `请基于我刚保存的候选选择继续研究。运行 ${runId}，结果摘要 ${digest}，候选 ID：${ids.join('、')}。先用 result_item_read 按 result_id 和 item_id 核对数据，区分原文依据、推断和未知项。仅参考 selected_results 中仍有效的决策。`;
    addSmartReference(sessionId, input, `候选比较 · 已选 ${ids.length} 项`, text);
    viewer?.toChat();
    if (view.inline) { view.exit(); window.dispatchEvent(new CustomEvent('tcode-focus-composer')); }
    setNotice('选择已保存，要求已加入当前会话输入框；发送后 Agent 继续。');
  };
  const openEvidence = async (reference: string) => {
    const id = active(); setBusy(true); setEvidence(undefined); setSourceError('');
    try {
      const value = await comparisonRequest<Evidence>(props.block.run_id, props.block.session_id, props.block.result_digest,
        '/evidence', undefined, { candidate_id: id, reference });
      if (active() === id) setEvidence(value);
    } catch (e) { if (active() === id) setSourceError(e instanceof Error ? e.message : '证据不可用'); }
    finally { setBusy(false); }
  };
  return <section ref={view.ref} data-collapsed={view.collapsed()} class="intelligent-canvas research-compare" data-style={data()?.display_style || 'clay'} aria-label="研究候选比较台">
    <header class="intelligent-canvas-header"><div><span class="intelligent-canvas-eyebrow">研究结果</span><h3>{props.block.title}</h3></div>
      <div class="intelligent-canvas-toolbar">
        <button type="button" disabled={busy() || comparison.loading} onClick={reload}>重新读取</button>
        <Show when={view.inline}><ResultButtons view={view} contentId={contentId} label="比较"/></Show>
        <Show when={viewer}><button type="button" onClick={viewer?.close}>返回对话</button></Show>
      </div>
    </header>
    <div class="intelligent-canvas-content" id={contentId} hidden={view.collapsed()}>
    <Show when={comparison.loading}><p role="status">正在读取候选…</p></Show>
    <Show when={comparison.error}><p role="alert">结果不可用或已改变。请让 Agent 重新打开比较台；旧选择不会用于新的结果。</p></Show>
    <Show when={data()}>{value => <div class="research-compare-content">
      <p>本次运行 · {value().candidates.length} 项。{value().note}</p>
      <Show when={value().selection_status === 'stale'}><p role="alert">旧选择已过时，请重新选择并核对理由。</p></Show>
      <Show when={value().decision_state.status === 'stale' && decisionRecord()?.result_digest !== props.block.result_digest}><p role="alert">旧决策对应不同结果，尚未应用。请重新核对并保存。</p></Show>
      <Show when={!value().decision_state.enabled}><p>研究记录功能已关闭，当前仅支持会话选择。</p></Show>
      <Show when={view.inline && props.allowSessionActions !== false}>
        <div class="inline-result-actions"><ResultExport title={props.block.title} data={{title: props.block.title, candidates: rows()}}/></div>
      </Show>
      <div class="research-compare-filters"><label>筛选结果<input value={query()} onInput={e => setQuery(e.currentTarget.value)} placeholder="名称、ID 或字段值" /></label>
        <label><input type="checkbox" checked={withSources()} onChange={e => setWithSources(e.currentTarget.checked)} />仅显示带引用的条目</label>
        <label>排序字段<select value={sortKey()} onChange={e => setSortKey(e.currentTarget.value)}>
          <Show when={!value().sort}><option value="">原始顺序</option></Show>
          <For each={value().columns}>{col => <option value={col.key}>{col.label}</option>}</For>
        </select></label>
        <button type="button" disabled={!sortKey()} onClick={() => setDescending(v => !v)}>{descending() ? '降序' : '升序'}</button>
      </div>
      <div class="research-compare-table"><table><caption>显示 {rows().length} 项 · 已选择 {selected().length} 项（最多 {value().max_selection} 项）</caption>
        <thead><tr><th>选择</th><th>条目</th><For each={value().columns}>{col =>
          <th>{col.label}{col.unit ? ' (' + col.unit + ')' : ''}</th>}</For>
          <th>查看</th><Show when={value().decision_state.enabled}><th>研究决策与理由</th></Show></tr></thead>
        <tbody><For each={rows()} fallback={<tr><td colSpan={value().columns.length + (value().decision_state.enabled ? 4 : 3)}>没有匹配的条目。<button type="button" onClick={() => {setQuery(''); setWithSources(false);}}>清除筛选</button></td></tr>}>{c =>
        <tr data-active={active() === c.candidate_id}><td><label class="research-compare-pick">
          <input type="checkbox" aria-label={'选择 ' + c.label} checked={selected().includes(c.candidate_id)}
            disabled={!canAct() || (!selected().includes(c.candidate_id) && selected().length >= value().max_selection)}
            onChange={() => toggle(c.candidate_id)} /></label></td>
          <td>{c.label}</td>
          <For each={value().columns}>{col => <td class="research-compare-metric">
            <span class="research-compact-label">{col.label}{col.unit ? ' (' + col.unit + ')' : ''} · </span>
            {displayCell(Object.prototype.hasOwnProperty.call(c.fields, col.key) ? c.fields[col.key] : undefined)}</td>}</For>
          <td class="research-compare-detail"><button type="button" disabled={busy()} aria-expanded={active() === c.candidate_id}
            aria-controls={active() === c.candidate_id ? detailId : undefined}
            onClick={e => active() === c.candidate_id ? closeCandidate() : showCandidate(c.candidate_id,e.currentTarget)}>{active() === c.candidate_id ? '收起依据' : '查看依据'}</button></td>
          <Show when={value().decision_state.enabled}><td class="research-compare-decision"><select aria-label={`研究决策 ${c.label}`}
            value={decision(c.candidate_id)?.state || ''} disabled={!canAct() || (!decision(c.candidate_id) && decisions().length >= 20)} onChange={e => changeDecision(c.candidate_id, e.currentTarget.value)}>
            <option value="">未决定</option><For each={Object.entries(value().actions)}>{([key, label]) => <option value={key}>{label}</option>}</For></select>
            <Show when={decision(c.candidate_id)}><textarea aria-label={`决策理由 ${c.label}`} maxLength={500}
              value={decision(c.candidate_id)?.reason || ''} disabled={!canAct()} placeholder="填写理由（必填）" onInput={e => changeDecision(c.candidate_id, decision(c.candidate_id)!.state, e.currentTarget.value)} /></Show>
          </td></Show></tr>}</For></tbody>
      </table></div>
      <Show when={candidate()}>{c => <aside class="research-compare-evidence" aria-label="候选证据与缺口" ref={detail} id={detailId} tabIndex={-1}
        onKeyDown={e => { if (e.key === 'Escape' && !e.defaultPrevented) { e.preventDefault(); e.stopPropagation(); closeCandidate(); } }}>
        <header><h4>{c().label}</h4><button type="button" onClick={closeCandidate}>返回候选</button></header>
        <p>{c().candidate_id}</p>
        <For each={c().details}>{d => <section><h5>{d.label}</h5><p>{d.text}</p>
          <Show when={d.source_refs.length}><small>{d.source_refs.join(' · ')}</small></Show></section>}</For>
        <h5>核对来源</h5><For each={c().sources} fallback={<p>未提供来源引用。</p>}>{(ref,index) =>
          <button type="button" disabled={busy()} onClick={() => void openEvidence(ref)}>查看来源 {index()+1}</button>}</For>
        <Show when={sourceError()}><p role="alert">{sourceError()}</p></Show>
        <Show when={evidence()}>{ev => <div role="status"><p>{ev().message || '原文片段可读；适用范围仍需核对。'}</p>
          <p>{ev().reference}</p>
          <Show when={ev().claim}>{claim => <><pre>{claim().statement}</pre>
            <Show when={claim().sources}><ResearchRecordDetails value={claim().sources}/></Show></>}</Show>
        </div>}</Show>
      </aside>}</Show>
      <div class="research-compare-actions"><label>选择理由<textarea value={reason()} maxLength={2000} disabled={!canAct()} onInput={e => setReason(e.currentTarget.value)} /></label>
        <button type="button" disabled={!canAct() || !selected().length} onClick={() => void save()}>保存选择和理由</button>
        <Show when={value().decision_state.enabled}><label>关联课题（可选）<select aria-label="关联课题" value={researchId()} disabled={!canAct()} onChange={e => setResearchId(e.currentTarget.value)}>
          <option value="">仅记录在本工作区，暂不关联课题</option><For each={value().decision_state.projects}>{p => <option value={p.research_id}>{p.title}</option>}</For>
          <Show when={researchId() && !value().decision_state.projects.some(p => p.research_id === researchId())}><option value={researchId()}>原课题不可用，请重新选择</option></Show>
        </select></label><p>已保存决策版本：{decisionRecord()?.revision || 0} · 本次 {decisions().length} 项。决策仅记录用户意向。保存后不会启动计算。</p>
          <button type="button" disabled={!canAct() || !decisionDirty() || decisions().some(d => !d.reason.trim())} onClick={() => void saveDecisions()}>保存研究决策</button>
          <Show when={decisionDirty()}><p role="status">决策尚未保存。保存后再继续对话，或重新读取放弃修改。</p></Show>
        </Show>

        <label>继续研究的要求<textarea value={question()} maxLength={2000} disabled={!canAct()} onInput={e => setQuestion(e.currentTarget.value)} placeholder="例如：比较所选候选的依据和缺失验证" /></label>
        <button type="button" disabled={!canAct() || decisionDirty() || !selected().length || !question().trim()} onClick={() => void ask()}>带选择继续对话</button></div>
    </div>}</Show>
        <details><summary>查看研究决策历史</summary>
          <p>每次只列出 50 个版本。查看历史不会改变当前决策；旧结果的决策只能核对。</p>
          <Show when={historyResource.error}><p role="alert">历史暂时不可用，点击「最新版本」重试。</p></Show>
          <label>决策版本<select aria-label="研究决策历史版本" value={historyRevision()} onChange={e => setHistoryRevision(Number(e.currentTarget.value))}>
            <option value="0">选择历史版本</option><For each={history()?.records || []}>{r => <option value={r.revision}>第 {r.revision} 版 · {r.decisions.length} 项决策</option>}</For>
          </select></label>
          <button type="button" disabled={historyResource.loading || !history()?.next_before_revision} onClick={() => {setHistoryRevision(0); setHistoryCursor(history()?.next_before_revision || 0);}}>更早版本</button>
          <button type="button" disabled={historyResource.loading} onClick={() => {setHistoryRevision(0); setHistoryCursor(0); void reloadHistory();}}>最新版本</button>
          <Show when={historicalDecision()}>{r => <div>
            <p>第 {r().revision} 版 · {r().result_digest === props.block.result_digest ? '与当前结果一致' : '对应旧研究结果，不可应用'}</p>
            <For each={r().decisions}>{d => <p>{data()?.candidates.find(c => c.candidate_id === d.candidate_id)?.label || d.candidate_id}：{actionLabel(d.state)} · {d.reason}</p>}</For>
            <Show when={!r().decisions.length}><p>此版本已撤回全部决策。</p></Show>
            <button type="button" disabled={!canAct() || decisionDirty() || r().result_digest !== props.block.result_digest} onClick={() => {setDecisions(r().decisions.map(d => ({...d}))); setResearchId(r().research_id);}}>将此版填入决策草稿</button>
          </div>}</Show>
        </details>
    <Show when={notice()}><p class="intelligent-canvas-notice" role="status">{notice()}</p></Show>
    <Show when={error()}><p role="alert">{error()}</p></Show>
    </div>
  </section>;
}
