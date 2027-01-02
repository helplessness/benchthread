import {For, Show, createSignal, lazy, onCleanup, onMount} from 'solid-js';
import {composerIdentity} from '../stores/composer';
import {explain, listenResearchChanges, localTime, projectPath, readResearch} from '../api/researchControl';
import {shortVersion, type Chapter, type StudyReport} from '../api/researchStudy';
import type {InquiryStep, InquirySource} from '../api/researchDecision';
import ResearchDialog from './ResearchDialog';
import {Literature, MethodDetail, Readings, SupplementTable} from './ResearchEvidence';
import './ResearchStudy.css';

const Share=lazy(()=>import('./ResearchPackShareDialog').then(m=>({default:m.StudyPackShare})));
type Scope={project:string;question?:string;ws?:string};
const percent=(v:number)=>(v*100).toFixed(2)+'%';

export function StudyButton(props:Scope & {label?:string}) {
  const [open,setOpen]=createSignal(false);
  let button!:HTMLButtonElement;
  const close=()=>{
    setOpen(false);
    queueMicrotask(()=>{if(button.isConnected)button.focus({preventScroll:true});});
  };
  return <>
    <button type="button" ref={button} class="rf-study-link" aria-haspopup="dialog"
      onClick={()=>setOpen(true)}>{props.label||'查看专题报告'}</button>
    <Show when={open()}><Study {...props} close={close}/></Show>
  </>;
}


function Study(props:Scope & {close:()=>void}) {
  const [view,setView]=createSignal<StudyReport>();
  const [changes,setChanges]=createSignal(new Set<string>());
  const [error,setError]=createSignal('');
  const [busy,setBusy]=createSignal(false);
  const [sharing,setSharing]=createSignal(false);
  const [verifying,setVerifying]=createSignal(false);
  const identity=composerIdentity(), base=projectPath(props.project)+(props.question?'/questions/'+encodeURIComponent(props.question):'')+'/report';
  let sequence=0, ended=false, timer=0;
  let versions=new Map<string,string>();
  let pane!:HTMLDivElement;
  function current(n:number){return !ended && n===sequence && identity===composerIdentity();}
  async function load(invalidate=false,verify=false) {
    const n=++sequence,area=pane?.closest('.research-dialog-content'),scroll=area?.scrollTop;
    if(invalidate){setView();setSharing(false);}
    if(verify)setVerifying(true);
    if(!current(n)){if(!ended)props.close();return;}
    clearTimeout(timer);
    setBusy(true);setError('');
    try{
      const r=await readResearch<StudyReport>(base,props.ws);
      if(!current(n))return;
      if(r.binding!==view()?.binding){
        const changed=versions.size?r.chapters.filter(c=>versions.get(c.question_id)!==c.version):[];
        setChanges(new Set(changed.map(c=>c.question_id)));
        versions=new Map(r.chapters.map(c=>[c.question_id,c.version]));
        setSharing(false);setView(r);
        if(area && scroll)queueMicrotask(()=>{if(current(n))area.scrollTop=scroll;});
      }
      const deadlines=r.chapters.flatMap(c=>c.investigation?.expires?[c.investigation.expires*1000]:[]);
      if(deadlines.length)timer=window.setTimeout(()=>void load(true),Math.min(2147483647,Math.max(1000,Math.min(...deadlines)-Date.now()+100)));
    }catch(e){
      if(current(n)){
        setView();setSharing(false);setError([401,403,404,409,410].includes(Number((e as {status?:number})?.status))
          ?'范围或权限已变化，旧报告已停用。':explain(e));
      }
    }finally{if(current(n)){setBusy(false);setVerifying(false);}}
  }
  const stale=()=>void load(true);
  onMount(()=>{
    void load();
    const active=()=>{if(!document.hidden)void load(false);};
    const update=(e:Event)=>{
      const ws=(e as CustomEvent).detail?.workspace;
      if(!ws||!props.ws||ws===props.ws)void load(false,true);
    };
    onCleanup(listenResearchChanges(kind=>{if(['autonomy','record','execution'].includes(kind))stale();}));
    window.addEventListener('tcode:research-progress',update);
    window.addEventListener('focus',active);
    document.addEventListener('visibilitychange',active);
    onCleanup(()=>{
      ended=true;++sequence;clearTimeout(timer);
      window.removeEventListener('tcode:research-progress',update);
      window.removeEventListener('focus',active);
      document.removeEventListener('visibilitychange',active);
    });
  });
  return <ResearchDialog title="科研专题报告" onClose={props.close}>
    <div class="rd rf-study" aria-busy={busy()} aria-hidden={verifying()} style={{visibility:verifying()?'hidden':undefined}} ref={pane}>
      <Show when={error()}><p role="alert">{error()}</p></Show>
      <Show when={!view() && busy()}><p role="status">正在核对当前可见的依据…</p></Show>
      <Show when={view()}>{r=><>
        <small>{r().scope==='project'?'课题范围':'本题及有共同依据的问题'} · {r().chapters.length} 个问题{r().partial?' · 仅含可见部分':''}</small>
        <h3>{r().title}</h3>
        <Show when={r().goal}><details><summary>课题目标</summary><p>{r().goal}</p></details></Show>
        <Show when={changes().size}><p role="status">{changes().size} 处判断或依据有变化。</p></Show>
        <Show when={r().chapters[0]} fallback={<p>还没有可核对的问题。</p>}>{chapter=>
          <Section {...props} chapter={chapter()} first updated={changes().has(chapter().question_id)} stale={stale}/>
        }</Show>
        <Show when={r().chapters.length>1}>
          <details><summary>其余问题（{r().chapters.length-1}）</summary>
            <For each={r().chapters.slice(1)}>{chapter=>
              <Section {...props} chapter={chapter} first={false} updated={changes().has(chapter.question_id)} stale={stale}/>
            }</For>
          </details>
        </Show>
        <small>只读 · 未独立复跑</small>
      </>}</Show>
      <div class="rd-actions">
        <button type="button" disabled={busy()} onClick={()=>void load()}>刷新报告</button>
        <Show when={view()?.export_available}>
          <button type="button" aria-expanded={sharing()} disabled={busy()} onClick={()=>setSharing(v=>!v)}>
            {sharing()?'收起移交范围':'预览研究包'}</button>
        </Show>
      </div>
      <Show when={sharing() && view()}>{r=><Share path={base+'/pack'} workspaceId={props.ws} binding={r().binding} stale={stale}/>}</Show>
    </div>
  </ResearchDialog>;
}

function Trace(props:Scope & {chapter:Chapter;step:InquiryStep;stale:()=>void}) {
  const [result,setResult]=createSignal<InquirySource>();
  const [index,setIndex]=createSignal(0);
  const [error,setError]=createSignal('');
  const identity=composerIdentity();
  let seq=0,back:HTMLButtonElement|undefined;
  onCleanup(()=>{++seq;});
  function clear(focus=false) {
    ++seq;setIndex(0);setError('');setResult();
    if(focus)back?.focus({preventScroll:true});
  }
  async function open(i:number,version:string,from:HTMLButtonElement) {
    if(index()===i){clear();return;}
    clear();setIndex(i);back=from;
    const key=++seq,c=props.chapter;
    const path=projectPath(props.project)+'/questions/'+encodeURIComponent(c.question_id)+'/inquiry/'+props.step.position+'/sources/'+i;
    try {
      const r=await readResearch<InquirySource>(path,props.ws,{revision:c.follow_revision!});
      if(seq!==key || identity!==composerIdentity())return;
      if(r.version!==version){props.stale();return;}
      setResult(r);
    }catch(e){
      if(seq!==key || identity!==composerIdentity())return;
      if([401,403,404,409,410].includes(Number((e as {status?:number})?.status)))props.stale();
      else setError(explain(e));
    }
  }
  return <div class="rf-trace">
    <div class="rd-actions"><For each={props.step.sources}>{ref=>
      <button type="button" aria-expanded={index()===ref.index} onClick={e=>void open(ref.index,ref.version,e.currentTarget)}>
        {ref.counter?'反例 · ':''}{ref.label} {ref.index}
      </button>
    }</For></div>
    <Show when={index()}><aside class="rf-original" aria-label="本步原件">
      <Show when={result()} fallback={<p role="status">{error()||'正在核对原件…'}</p>}>{item=><>
        <small>原件 · {shortVersion(item().version)}</small>
        <p>{item().text}</p>
        <Show when={item().aggregate}><p>归档汇总 · {item().aggregate}</p></Show>
      </>}</Show>
      <button type="button" onClick={()=>clear(true)}>收起原件</button>
    </aside></Show>
  </div>;
}

function Finding(props:Scope & {chapter:Chapter;step:InquiryStep;stale:()=>void}) {
  const step=()=>props.step;
  return <details class="rf-step">
    <summary>第 {step().position} 步 · {step().stage}
      {props.chapter.counter_steps.includes(step().position)?' · 含反例或限制':''}
      <Show when={step().observed}>{obs=>
        <span>{props.chapter.analysis?'原读数 · ':''}按第一批构成比较　{percent(obs().adjusted)} · {obs().points.toFixed(2)} 个百分点</span>
      }</Show>
    </summary>
    <Show when={!step().unavailable} fallback={<p>原件已变化，旧判断已停用。</p>}>
      <small>{localTime(step().created)} · 版本 {shortVersion(step().evidence)}</small>
      <p>{step().interpretation||step().change}</p>
      <Show when={step().observed}>{obs=><><Readings observed={obs()}/>
      </>}</Show>
      <details><summary>口径与判断依据</summary>
      <Show when={step().observed}><p>按第一批各组占比加权，再减去第一批正确率。</p></Show>
      <Show when={step().check}><p>{step().check}　{step().stop}</p></Show>
      <For each={step().branches}>{b=><p>{b.explanation}　{b.prediction}</p>}</For>
      <Show when={step().audit?.passed===false}><p>交叉核对未通过，不能据此执行。</p></Show>
      </details>
      <Trace {...props}/>
    </Show>
  </details>;
}

function Section(props:Scope & {chapter:Chapter;first:boolean;updated:boolean;stale:()=>void}) {
  const c=()=>props.chapter;
  const ordered=()=>[...c().steps].sort((a,b)=>
    Number(c().counter_steps.includes(b.position))-Number(c().counter_steps.includes(a.position))||b.position-a.position);
  return <details class="rf-chapter" open={props.first}>
    <summary>
      <span>{c().title}</span>
      <small>{props.updated?'本次有更新 · ':c().changed?'改变原判断 · ':''}{c().review}</small>
    </summary>
    <strong>{c().change}</strong>
    <p>{c().next}</p>
    <Show when={c().deadline}><small>复查期限　{localTime(c().deadline)}</small></Show>
    <Show when={c().limits[0]}>{limit=><p class="rf-limit">{limit()}</p>}</Show>
    <Show when={c().limits.length>1}><details>
      <summary>其他限制（{c().limits.length-1}）</summary>
      <For each={c().limits.slice(1)}>{limit=><p>{limit}</p>}</For>
    </details></Show>
    <Show when={c().analysis}>{result=><details><summary>补充读数与缺失情况</summary>
      <SupplementTable result={result()}/>
    </details>}</Show>
    <Show when={ordered()[0]}>{step=><Finding {...props} step={step()}/>}</Show>
    <Show when={c().investigation}>{info=><details>
      <summary>文献与方法依据{info().conflict?' · 存在分歧':''}</summary>
      <Literature info={info()} ws={props.ws} project={props.project}
        question={c().question_id} revision={c().follow_revision}/>
    </details>}</Show>
    <Show when={c().attempts[0]}>{job=><Attempt job={job()}/>}</Show>
    <Show when={ordered().length>1 || c().attempts.length>1 || c().forecast}>
      <details><summary>研究过程与原预测</summary>
        <Show when={c().forecast}>{f=><details>
          <summary>原预测和停止条件</summary>
          <p>{c().purpose}</p>
          <small>已封存 · {localTime(f().locked_at)}</small>
          <For each={f().alternatives}>{a=><p><strong>{a.explanation}</strong>　{a.prediction}</p>}</For>
          <p>{f().minimum_check}　{f().stop_when}</p>
          <For each={f().unknowns}>{t=><p>{t}</p>}</For>
        </details>}</Show>
        <For each={ordered().slice(1)}>{step=><Finding {...props} step={step}/>}</For>
        <For each={c().attempts.slice(1)}>{job=><Attempt job={job}/>}</For>
      </details>
    </Show>
    <Show when={!c().forecast}><details><summary>关联决定</summary><p>{c().purpose}</p></details></Show>
  </details>;
}

function Attempt(props:{job:Chapter['attempts'][number]}) {
  return <Show when={props.job} keyed>{job=><details>
      <summary>{job.method?.title||'本机核对'} · {job.label}</summary>
      <Show when={job.method}>{m=><MethodDetail plan={m()}/>}</Show>
      <Show when={job.job}><p>作业号　{job.job}</p></Show>
      <p>{job.charge?.cost_micros===0?'已结算，费用为零。':job.job?'费用记录待核对。':'未记录已结算费用。'}</p>
      <For each={job.inputs}>{(item,i)=><p>输入 {i()+1}　{item}</p>}</For>
      <Show when={job.artifact}><p>产物　{job.artifact}</p></Show>
    </details>}</Show>;
}
