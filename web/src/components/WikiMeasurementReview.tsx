import { batch, createEffect, createMemo, createSignal, For, on, onCleanup, Show } from 'solid-js';
import { reviewAction, type WikiClaim, type WikiClaimChange, type WikiProposal, type VerifyFields } from '../api/paperWiki';
import { confirmAction } from './FeedbackDialog';
import WikiReviewPager from './WikiReviewPager';
import WikiVerificationContext from './WikiVerificationContext';
import type { VerifySuggestion } from '../api/paperWiki';
import './WikiMeasurementReview.css';

type Bucket = '待归属' | '待核实' | '已匹配';
type Target = { operation_index: number } | { page_id: string; revision: number };
type Option = { title: string; page_type: string; same_paper: boolean; target: Target };
type Options = { types: Record<string, string>; options: Option[] };
type Suggestion = Omit<VerifySuggestion,'option'> & {option?:Option};
type Row = {
  id: string; claim: WikiClaim; status: Bucket; title: string; label: string; doc: string;
  suggested: string; issue: string; metric: string; value: string; error: string; unit: string;
  condition: string; quote: string;
};

export function measurementBlocked(change: WikiClaimChange) {
  const scope = change.after?.scope;
  return scope?.schema === 'tcode.measurement/v1' && !!(scope.verification_issue || scope.attribution_pending);
}

function toRows(change: WikiClaimChange): Row[] {
  const claim = change.after;
  const s = claim?.scope;
  if (!claim || change.kind !== 'added' || s?.schema !== 'tcode.measurement/v1'
      || claim.origin !== 'configured_entity_extraction') return [];
  const metric = (s.metrics as Record<string, unknown>[])?.[0] || {};
  const measurement = s.measurement as Record<string, unknown> | undefined;
  return [{
    id: change.change_id, claim,
    status: s.verification_issue ? '待核实' : s.attribution_pending ? '待归属' : '已匹配',
    title: String((s.entity as { title?: string })?.title || ''), label: String(s.entity_name || ''),
    doc: String(s.source_doc_id || ''), suggested: String(s.suggested_type || ''),
    issue: String(s.verification_issue || ''), metric: String(metric.metric || ''),
    value: String(measurement?.raw_value ?? metric.value ?? ''), error: String(measurement?.error ?? ''),
    unit: String(metric.unit || ''), condition: String(s.conditions || ''), quote: String(s.source_quote || ''),
  }];
}

const fields = { metric: '指标', value: '实测值', error: '误差', unit: '单位', condition: '条件' } as const;
const keys = Object.keys(fields) as (keyof typeof fields)[];
const buckets: Bucket[] = ['待归属', '待核实', '已匹配'];
const sameGroup = (a: Row, b: Row) => !!a.label && a.label === b.label && a.doc === b.doc;

export default function WikiMeasurementReview(props: {
  proposal: WikiProposal; workspace: string; disabled: boolean; hasSelection: boolean; allowAgent: boolean;
  focusId?: { id: string }; onTypes: () => void; onEvidence: (claim: WikiClaim) => void;
  onRevise: (args: Record<string, unknown>) => Promise<void>;
  onModeChange?: (open: boolean) => void;
}) {
  const rows = createMemo(() => props.proposal.review_model?.operations.flatMap(op => op.claim_changes.flatMap(toRows)) || []);
  const counts = createMemo(() => buckets.map(label => ({ label, n: rows().filter(r => r.status === label).length })));
  const [open, setExpanded] = createSignal(false);
  const setOpen = (next:boolean) => {
    // Capture the article's scroll before inserting the measurement rows.
    props.onModeChange?.(next);
    setExpanded(next);
  };
  const [filter, setFilter] = createSignal<Bucket>('待归属');
  const [page, setPage] = createSignal(0);
  const [size, setSize] = createSignal(5);
  const [checked, setChecked] = createSignal<Row[]>([]);
  const [search, setSearch] = createSignal('');
  const [options, setOptions] = createSignal<Options>();
  const [choice, setChoice] = createSignal<Option>();
  const available = createMemo(() => {
    const chosen = choice();
    const list = options()?.options || [];
    if (!chosen) return list;
    const key = (o: Option) => 'operation_index' in o.target ? 'draft:' + o.target.operation_index :
      o.target.page_id + ':' + o.target.revision;
    // A suggestion may be absent from the current search or returned as a different object.
    const i = list.findIndex(o => key(o) === key(chosen));
    return i < 0 ? [chosen, ...list] : list.map((o, index) => index === i ? chosen : o);
  });
  const [propose, setPropose] = createSignal(false);
  const [suggestion, setSuggestion] = createSignal<Suggestion>();
  const [prefill, setPrefill] = createSignal<VerifyFields>();
  const [checking, setChecking] = createSignal('');
  const [stop, setStop] = createSignal(false);
  const [loading, setLoading] = createSignal(false);
  const [asking, setAsking] = createSignal(false);
  const [error, setError] = createSignal('');
  const [lookupError, setLookupError] = createSignal('');
  const visible = createMemo(() => rows().filter(r => r.status === filter()));
  const current = createMemo(() => visible().slice(page() * size(), (page() + 1) * size()));
  let panel!: HTMLElement;
  let version = 0;
  const select = (items: Row[]) => {
    version++;
    batch(() => {
      setChecked(items); setError(''); setAsking(false); setSuggestion();
      setPrefill(); setChecking(''); setStop(false);
      if (!items.length) { setChoice(); setSearch(''); setPropose(false); }
    });
  };
  const toggle = (row: Row) => {
    const items = checked();
    if (items.includes(row)) select(items.filter(item => item !== row));
    else if (filter() === '待归属' && items.length && sameGroup(items[0], row)) select([...items, row]);
    else { select([]); select([row]); }
  };
  const switchBucket = (next: Bucket) => {
    setFilter(next); setPage(0); select([]);
  };
  createEffect(on(rows, () => {
    switchBucket(counts().find(b => b.n)?.label || '待归属');
    setOpen(false);
  }));
  createEffect(on(() => props.focusId, request => {
    const row = rows().find(r => r.id === request?.id);
    if (!row) return;
    switchBucket(row.status); setOpen(true); setPage(Math.floor(visible().indexOf(row) / size())); select([row]);
    requestAnimationFrame(() => {
      panel?.scrollIntoView({ block: 'start' });
      panel?.querySelector<HTMLInputElement>('input:checked')?.focus({ preventScroll: true });
    });
  }, { defer: true }));
  const lookup = createMemo(() => open() && filter() === '待归属' && checked().length ? search().trim() : null);
  createEffect(() => {
    const q = lookup();
    const p = props.proposal;
    const ws = props.workspace;
    setOptions(); setLookupError(''); setLoading(q !== null);
    if (q === null) return;
    let stale = false;
    const timer = setTimeout(async () => {
      try {
        const result = await reviewAction<Options>(p, ws, 'measurements', { mode: 'options', q });
        if (!stale) setOptions(result);
      } catch (e) {
        if (!stale) setLookupError(e instanceof Error ? e.message : '无法读取候选条目');
      } finally { if (!stale) setLoading(false); }
    }, q ? 230 : 0);
    onCleanup(() => { stale = true; clearTimeout(timer); });
  });
  onCleanup(() => { version++; });
  const ids = () => checked().map(r => r.id);
  const suggest = async () => {
    const token = ++version;
    setAsking(true); setError(''); setSuggestion(); setStop(false);
    try {
      const selectedIds = ids(), n = Math.ceil(selectedIds.length/12);
      const results:Suggestion[]=[];
      for(let i=0;i<n;i++) {
        if (version!==token || stop()) return;
        setChecking('核对中 '+(i+1)+' / '+n);
        results.push(await reviewAction<Suggestion>(props.proposal, props.workspace, 'measurements',
          {mode:'suggest', change_ids:selectedIds.slice(i*12,(i+1)*12)}));
      }
      if (version!==token || stop()) return;
      const first=results[0], calls=results.reduce((sum,s)=>sum+s.calls,0);
      const agrees=results.every(s=>JSON.stringify(s.option?.target)===JSON.stringify(first.option?.target));
      const context=Array.from(new Map(results.flatMap(s=>s.context||[]).map(s=>[JSON.stringify(s),s])).values());
      setSuggestion(agrees?{...first,calls,context}:{calls,context,reason:'各组建议不一致，请分组核对原文。'});
    } catch (e) {
      if (version === token) setError(e instanceof Error ? e.message : '无法获取建议，请手动指定归属。');
    } finally { if (version === token) setAsking(false); }
  };
  const submit = async (form: HTMLFormElement) => {
    const token = version;
    const data = new FormData(form);
    const row = checked()[0];
    const verify = row.status === '待核实';
    const target = propose() ? { title: String(data.get('title') || '').trim(), page_type: data.get('page_type') } : choice()?.target;
    const correction = verify ? Object.fromEntries([...keys, 'quote'].map(k => [k, data.get(k)])) : undefined;
    if (!verify && !target) { setError('请先选择一个目标条目。'); return; }
    const action = verify ? '保存核对结果' : '将 ' + checked().length + ' 条测量归到「' +
      (propose() ? data.get('title') : choice()?.title) + '」' + (!propose() && !choice()?.same_paper ? '（非同篇来源）' : '');
    if (!await confirmAction(action + '？将生成新版提案，不会直接发布。' +
        (props.hasSelection ? '当前审核勾选会清空。' : '')) || version !== token || props.disabled) return;
    setError('');
    try {
      await props.onRevise({ mode: verify ? 'verify' : 'assign', change_ids: ids(), ...(verify ? { correction } : { target }) });
    } catch (e) { if (version === token) setError(e instanceof Error ? e.message : '未能保存，请重试。'); }
  };
  const label = (o: Option) => [o.title, options()?.types[o.page_type] || o.page_type,
    'operation_index' in o.target ? '本提案' : o.same_paper ? '同篇已有' : '其他论文'].join(' · ');
  return <Show when={rows().length}>
    <section ref={panel} class="wm-review" aria-label="测量审核">
      <button type="button" class="wm-toggle" aria-expanded={open()} onClick={() => setOpen(!open())}>
        <strong>{open() ? '‹ 返回结论审核' : '测量审核'}</strong>
        <For each={counts().filter(b => b.n)}>{b => <span data-bucket={b.label}>{b.label} {b.n}</span>}</For>
      </button>
      <Show when={open()}>
        <div class="wm-options" role="group" aria-label="测量状态">
          <For each={counts().filter(b => b.n)}>{b =>
            <button type="button" class="wk-action" aria-pressed={filter() === b.label}
              onClick={() => switchBucket(b.label)}>{b.label} {b.n}</button>
          }</For>
        </div>
        <div class="wm-workspace" data-editing={!!checked().length}>
        <div class="wm-records">
        <div class="wm-list" aria-label={filter() + '测量'}>
          <For each={current()}>{row =>
            <div class="wm-line" data-chosen={checked().includes(row)}>
              <label>
                <Show when={filter() !== '已匹配'}>
                  <input type="checkbox" checked={checked().includes(row)}
                    disabled={props.disabled || (checked().length >= 100 && !checked().includes(row) && sameGroup(checked()[0], row))}
                    onChange={() => toggle(row)} />
                </Show>
                <strong>{row.status === '已匹配' ? row.title : row.label || '未注明对象'}</strong>
                <span>{row.metric} <b>{row.value}{row.error && ' ± ' + row.error} {row.unit}</b></span>
                <span>{row.condition}</span>
              </label>
              <button type="button" onClick={() => props.onEvidence(row.claim)}>原文</button>
            </div>
          }</For>
        </div>
        <WikiReviewPager label="测量" total={visible().length} page={page()} size={size()} move={setPage} resize={setSize} />
        </div>
        <Show when={checked()[0]} keyed fallback={<p class="wm-help">
          {filter() === '已匹配' ? '返回结论审核，选择要发布的测量。' : filter() === '待核实' ?
            '逐条对照原文核实，未核实的数值不会发布。' : '勾选一条测量，可一起处理同篇论文中的同名对象。'}
        </p>}>{row =>
          <form class="wm-editor" onSubmit={e => { e.preventDefault(); void submit(e.currentTarget); }}>
            <div class="wm-options">
              <strong>{row.label || '未注明对象'} · 已选 {checked().length} 条</strong>
              <Show when={row.status === '待归属' && row.label && visible().some(r => sameGroup(row, r) && !checked().includes(r)) && checked().length < 100}>
                <button type="button" onClick={() => select([row, ...visible().filter(r => r !== row && sameGroup(row, r))].slice(0, 100))}>
                  选中同名对象（最多 100 条）
                </button>
              </Show>
              <button type="button" onClick={() => select([])}>取消选择</button>
            </div>
            <Show when={row.status === '待核实'} fallback={<>
              <Show when={row.suggested}><p class="wm-help">原始类型建议：{row.suggested}</p></Show>
              <details>
                <summary>对照摘录</summary>
                <For each={checked()}>{item => <blockquote>{item.quote}</blockquote>}</For>
              </details>
              <div class="wm-options">
                <button class="wk-action" type="button" aria-pressed={!propose()} onClick={() => setPropose(false)}>选择条目</button>
                <button class="wk-action" type="button" aria-pressed={propose()} onClick={() => setPropose(true)}>新建条目</button>
                <Show when={props.allowAgent && !propose()}>
                  <button type="button" class="wm-side" disabled={asking() || props.disabled} onClick={suggest}>
                    {asking() ? checking() : '请 Agent 建议归属 · 最多 '+Math.ceil(checked().length/12)+' 次'}
                  </button>
                  <Show when={asking() && checked().length>12}><button type="button" disabled={stop()} onClick={()=>setStop(true)}>停止后续请求</button></Show>
                </Show>
              </div>
              <Show when={propose()} fallback={<>
                <Show when={props.allowAgent && suggestion()}>{s => <div class="wm-suggestion" role="status">
                  <strong>{s().option?.title || '暂无可靠建议'}</strong> · {s().reason} · {s().calls} 次新请求
                  <WikiVerificationContext sources={s().context}/>
                  <Show when={s().option}>{o =>
                    <button type="button" onClick={() => setChoice(o())}>使用建议</button>
                  }</Show>
                </div>}</Show>
                <input aria-label="搜索已有条目" type="search" maxLength={200} placeholder="搜索本工作区的条目或别名"
                  value={search()} onInput={e => { setSearch(e.currentTarget.value); setChoice(); }} />
                <Show when={options()}>
                  <select aria-label="目标实体" onChange={e => setChoice(available()[Number(e.currentTarget.value)])}>
                    <option value="-1" selected={!choice()}>选择目标条目（{available().length}）</option>
                    <For each={available()}>{(o, i) => <option value={i()} selected={o === choice()}>{label(o)}</option>}</For>
                  </select>
                </Show>
                <Show when={choice()}>{o => <p>归属到：<strong>{label(o())}</strong></p>}</Show>
              </>}>
                <div class="wm-fields">
                  <label>条目名称<input required maxLength={200} name="title" value={row.label} /></label>
                  <label>实体类型<select required name="page_type">
                    <option value="">请选择已启用的类型</option>
                    <For each={Object.entries(options()?.types || {})}>{([id, text]) => <option value={id}>{text}</option>}</For>
                  </select></label>
                </div>
                <button class="wm-type" type="button" onClick={props.onTypes}>没有合适的类型？前往实体类型管理</button>
              </Show>
              <Show when={loading()}><p role="status">正在读取条目…</p></Show>
              <Show when={lookupError()}><p role="alert">{lookupError()}</p></Show>
            </>}>
              <p class="wm-issue">{row.issue}</p>
              <Show when={props.allowAgent}>
                <button type="button" class="wm-side" disabled={asking()||props.disabled} onClick={suggest}>
                  {asking()?checking():'Agent 核对读数 · 最多 1 次'}
                </button>
                <Show when={suggestion()}>{answer=><div class="wm-suggestion" role="status">
                  {answer().reason}
                  <WikiVerificationContext sources={answer().context}/>
                  <Show when={answer().corrections?.[row.id]} fallback={<p>暂无通过原文校验的订正。</p>}>{edit=>
                    <button type="button" onClick={()=>setPrefill(edit())}>填入建议：{edit().metric} {edit().value} {edit().unit}</button>
                  }</Show>
                </div>}</Show>
              </Show>
              <label>原文摘录<textarea name="quote" required rows={2} maxLength={1200} value={prefill()?.quote??row.quote} /></label>
              <div class="wm-fields">
                <For each={keys}>{key =>
                  <label>{fields[key]}<input name={key} required={key === 'value' || key === 'metric'} value={prefill()?.[key]??row[key]} maxLength={1200}/></label>
                }</For>
              </div>
            </Show>
            <Show when={error()}><p role="alert">{error()}</p></Show>
            <div class="wm-options">
              <button class="wk-primary" type="submit" disabled={props.disabled ||
                (row.status === '待归属' && (propose() ? !Object.keys(options()?.types || {}).length : !choice()))}>
                {row.status === '待核实' ? '核实并更新提案' : '确认归属'}
              </button>
              <span class="wm-help">仅更新待审提案</span>
            </div>
          </form>
        }</Show>
        </div>
      </Show>
    </section>
  </Show>;
}
