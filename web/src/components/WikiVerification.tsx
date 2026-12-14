import { createMemo, createSignal, For, Show, onCleanup, onMount } from 'solid-js';
import { verifyWiki, undoVerification, type VerifyBatch, type VerifyFields, type VerifyRow, type VerifyChoice,
  type VerifyScan, type VerifySuggestion } from '../api/paperWiki';
import { openEvidenceLibrary } from '../utils/wikiNavigation';
import { confirmAction } from './FeedbackDialog';
import WikiReviewPager from './WikiReviewPager';
import WikiVerificationContext from './WikiVerificationContext';
import './WikiVerification.css';

const names = { metric:'指标',value:'实测值',error:'误差',unit:'单位',condition:'条件',quote:'原文行或引句' };
const keys = Object.keys(names) as (keyof VerifyFields)[];
const message = (error:unknown) => error instanceof Error ? error.message : '未完成核验，请稍后重试。';
const format = (f:VerifyFields) => [f?.value,f?.error?'± '+f.error:'',f?.unit].filter(Boolean).join(' ');
const location = (r:VerifyRow) => [r.anchor.page?'第 '+r.anchor.page+' 页':'',
  r.anchor.row_index?'行 '+r.anchor.row_index:'',r.anchor.column_index?'列 '+r.anchor.column_index:''].filter(Boolean).join(' · ');
const maxGroup = 12;
type Group = {id:string; rows:VerifyRow[]};
type Plan = {target?:VerifyChoice; fields?:VerifyFields};
export type VerificationDrafts = Map<string,{version:string;plan:Plan}>;
const groupBySource = (rows:VerifyRow[]) => {
  const map = new Map<string,VerifyRow[]>(), groups:Group[]=[];
  for (const r of rows) {
    const list = map.get(r.group) || [];
    list.push(r); map.set(r.group,list);
  }
  for (const [id, list] of map) {
    for (let i=0;i<list.length;i+=maxGroup) {
      const part=list.slice(i,i+maxGroup);
      groups.push({id:JSON.stringify([id, ...part.map(r=>[r.id,r.version])]), rows:part});
    }
  }
  return groups.sort((a,b)=>Number(!!a.rows[0].blocked)-Number(!!b.rows[0].blocked)
    || Number(!!a.rows[0].issue)-Number(!!b.rows[0].issue) || b.rows.length-a.rows.length);
};

export default function WikiVerification(props:{
  workspace:string; onChanged:()=>void; onEvidence:(id:string)=>void;
  drafts:VerificationDrafts; active:boolean;
  focus?:string; onAll:()=>void; onBack?:()=>void;
  onReviewPending?:()=>void;
}) {
  const [report,setReport] = createSignal<VerifyScan>();
  const [filter,setFilter] = createSignal<'pending'|'history'>('pending');
  const [query,setQuery] = createSignal('');
  const [page,setPage] = createSignal(0), [size,setSize] = createSignal(5);
  const [answers,setAnswers] = createSignal<Record<string,VerifySuggestion>>({});
  const [plan,setPlan] = createSignal<Record<string,Plan>>({});
  const [selected,setSelected] = createSignal<Set<string>>(new Set());
  const [budget,setBudget] = createSignal(3);
  const [error,setError] = createSignal('');
  const [status,setStatus] = createSignal('');
  const [undo,setUndo] = createSignal<VerifyBatch>();
  const [dialog,setDialog] = createSignal(false);
  const [busy,setBusy] = createSignal<'review'|'read'|'write'|''>('');
  const [stop,setStop] = createSignal(false);
  const rows = () => report()?.items || [];
  const matching = createMemo(()=>rows().filter(r=>r.pending===(filter()==='pending') &&
    [r.label,r.title,r.fields.metric,r.issue,r.statement].join(' ').toLowerCase().includes(query().trim().toLowerCase())));
  const groups = createMemo(()=>groupBySource(matching()));
  const shown = createMemo(()=>groups().slice(page()*size(),(page()+1)*size()));
  const policy = () => report()?.policy;
  const canAsk = () => policy()?.mode!=='manual';
  const chosen = createMemo(()=>rows().filter(r=>selected().has(r.id)));
  const ready = createMemo(()=>matching().filter(r=>!plan()[r.id] && r.direct && r.choice && policy()?.mode==='auto' &&
    policy()?.types.includes(r.choice.page_type)).slice(0,100));
  // Only group suggestions explicitly named in the source. Do not clobber user edits.
  const suggested = createMemo(()=>{
    const map=new Map<string,VerifyChoice>();
    for (const g of groups()) {
      const a=answers()[g.id];
      if (!a?.named_in_sources || !a.option) continue;
      for(const r of g.rows) if(!r.choice&&!plan()[r.id]&&!r.issue&&r.pending) map.set(r.id,a.option);
    }
    return map;
  });
  const exact = createMemo(()=>matching().filter(r=>(r.choice || suggested().has(r.id)) && !r.issue && !r.blocked &&
    !plan()[r.id]?.target && !selected().has(r.id)).slice(0,Math.max(0,100-selected().size)));
  function previewMatches() {
    const list=exact(), options=suggested();
    for(const r of list) if(options.has(r.id)) edit(r,{target:options.get(r.id)});
    select(list,true);setDialog(true);
  }
  const todo = createMemo(()=>groups().filter(g=>!g.rows[0].blocked && !answers()[g.id] &&
    !g.rows.every(r=>r.choice && !r.issue)));
  const owner = (r:VerifyRow) => plan()[r.id]?.target ?? r.choice;
  const fields = (r:VerifyRow) => plan()[r.id]?.fields ?? r.fields;
  const valid = (r:VerifyRow) => !r.blocked && (!r.pending || !!owner(r)) &&
    (!r.issue || !!(fields(r).metric.trim() && fields(r).value.trim() && fields(r).quote.trim())) &&
    (!r.must_edit || keys.some(k=>fields(r)[k].trim()!==r.fields[k].trim()));
  const signal = new AbortController();
  onCleanup(()=>signal.abort());
  function restore(data:VerifyScan) {
    const edits:Record<string,Plan>={};
    let expired=0;
    for(const row of data.items) {
      const d=props.drafts.get(row.id);
      if(!d)continue;
      const target=d.plan.target?.target;
      if(row.blocked || row.version!==d.version || (target && !data.options[row.doc_id]?.some(o=>
        o.target.page_id===target.page_id && o.target.revision===target.revision))) {
        props.drafts.delete(row.id);expired++;continue;
      }
      edits[row.id]=d.plan;
    }
    if(expired)setStatus('原文或条目已变化，'+expired+' 条旧草稿未套用，请重新核对。');
    return edits;
  }
  let root!:HTMLDivElement;
  function select(list:VerifyRow[], yes:boolean) {
    const next = new Set(selected());
    for (const r of list) {
      if (!yes) next.delete(r.id);
      else if (valid(r) && next.size<100) next.add(r.id);
    }
    setSelected(next);
  }
  function reset() {
    setSelected(new Set<string>()); setDialog(false); setPage(0);
  }
  function edit(r:VerifyRow, newValues:Plan) {
    setPlan(p=>({...p,[r.id]:{...p[r.id],...newValues}}));
    props.drafts.set(r.id,{version:r.version,plan:plan()[r.id]});
    if(!valid(r)) select([r],false);
  }
  async function load(cursor='') {
    setBusy('read'); setError('');
    try {
      const data = await verifyWiki(props.workspace,'scan',{cursor,claim_id:props.focus || undefined},signal.signal);
      if(signal.signal.aborted) return;
      if(props.focus && data.items[0]) setFilter(data.items[0].pending?'pending':'history');
      setReport(prev=>!cursor || !prev ? data : {...data,checked:prev.checked+data.checked,
        options:{...prev.options,...data.options},items:[...prev.items,...data.items]});
      if(!cursor) {reset();setAnswers({});}
      setPlan(p=>({...cursor?p:{},...restore(data)}));
    } catch(e) { if(!signal.signal.aborted) setError(message(e)); }
    finally {setBusy('');}
  }
  onMount(()=>void load());
  async function run(targets:Group[]) {
    if(!targets.length || busy() || !canAsk()) return;
    setBusy('review');setStop(false);setError('');
    let done=0,calls=0,hits=0,tokens=0;
    for (const group of targets) {
      if (stop() || signal.signal.aborted || !props.active) break;
      setStatus('正在核对 '+(done+1)+' / '+targets.length+' 组 · 已请求 '+calls+' 次');
      try {
        const a = await verifyWiki(props.workspace,'suggest',{
          items:group.rows.map(({id,version})=>({id,version}))
        },signal.signal);
        if(signal.signal.aborted) return;
        setAnswers(old=>({...old,[group.id]:a}));
        done++; calls+=a.calls; tokens+=a.tokens||0; hits+=Number(!!a.cached);
      } catch(e) { if(!signal.signal.aborted)setError(message(e)); break; }
    }
    setStatus((stop()?'已停止 · ':'')+'已核对 '+done+' 组 · 完成 '+calls+' 次模型请求 · 复用 '+hits+' 组'+(tokens?' · '+tokens+' tokens':''));
    setBusy('');
  }
  async function commit(list:VerifyRow[],automatic=false) {
    if (!list.length || busy() || !list.every(valid)) return;
    if (!await confirmAction(automatic?'只会归属原文明确点名的同篇实体，不更改数值。':'将保存修订前后的版本，保留原证据和引用编号。',
      {title:'确认修订 '+list.length+' 条测量？',confirmLabel:'确认修订'}) || signal.signal.aborted) return;
    setBusy('write'); setError('');
    try {
      const decisions=list.map(r=>({id:r.id,version:r.version,target:r.pending?(automatic?r.choice:owner(r))?.target:undefined,
        correction:r.issue?fields(r):undefined,policy_version:policy()?.version}));
      const result=await verifyWiki(props.workspace,'apply',{decisions,confirmed:true,automatic});
      for(const row of list) props.drafts.delete(row.id);
      if(signal.signal.aborted) return;
      setUndo(result);setStatus('已修订 '+result.count+' 条，已保存到审核历史。');
      props.onChanged();await load();
    } catch(e) {setError(message(e));}
    finally {setBusy('');}
  }
  async function revert() {
    const last=undo();
    if(!last||busy()||!await confirmAction('恢复修订前的归属和读数？已产生后续修改的批次不会被覆盖。')
        ||signal.signal.aborted) return;
    setBusy('write');
    try {
      await undoVerification(props.workspace,last);
      if(signal.signal.aborted)return;
      setUndo(undefined);setStatus('已恢复修订前的版本。');props.onChanged();await load();
    }catch(e) { setError(message(e)); } finally { setBusy(''); }
  }
  function GroupView(p:{group:Group}) {
    const list = p.group.rows, first=list[0];
    const answer = () => answers()[p.group.id];
    const options=()=>report()?.options[first.doc_id]||[];
    const applyGroupTarget = (id:string)=>{
      const target=options().find(o=>o.target.page_id===id);
      if(target) for(const r of list) edit(r,{target});
    };
    const [expanded,setExpanded]=createSignal(!!props.focus);
    const take = () => {
      const a = answer();
      if(!a) return;
      for (const r of list) {
        if(r.pending && a.option && !owner(r)) edit(r,{target:a.option});
        if(a.corrections?.[r.id] && !plan()[r.id]?.fields) edit(r,{fields:a.corrections[r.id]});
      }
      setExpanded(true);
    };
    const count = ()=>list.filter(r=>selected().has(r.id)).length;
    return <article class="wv-group">
      <button class="wv-summary" type="button" aria-expanded={expanded()} onClick={()=>setExpanded(!expanded())}>
        <span class="wv-arrow" aria-hidden="true">›</span>
        <span><strong>{first.label||'未注明对象'}</strong> · {list.length} 条
          <small>{first.title} {first.anchor.page?' · 第 '+first.anchor.page+' 页':''}</small>
        </span>
        <span class="wv-state" classList={{'wv-warn':!!first.blocked || !!first.issue}}>
          {count()?'已选 '+count():first.blocked?'检查来源':list.some(r=>plan()[r.id])?'未提交':answer()?'建议已返回':first.issue?'核对读数':first.choice?'原文匹配':'待归属'}
        </span>
      </button>
      <Show when={expanded() || answer()}>
        <div class="wv-reading">
        <Show when={first.blocked}><p class="wv-warn">{first.blocked}</p></Show>
        <Show when={answer()}>{res=>
          <div class="wv-reason">
            <strong>{res().option?'建议归属：'+res().option?.title : (Object.keys(res().corrections||{}).length?'有订正建议':'仍需人工判断')}</strong>
            <p>{res().reason}</p>
            <WikiVerificationContext sources={res().context}/>
            <Show when={res().option||Object.keys(res().corrections||{}).length}>
              <button type="button" class="we-link" onClick={take}>填入建议</button>
            </Show>
          </div>}
        </Show>
        <Show when={expanded()}>
          <div class="we-line">
            <Show when={first.pending && !first.blocked}>
              <label>归属到
                <select aria-label={'为'+first.label+'选择同篇实体'} disabled={!!busy()}
                  onChange={e=>applyGroupTarget(e.currentTarget.value)} value={owner(first)?.target.page_id||''}>
                  <option value="" disabled>{options().length?'选择同篇实体':'未找到同篇实体'}</option>
                  <For each={options()}>{opt=>
                    <option value={opt.target.page_id} selected={owner(first)?.target.page_id===opt.target.page_id}>
                      {opt.title} · {opt.type_label||opt.page_type}
                    </option>
                  }</For>
                </select>
              </label>
            </Show>
            <Show when={!first.blocked && canAsk() && !answer() && (first.issue || !first.choice)}>
              <button class="we-link" disabled={!!busy()} onClick={()=>void run([p.group])}>Agent 核对本组</button>
            </Show>
            <Show when={!first.issue && list.length>1 && list.every(valid)}>
              <label class="wv-pick"><input type="checkbox" checked={count()===list.length} disabled={!!busy()}
                onChange={e=>select(list,e.currentTarget.checked)}/>本组全选</label>
            </Show>
          </div>
          <For each={list}>{r=>
            <div class="wv-row">
              <div class="we-count">
                <label class="wv-pick">
                  <input type="checkbox" disabled={!!busy()||!valid(r)} checked={selected().has(r.id)}
                    onChange={e=>select([r],e.currentTarget.checked)}/>
                  <strong>{r.fields.metric} {format(r.fields)}</strong>
                </label>
                <button class="we-link" type="button" onClick={()=>props.onEvidence(r.id)}>{location(r)||'查看原文'} ↗</button>
              </div>
              <Show when={r.issue}><p class="wv-warn">{r.issue}</p></Show>
              <Show when={r.fields.quote}><blockquote>{r.fields.quote}</blockquote></Show>
              <Show when={r.issue && !r.blocked}>
                <details class="wv-edit">
                  <summary>{r.must_edit?'按原文订正后可勾选':'按原文订正'}</summary>
                  <div class="wv-fields">
                    <For each={keys}>{key=>
                      <label>{names[key]}
                        <Show when={key!=='quote'} fallback={<textarea rows={2} value={fields(r)[key]} maxLength={1200}
                          onInput={e=>edit(r,{fields:{...fields(r),[key]:e.currentTarget.value}})}/>}>
                          <input value={fields(r)[key]} maxLength={500}
                            onInput={e=>edit(r,{fields:{...fields(r),[key]:e.currentTarget.value}})}/>
                        </Show>
                      </label>
                    }</For>
                  </div>
                </details>
              </Show>
              <Show when={r.pending && owner(r)}><small>归属 → {owner(r)?.title}</small></Show>
              <Show when={fields(r)!==r.fields}><p>订正为 <strong>{fields(r).metric} {format(fields(r))}</strong>　{fields(r).condition}</p></Show>
              <Show when={plan()[r.id]}>
                <button type="button" class="we-link" disabled={!!busy()} onClick={()=>{
                  props.drafts.delete(r.id);select([r],false);
                  setPlan(p=>{const next={...p};delete next[r.id];return next;});
                }}>还原本条</button>
              </Show>
            </div>
          }</For>
          <Show when={first.blocked || (first.pending&&!options().length)}>
            <button class="we-link" onClick={()=>openEvidenceLibrary({workspace:props.workspace,docId:first.doc_id,origin:'wiki'})}>查看论文来源 ↗</button>
          </Show>
        </Show>
        </div>
      </Show>
    </article>;
  }

  const count=(pending:boolean)=>rows().filter(r=>r.pending===pending).length;
  return <main class="we-center wv-screen" aria-label="测量核验">
    <div class="wv-scroll tcode-scrollbar" ref={root} hidden={dialog()}>
    <div class="we-body">
      <div class="we-heading">
        <Show when={props.focus}><h2>核验当前测量</h2></Show>
        <Show when={props.onBack}><button class="we-link" disabled={!!busy()} onClick={()=>props.onBack?.()}>返回原条目</button></Show>
        <Show when={!props.focus} fallback={
          <button class="we-link" disabled={!!busy()} onClick={props.onAll}>查看全部核验</button>}>
        <div class="we-modes" role="group" aria-label="测量队列">
          <For each={['pending','history'] as const}>{key=>
            <button disabled={!!busy()} aria-pressed={filter()===key} onClick={()=>{setFilter(key);reset();setQuery('');}}>
              {key==='pending'?'待归属':'历史复查'} · {count(key==='pending')}
            </button>
          }</For>
        </div>
        </Show>
        <Show when={!props.focus && count(filter()==='pending')>5}><input type="search" aria-label="搜索待核验记录" placeholder="对象、指标或疑点" value={query()}
          disabled={!!busy()} onInput={e=>{setQuery(e.currentTarget.value);reset();}}/></Show>
      </div>
      <Show when={filter()==='history'}><p class="wv-lead">已归属的记录未通过新版检查，不代表原结论错误。</p></Show>
      <div class="wv-tools">
        <Show when={!props.focus}><span class="wv-scope">已发布条目</span></Show>
        <span class="wv-total" title={'本地已检查 '+(report()?.checked||0)+' 条，不调用模型。按同篇、同表、同对象分组。'}>
          {groups().length} 组 · {matching().length} 条
        </span>
        <Show when={canAsk() && (todo().length || busy()==='review')}>
          <Show when={busy()!=='review'} fallback={
            <button class="we-link" disabled={stop()} onClick={()=>setStop(true)}>{stop()?'本组完成后停止':'停止后续请求'}</button>}>
            <label>最多
              <select value={budget()} aria-label="本次模型请求上限" onChange={e=>setBudget(Number(e.currentTarget.value))}>
                <For each={[1,3,5]}>{n=><option value={n} selected={n===budget()}>{n} 次</option>}</For>
              </select>
            </label>
            <button disabled={!!busy()} class="wk-primary" onClick={()=>void run(todo().slice(0,budget()))}>
              Agent 核对 {Math.min(todo().length,budget())} 组
            </button>
          </Show>
        </Show>
      </div>
      <Show when={busy()==='read' || status() || undo()}>
        <div class="we-status" role="status">
          {busy()==='read'?'正在读取已发布记录…':status()}　
          <Show when={undo()}><button class="we-link" disabled={!!busy()} onClick={()=>void revert()}>撤销最近修订</button></Show>
        </div>
      </Show>
      <Show when={error()}><p role="alert" class="we-alert">{error()}　
        <button class="we-link" disabled={!!busy()} onClick={()=>void load()}>刷新</button></p></Show>
      <Show when={ready().length && !selected().size} fallback={
        <Show when={exact().length>1}>
          <button class="we-link" disabled={!!busy()} onClick={previewMatches}>
            {suggested().size?'一起预览原文与 Agent 建议':'一起预览原文匹配项'} · {exact().length}
          </button>
        </Show>}>
        <div class="we-count">
          <button class="we-link" disabled={!!busy()} onClick={()=>void commit(ready(),true)}>归属原文唯一匹配项 · {ready().length}</button>
        </div>
      </Show>
      <For each={shown()} fallback={<Show when={!busy() && report()}>
        <div class="we-empty">
          <Show when={!props.focus && !query().trim() && !rows().length && !report()?.cursor}
            fallback="当前没有符合条件的测量。">
            已发布条目中暂无需要核验的测量。
            <Show when={props.onReviewPending}>
              <p>未发布的测量请在提案中审核。</p>
              <button class="we-link" onClick={()=>props.onReviewPending?.()}>查看待审核提案 →</button>
            </Show>
          </Show>
        </div>
      </Show>}>
        {group=><GroupView group={group}/>}
      </For>
      <WikiReviewPager total={groups().length} size={size()} label="测量组" page={page()}
        move={index=>{setPage(index);root.scrollTop=0;}} resize={setSize}/>
      <Show when={report()?.cursor}>{cursor=>
        <button disabled={!!busy()} class="we-link" onClick={()=>void load(cursor())}>检查下一批已发布记录</button>
      }</Show>
    </div>
    </div>
      <Show when={chosen().length}>
        <section class="wv-preview" aria-label="修订预览" data-expanded={dialog()}>
          <Show when={dialog()}>
            <div class="we-count"><strong>核对修订 · {chosen().length} 条</strong>
              <button class="we-link" disabled={!!busy()} onClick={()=>setDialog(false)}>返回调整</button>
            </div>
            <Show when={error()}><p role="alert" class="we-alert">{error()}</p></Show>
            <div class="wv-changes tcode-scrollbar">
              <For each={chosen()}>{row=>
                <p><strong>{row.title}<Show when={row.pending}> → {owner(row)?.title}</Show></strong>
                  <br/>{row.fields.metric} {format(row.fields)} {row.fields.condition}
                  <button class="we-link" onClick={()=>props.onEvidence(row.id)}>{location(row)||'查看原文'} ↗</button>
                  <Show when={row.pending && !row.choice}><small>{row.fields.quote}</small></Show>
                  <Show when={row.issue}>
                    <br/>订正为 <strong>{fields(row).metric} {format(fields(row))} {fields(row).condition}</strong>
                    <small>{fields(row).quote}</small>
                  </Show>
                </p>
              }</For>
            </div>
          </Show>
          <div class="we-count">
            <button class="we-link" disabled={!!busy()} onClick={()=>{setSelected(new Set<string>());setDialog(false);}}>取消选择</button>
            <button class="wk-primary" disabled={!!busy()} onClick={()=>dialog()?void commit(chosen()):setDialog(true)}>
              {dialog()?'确认修订':'预览修订'} · {chosen().length}
            </button>
          </div>
        </section>
      </Show>
  </main>;
}
