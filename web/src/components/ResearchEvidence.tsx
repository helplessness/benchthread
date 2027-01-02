import {For, Show, createEffect, createSignal, lazy, onCleanup} from 'solid-js';
import {localTime, projectPath} from '../api/researchControl';
import {workspaceQuery} from '../api/research';
import type {FollowUp} from '../api/researchDecision';
import {shortVersion, type Investigation, type MethodPlan, type PaperRef, type Supplement} from '../api/researchStudy';
import ResearchDialog from './ResearchDialog';

const Library = lazy(()=>import('./WikiPdfDrawer'));
type PaperScope={ws?:string;project:string;question:string;revision?:number};
const stance:Record<string,string> = {
  mismatch:'条件不符',opposes:'反例或限制',supports:'可支持方法',method:'方法依据',
  review:'综述线索',clue:'待核原文',withdrawn:'已撤回',correction:'涉及更正',
};
const providers:Record<string,string> = {
  arxiv:'arXiv',openalex:'OpenAlex',semanticscholar:'Semantic Scholar',pubmed:'PubMed',
  crossref:'Crossref',workspace:'本地文献库',
};
const provider=(v:string)=>providers[v]||v;
const change=(v:number)=>(v>0?'+':'')+v.toFixed(2)+' 个百分点';

// Deliberate pointer, assistive activation or Space. A held Enter must never confirm the next step.
export function preventEnter(e:KeyboardEvent) {
  if(e.key==='Enter'||e.repeat&&e.key===' '){e.preventDefault();e.stopPropagation();}
}


export function Literature(props:PaperScope & {
  info:Investigation;disabled?:boolean;
  choose?:(action:'query'|'document'|'defer'|'revoke',binding:string)=>void;
}) {
  const info=()=>props.info;
  const pending=()=>['queued','active'].includes(info().state);
  const [expired,setExpired]=createSignal(false);
  createEffect(()=>{
    const until=info().permit?.preview_expires;
    setExpired(!!until && until*1000<=Date.now());
    if(until && until*1000>Date.now()){
      const timer=setTimeout(()=>setExpired(true),Math.min(2147483647,until*1000-Date.now()));
      onCleanup(()=>clearTimeout(timer));
    }
  });
  return <section class="rf-lit" aria-label="文献与适用范围">
    <h4>{pending()?'正在查证文献':info().state==='stale'?'文献已失效':info().conflict?'文献有分歧':
      info().refs.length?'文献依据':'缺少可核对的原文'}</h4>
    <Show when={!!info().errors?.length}><p>部分来源暂不可用。</p></Show>
    <Show when={info().refs.length}>
      <small>{info().refs.filter(p=>p.verified).length} 篇已核原文 · 仅供方法参考</small>
      <Citation paper={info().refs[0]} scope={props}/>
      <Show when={info().refs.length>1}>
        <details><summary>其余文献（{info().refs.length-1}）</summary>
          <For each={info().refs.slice(1)}>{r=><Citation paper={r} scope={props}/>}</For>
        </details>
      </Show>
    </Show>
    <Show when={props.choose && !expired() && !!info().binding && info().permit}>{permit=>{
      const pdf=()=>permit().mode==='document';
      return <details class="rf-permit">
        <summary>{pdf()?'查看原文获取范围':'查看公开检索范围'}</summary>
        <p>{pdf()?'仅用这些公开标识':'仅发公开词和标识'}{permit().citation_depth?'，最多查一层引用':''}。</p>
        <ul><For each={permit().queries}>{q=><li>{provider(q.source)} · {q.text}</li>}</For>
          <For each={permit().identifiers}>{id=><li>arXiv · {id}</li>}</For></ul>
        <p>{permit().host} · {permit().sources.map(provider).join('、')}</p>
        <p class="rf-terms">仅本次 · 最多 {permit().limit} 次请求 · {permit().fee===0?'免费':'费用待核实'}</p>
        <small>不发送课题、对话或实验数据。</small>
        <div class="rd-actions">
          <button type="button" disabled={props.disabled} onClick={()=>props.choose?.('defer',info().binding!)}>暂不处理</button>
          <button type="button" disabled={props.disabled||permit().fee!==0} onKeyDown={preventEnter}
            onClick={()=>props.choose?.(pdf()?'document':'query',info().binding!)}>
            {pdf()?'仅本次获取原文':'仅本次公开检索'}
          </button>
        </div>
      </details>;
    }}</Show>
    <Show when={info().state==='deferred'}><small>已暂缓，本次不再请求。</small></Show>
    <Show when={info().requests || info().directions?.length}><details><summary>本次核对记录</summary>
      <p>{info().summary}</p>
      <Show when={info().recheck}>{check=><p>复核了 {check().passages} 处原文{check().conditions.length?'，对照了'+check().conditions.join('、'):''}{check().revised?'，已更正标记':''}。</p>}</Show>
      <Show when={info().independent!=null}><p>合并同源记录后，可独立核对的依据有 {info().independent} 组。</p></Show>
      <p>{localTime(info().checked)} · 已用 {info().requests??0} 次请求</p>
      <For each={info().directions}>{d=><p>{({conditions:'适用条件',library:'已有文献',metadata:'公开书目',document:'原文定位'} as Record<string,string>)[d.key]||'文献核对'} · {d.state==='done'?'已核对':'未完成'}</p>}</For>
    </details></Show>
    <Show when={props.choose && info().revoke_binding && (info().mode!=='local'||pending())}>
      <button type="button" disabled={props.disabled} onClick={()=>props.choose?.('revoke',info().revoke_binding!)}>
        {pending()?'停止本次查证':'撤回本次文献引用'}
      </button>
    </Show>
  </section>;
}

export function Readings(props:{observed:NonNullable<FollowUp['observed']>}) {
  const obs = ()=>props.observed;
  return <table class="rf-table">
    <caption>各组正确数 / 样本数</caption>
    <thead><tr><th scope="col">来源</th><th scope="col">第一批</th><th scope="col">第二批</th></tr></thead>
    <tbody><For each={obs().groups}>{g=><tr>
      <th scope="row">{g.name}</th><td>{g.first.join('/')}</td><td>{g.second.join('/')}</td>
    </tr>}</For></tbody>
    <tfoot><tr><th scope="row">合计</th><td>{obs().before.join('/')}</td><td>{obs().after.join('/')}</td></tr></tfoot>
  </table>;
}

export function MethodDetail(props:{plan:MethodPlan}) {
  const p=()=>props.plan;
  return <details class="rf-method">
    <summary>方法、适用条件与程序</summary>
    <p>{p().reason}</p>
    <p>{p().metric}。{p().scope}</p>
    <p>{p().stop}</p>
    <Show when={p().verification}><p>{p().verification}</p></Show>
    <Show when={p().environment}>{env=>
      <p>仅本机 · {env().platform} · Python {env().python} · SQLite {env().sqlite} · {shortVersion(p().environment_digest)}</p>
    }</Show>
    <small>{p().exploratory?'探索性分析 · ':''}{p().method} · 只读 SQL
      {p().lines?' · 第 '+p().lines!.join('–')+' 行 · '+shortVersion(p().source_digest):' · 方法草案'}</small>
    <pre><code>{p().source}</code></pre>
  </details>;
}

export function SupplementTable(props:{result:Supplement}) {
  const data=()=>props.result;
  return <section class="rf-supplement" aria-label="已核验的补充结果">
    <p>{data().summary}</p>
    <table class="rf-table"><caption>正确数 / 样本数</caption>
      <thead><tr><th scope="col">范围</th><th scope="col">第一批</th><th scope="col">第二批</th></tr></thead>
      <tbody><For each={data().table}>{r=><>
        <tr><th scope="row">{r.stratum||'匹配样本'}</th><td>{r.before.join('/')}</td><td>{r.after.join('/')}</td></tr>
        <tr><td colSpan={3}>
          <Show when={r.weight}>{w=><span>合并权重 {w().join('/')}</span>}</Show>
          <Show when={r.points!=null}>
            <span>变化 {change(r.points!)}</span>
            <p>均正确 {r.both}，仅旧版正确 {r.old_only}，仅新版正确 {r.new_only}，均错误 {r.neither}。</p>
            <small>{r.interval?'近似 95% 区间 '+r.interval.join(' 至 ')+' 个百分点':'配对信息不足以估算区间。'}</small>
          </Show>
        </td></tr>
      </>}</For></tbody>
    </table>
    <Show when={data().excluded}>{x=>
      <p>仅旧版 {x().old_unmatched} 条，仅新版 {x().new_unmatched} 条，条件改变 {x().changed} 条。
        重复标识 {x().duplicate_keys} 条，缺失标识 {x().missing_keys} 条。</p>
    }</Show>
    <small>仅限本次数据 · 产物 {shortVersion(data().artifact)} · 程序 {shortVersion(data().program)}</small>
  </section>;
}

export function Citation(props:{paper:PaperRef;scope:PaperScope}) {
  const p=()=>props.paper;
  const readVerified=async(mark:boolean,signal:AbortSignal)=>{
    const {project,ws,question,revision}=props.scope;
    const key=p().preview_key;
    if(!revision||!key)throw new Error();
    const query=workspaceQuery(ws);
    query.set('revision',String(revision));query.set('highlight',String(mark));
    const base=projectPath(project)+'/questions/'+encodeURIComponent(question)+'/inquiry/literature/';
    const response=await fetch('/api/research'+base+encodeURIComponent(key)+'/pdf?'+query,
      {signal,cache:'no-store',redirect:'error'});
    if(!response.ok||response.headers.get('Content-Type')?.split(';')[0]!=='application/pdf')throw new Error();
    const pdf=await response.blob();
    if(!pdf.size || pdf.size>16*1024*1024)throw new Error();
    return {pdf,marked:response.headers.get('X-Research-Highlight')==='1'};
  };
  const [opened,setOpened]=createSignal(false);
  let back:HTMLButtonElement|undefined;
  const close=()=>{setOpened(false);queueMicrotask(()=>back?.focus({preventScroll:true}));};
  return <details class="rf-citation">
    <summary>{stance[p().stance]||'待核对'} · {p().title}</summary>
    <small>{p().verified?'已核原文':p().level==='summary'?'本地摘要':'书目线索'}</small>
    <p>{[p().year,p().sources.map(provider).join('、'),p().version||Object.values(p().ids)[0]].filter(Boolean).join(' · ')}</p>
    <Show when={p().verified && p().location} fallback={
      <Show when={p().search_excerpt}><p>摘要线索　{p().search_excerpt}</p></Show>
    }>{loc=><>
      <blockquote>{loc().quote}</blockquote>
      <small>第 {loc().page} 页 · 第 {loc().paragraph} 段 · {shortVersion(loc().segment)}</small>
      <Show when={p().doc_id && props.scope.revision && p().preview_key}>
        <button type="button" ref={back} onClick={()=>setOpened(true)}>查看本地原文</button>
        <Show when={opened()}><ResearchDialog title="本地原文" onClose={close}>
          <div class="rd rf-study rf-paper">
            <Library workspaceId={props.scope.ws||''} readVerified={readVerified}
              target={{docId:p().doc_id!,title:p().title,pageNumber:loc().page,quote:loc().quote}}/>
          </div>
        </ResearchDialog></Show>
      </Show>
    </>}</Show>
    <p>适用条件　{p().conditions}</p>
  </details>;
}
