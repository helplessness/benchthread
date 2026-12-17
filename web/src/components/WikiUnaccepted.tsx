import { createEffect, createMemo, createSignal, For, on, onCleanup, onMount, Show } from 'solid-js';
import { listWikiPages, reviewAction, searchWikiPages, type WikiClaim, type WikiClaimChange,
  type WikiPage, type WikiProposal } from '../api/paperWiki';
import { StudioGlyph } from './StudioGlyph';
import WikiMenu from './WikiMenu';
import WikiReviewPager from './WikiReviewPager';

export type Decision = 'adopt' | 'ignore' | 'restore' | 'clear' | 'restore_all' | 'undo_clear' | 'retry_held';
type Args = Record<string, unknown>;
type Decide = (p: WikiProposal, action: Decision, args?: Args) => Promise<boolean>;

function reason(value?: string) {
  if (value?.startsWith('需人工核对非逐字摘录或变更。') || value==='原文未能充分支持这段转述') return '转述尚未核实';
  if (value==='已按原文修订，待确认。') return '修订后仍未得到明确判断';
  return value || '尚未核实';
}

export function counts(p: WikiProposal) {
  const d = p.disposition;
  return d ? {
    count: (p.review_model?.change_count || 0) - d.ignored.length - Object.keys(d.accepted).length,
    ignored: d.ignored.length, version: d.version,
  } : p.unaccepted;
}

type Target = Pick<WikiPage, 'page_id' | 'revision' | 'page_type' | 'title'>;
type DestinationOptions = {options: {title: string; type_label: string; target: Pick<Target, 'page_id' | 'revision'>}[]};

// Only fetch destinations on demand. Selecting a result binds its revision too.
function Destination(props: {
  workspace: string; required: boolean; title: string; type?: string; item: WikiProposal;
  onChange: (page?: Target) => void;
}) {
  const [open, setOpen] = createSignal(props.required);
  const [query, setQuery] = createSignal('');
  const [hits, setHits] = createSignal<Target[]>([]);
  const [chosen, setChosen] = createSignal<Target>();
  const [loading, setLoading] = createSignal(true);
  const [error, setError] = createSignal(false);
  createEffect(() => {
    if (!open() || chosen()) return;
    const text = query().trim(), workspace = props.workspace, type = props.type;
    let stale = false;
    setLoading(true); setError(false); setHits([]);
    const timer = window.setTimeout(async () => {
      try {
        const rows = props.required ? (await reviewAction<DestinationOptions>(props.item, workspace,
          'measurements', {mode:'options', q:text})).options.map(o=>({...o.target, title:o.title, page_type:o.type_label})) :
          text ? (await searchWikiPages(text, workspace, false, undefined,'canonical',type)).hits :
          (await listWikiPages({workspaceId: workspace, pageType:type, status:'canonical', limit:30})).pages;
        if (!stale) setHits(rows);
      } catch { if (!stale) setError(true); }
      finally { if (!stale) setLoading(false); }
    }, text ? 220 : 0);
    onCleanup(() => { stale=true; window.clearTimeout(timer); });
  });
  const choose = (p?: Target) => { setChosen(p); props.onChange(p); };
  return <details class="wr-destination" open={open()} onToggle={e=>setOpen(e.currentTarget.open)}>
    <summary data-hint={chosen()?.title || props.title}>{props.required && !chosen() ? '请选择归属条目' : '归属：'+(chosen()?.title || props.title)}</summary>
    <Show when={chosen()} fallback={<>
      <input type="search" aria-label="搜索归属条目" placeholder="搜索已有条目" value={query()}
        onInput={e=>setQuery(e.currentTarget.value)}/>
      <div class="wr-targets tcode-scrollbar">
        <For each={hits()} fallback={<small role="status">{loading()?'正在查找…':error()?'查找失败，请重试':'没有匹配条目'}</small>}>
          {page=><button type="button" onClick={()=>choose(page)}>{page.title} <span>{page.page_type}</span></button>}
        </For>
      </div>
    </>}>
      <button class="wk-action" type="button" onClick={()=>choose()}>重新选择</button>
    </Show>
  </details>;
}

const fields = { metric: '指标', value: '实测值', error: '误差', unit: '单位', condition: '条件', quote: '对应原文' };
const keys = Object.keys(fields) as (keyof typeof fields)[];

function Correction(props: {
  claim: WikiClaim; workspace: string; title: string; busy: boolean; item: WikiProposal;
  onClose: () => void; onSubmit: (args: Args) => void;
}) {
  const scope = props.claim.scope || {};
  const measurement = scope.schema === 'tcode.measurement/v1';
  const locked = measurement || !!(scope.metrics as unknown[])?.length;
  const pending = measurement && !!scope.attribution_pending;
  const issue = measurement && !!scope.verification_issue;
  const metric = (scope.metrics as Record<string, unknown>[])?.[0] || {};
  const raw = scope.measurement as Record<string, unknown> | undefined;
  const initial = {metric:metric.metric, value:raw?.raw_value ?? metric.value, error:raw?.error, unit:metric.unit,
    condition:scope.conditions, quote:scope.source_quote};
  const [target,setTarget] = createSignal<Target>();
  const [text,setText] = createSignal(props.claim.statement);
  let form!: HTMLFormElement;
  onMount(()=>form.querySelector<HTMLElement>('textarea,input,button')?.focus({preventScroll:true}));
  return <form class="wr-correction" ref={form} onSubmit={e=>{
    e.preventDefault();
    const page = target(), data = new FormData(e.currentTarget);
    props.onSubmit({
      statement:measurement ? undefined : text().trim(),
      correction:issue ? Object.fromEntries(keys.map(k=>[k,String(data.get(k) ?? '').trim()])) : undefined,
      target:page ? {page_id:page.page_id,revision:page.revision} : undefined,
    });
  }}>
    <fieldset disabled={props.busy}>
      <Show when={!locked} fallback={<p>{text()}</p>}>
        <label>结论<textarea rows={3} required maxlength={2000} value={text()} onInput={e=>setText(e.currentTarget.value)}/></label>
      </Show>
      <Show when={issue}>
        <div class="wr-correction-fields">
          <For each={keys}>{key=>
            <label>{fields[key]}<Show when={key==='quote'} fallback={
              <input type="text" name={key} maxlength={1200} required={['metric','value'].includes(key)} value={String(initial[key] ?? '')}/>
            }><textarea name={key} rows={3} maxlength={1200} required value={String(initial[key] ?? '')}/></Show></label>
          }</For>
        </div>
      </Show>
      <Show when={!locked || pending}>
        <Destination item={props.item} workspace={props.workspace} title={props.title} onChange={setTarget} required={pending}
          type={!pending && props.claim.origin==='configured_entity_extraction' ? String(scope.entity_type || '') : undefined}/>
      </Show>
      <div class="wr-row-tools">
        <button class="wk-action" type="button" onClick={props.onClose}>取消</button>
        <button class="wk-primary" type="submit" disabled={!text().trim() || pending && !target()}
          data-hint="仅将这一条写入 Wiki，保留原证据与修改记录">确认入库</button>
      </div>
    </fieldset>
  </form>;
}

type Controls = {
  item: WikiProposal; busy: boolean; allowAgent: boolean; decide: Decide;
  onUndo?: () => void;
};

export function RemainderActions(props: Controls & { expanded?: boolean; toggle?: () => void }) {
  const count = () => counts(props.item)?.count || 0;
  const ignored = () => counts(props.item)?.ignored || 0;
  return <div class="wr-row-tools">
    <Show when={count() && props.allowAgent}>
      <button type="button" class="wk-action wr-retry" disabled={props.busy}
        data-hint={'只复核这 '+count()+' 条，核实后自动入库。点击查看范围和费用提示'}
        onClick={()=>void props.decide(props.item,'retry_held')}>
        <StudioGlyph name="review" size={16}/>Agent 再次处理
      </button>
    </Show>
    <Show when={props.toggle && (count() || ignored() || props.expanded)}>
      <button type="button" class="wk-action" aria-expanded={props.expanded}
        data-hint={props.expanded?'收起未采纳记录':'查看原因、核对来源或恢复已忽略记录'}
        onClick={()=>props.toggle?.()}>{props.expanded?'收起':'查看详情'}</button>
    </Show>
    <Show when={count() || ignored() || props.onUndo}>
      <WikiMenu label="本批更多操作" compact>
        <Show when={count()}>
          <button type="button" disabled={props.busy}
            onClick={()=>void props.decide(props.item,'clear')}>清空未采纳 · {count()} 条</button>
        </Show>
        <Show when={ignored()}>
          <button type="button" disabled={props.busy}
            onClick={()=>void props.decide(props.item,'restore_all')}>恢复全部已忽略 · {ignored()} 条</button>
        </Show>
        <Show when={props.onUndo}>
          <button type="button" class="wr-undo" disabled={props.busy}
            data-hint="归档新增条目，恢复更新前的版本" onClick={()=>props.onUndo?.()}>撤销本次入库</button>
        </Show>
      </WikiMenu>
    </Show>
  </div>;
}

export default function WikiUnaccepted(props: Controls & {
  workspace: string; latest: boolean; onClose: () => void; onEvidence: (claim: WikiClaim) => void;
}) {
  const [ignored,setIgnored] = createSignal(false);
  const [editing,setEditing] = createSignal('');
  const [choice,setChoice] = createSignal('');
  const [query,setQuery] = createSignal('');
  const info = () => props.item.disposition!;
  const hidden = createMemo(()=>new Set(info().ignored));
  const visible = (change: WikiClaimChange) => !info().accepted[change.change_id] &&
    hidden().has(change.change_id) === ignored();
  const remaining = () => counts(props.item)!.count;
  const startEdit = (id='') => { setChoice(''); setEditing(id); };
  let panel!: HTMLElement;
  // A decision replaces the item object. Only a new batch should reset the reader.
  const batchId = createMemo(()=>props.item.proposal_id);
  createEffect(on(batchId, ()=>{
    setIgnored(!remaining()); startEdit(); setQuery('');
    requestAnimationFrame(()=>{
      if(!panel?.isConnected)return;
      const list=panel.closest('.wr-queue-list');
      if(list && panel.getBoundingClientRect().top<list.getBoundingClientRect().top)
        list.scrollTop=0;
      panel.querySelector<HTMLElement>('input[type=search],summary')?.focus({preventScroll:true});
    });
  }));
  const filtered = (title:string, changes:WikiClaimChange[]) => {
    const text = query().trim().toLowerCase();
    return changes.filter(c=>visible(c) && (!text || title.toLowerCase().includes(text)
      || (c.after || c.before)?.statement.toLowerCase().includes(text)));
  };
  const rows = createMemo(()=>(props.item.review_model?.operations || []).map(op=>filtered(op.title,op.claim_changes)));
  const total = () => rows().reduce((n,group)=>n+group.length,0);
  const switchTab = (next:boolean) => {setIgnored(next); setQuery(''); startEdit();};
  return <section class="wr-held" aria-label="未采纳记录" ref={panel} tabindex="-1"
    onKeyDown={e=>{
      if(e.key==='Escape' && !e.isComposing && !props.busy && editing()){
        e.preventDefault();e.stopPropagation();startEdit();
      }
    }}>
    <Show when={!props.latest}>
      <header>
        <strong>历史记录</strong>
        <RemainderActions {...props}/>
        <button class="wk-action" type="button" onClick={props.onClose}>关闭</button>
      </header>
    </Show>
    <div class="wr-held-filters">
      <button type="button" class="wk-action" aria-pressed={!ignored()} onClick={()=>switchTab(false)}>
        未采纳 {remaining()}
      </button>
      <Show when={hidden().size || ignored()}>
        <button type="button" class="wk-action" aria-pressed={ignored()} onClick={()=>switchTab(true)}>
          已忽略 {hidden().size}
        </button>
      </Show>
      <Show when={query() || (ignored()?hidden().size:remaining())>10}>
        <input type="search" aria-label="筛选未采纳记录" placeholder="查找条目或结论" value={query()}
          onInput={e=>{setQuery(e.currentTarget.value);startEdit();}}/>
      </Show>
    </div>
    <Show when={!total()}>
      <p role="status">{query()?'没有匹配的记录':ignored()?'没有已忽略的结论':'没有未采纳的结论'}</p>
    </Show>
    <For each={props.item.review_model?.operations}>{(op,index)=>{
      const [open,setOpen]=createSignal(false);
      const [page,setPage]=createSignal(0);
      const group=()=>rows()[index()] || [];
      const current=()=>Math.min(page(),Math.max(0,Math.ceil(group().length/10)-1));
      createEffect(on([query,ignored],()=>setPage(0)));
      return <Show when={group().length}>
        <details open={!!query().trim() || open()} onToggle={e=>setOpen(e.currentTarget.open)}>
          <summary class="wr-group-title" data-hint={op.title}>
            <span>{op.title}</span><b> · {group().length}</b>
          </summary>
          <Show when={open()}>
            <WikiReviewPager compact label="未采纳结论" total={group().length} page={current()} size={10} move={setPage}/>
            <For each={group().slice(current()*10,(current()+1)*10)}>{change=>{
              const claim = (change.after || change.before)!;
              const id = change.change_id;
              const conflict = () => props.item.source_review?.conflicts?.find(g=>g.claim.claim_id===change.claim_key);
              const edit = () => editing()===id;
              const selected = () => edit() && choice() && choice()!=='current'
                ? conflict()?.alternatives.find(a=>a.id===choice())?.claim || claim : claim;
              const submit = async (args: Args) => {
                if(await props.decide(props.item,'adopt',{...args, change_id:id,choice:choice() || undefined}))startEdit();
              };
              return <article>
                <Show when={!edit() || !!conflict() && !choice()}><p>{claim.statement}</p></Show>
                <small>{edit() && selected().scope?.verification_issue ? String(selected().scope?.verification_issue) :
                  reason(info().reasons[id] || props.item.hold_reasons?.[change.claim_key])}</small>
                <div class="wr-row-tools">
                  <Show when={selected().evidence_ids?.length}>
                    <button class="wk-action wr-evidence" data-hint="在侧栏中查看原文和证据"
                      onClick={()=>props.onEvidence(selected())}>查看来源</button>
                  </Show>
                  <Show when={ignored()} fallback={
                    <Show when={!edit()} fallback={
                      <Show when={conflict() && !choice()}><button class="wk-action" onClick={()=>startEdit()}>取消</button></Show>
                    }>
                      <Show when={change.kind==='added' && claim.evidence_ids?.length}>
                        <button class="wk-action" disabled={props.busy} data-hint="核对并编辑这一条，确认后才入库"
                          onClick={()=>startEdit(id)}>修正并入库</button>
                      </Show>
                      <button class="wk-action" disabled={props.busy} data-hint="移至已忽略，Agent 不再处理，可恢复"
                        onClick={()=>void props.decide(props.item,'ignore',{change_id:id})}>忽略</button>
                    </Show>
                  }>
                    <button class="wk-action" disabled={props.busy} data-hint="移回未采纳，不会直接入库"
                      onClick={()=>void props.decide(props.item,'restore',{change_id:id})}>恢复</button>
                  </Show>
                </div>
                <Show when={edit()}>
                  <Show when={conflict()}>{group=>
                    <label class="wr-versions">核对原文版本
                      <select value={choice()} onChange={e=>setChoice(e.currentTarget.value)}>
                        <option value="">请选择</option>
                        <option value="current">当前 · {claim.statement}</option>
                        <For each={group().alternatives}>{(alt,i)=>
                          <option value={alt.id}>版本 {i()+2} · {alt.claim.statement}</option>
                        }</For>
                      </select>
                    </label>
                  }</Show>
                  <Show when={(!conflict() || !!choice()) && selected()} keyed>{candidate=>
                    <Correction item={props.item} workspace={props.workspace} title={op.title} claim={candidate} busy={props.busy}
                      onSubmit={args=>void submit(args)} onClose={()=>startEdit()}/>
                  }</Show>
                </Show>
              </article>;
            }}</For>
          </Show>
        </details>
      </Show>;
    }}</For>
  </section>;
}
