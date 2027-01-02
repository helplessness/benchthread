import {For, Show, createEffect, createSignal, on, onCleanup} from 'solid-js';
import type {FollowUp, InquiryPage, InquirySource, InquiryStep, InquirySummary} from '../api/researchDecision';
import {localTime, projectPath, readResearch} from '../api/researchControl';
import {composerIdentity} from '../stores/composer';
import type {Investigation} from '../api/researchStudy';
import {Literature, Readings, SupplementTable} from './ResearchEvidence';
import {StudyButton} from './ResearchStudy';

type Props = {
  value:InquirySummary; followup:FollowUp; project:string; question:string; ws?:string;
  refresh:()=>void;
  editable:boolean;disabled:boolean;
  submit:(endpoint:string,payload:object,revision:number)=>void;
};
const percent = new Intl.NumberFormat('zh-CN',{style:'percent',maximumFractionDigits:2});

export default function ResearchInquiry(props:Props) {
  const [investigation,setInvestigation]=createSignal<Investigation>();
  const [records,setRecords]=createSignal<InquiryStep[]>([]);
  const [before,setBefore]=createSignal(0);
  const [source,setSource]=createSignal<{key:string;value:InquirySource}>();
  const [busy,setBusy]=createSignal(false);
  const [error,setError]=createSignal('');
  const [previous,setPrevious]=createSignal(false);
  let box!:HTMLDetailsElement, toggle!:HTMLElement, sourceButton:HTMLButtonElement|undefined;
  let seq=0;
  const identity=composerIdentity();
  const stamp=()=>[composerIdentity(),props.ws,props.project,props.question,props.followup.revision,
    props.value.revision,props.value.through,props.value.phase,props.value.investigation_version].join('/');
  const valid=(request:number,key:string)=>request===seq && identity===composerIdentity() && stamp()===key && box.open;
  const path=()=>projectPath(props.project)+'/questions/'+encodeURIComponent(props.question)+'/inquiry';
  const reset=()=>{
    ++seq;
    setSource();setInvestigation();setRecords([]);setPrevious(false);setBefore(0);setBusy(false);setError('');
  };
  const fail=(err:unknown)=>{
    const code=Number((err as {status?:number})?.status);
    if([401,403,404,409,410].includes(code)){
      reset();
      setError('依据已变化，正在核对权限。');
      props.refresh();
    }else setError('这次未能读取依据，请稍后再试。');
  };
  const load=async(cursor=0)=>{
    const request=++seq, key=stamp();
    setBusy(true);setError('');
    try{
      const page=await readResearch<InquiryPage>(path(),props.ws,{
        revision:props.followup.revision, through:props.value.through, before:cursor, limit:6,
      });
      if(!valid(request,key) || page.through!==props.value.through)return;
      setRecords(old=>cursor?[...old,...page.items]:page.items);
      setInvestigation(page.investigation);
      setBefore(page.before);
    }catch(err){if(valid(request,key))fail(err);}
    finally{if(valid(request,key))setBusy(false);}
  };
  const openSource=async(position:number,index:number,version:string,btn:HTMLButtonElement)=>{
    const request=++seq, key=stamp(), id=position+'/'+index;
    setSource();setError('');sourceButton=btn;setBusy(true);
    try{
      const value=await readResearch<InquirySource>(path()+'/'+position+'/sources/'+index,props.ws,
        {revision:props.followup.revision});
      if(!valid(request,key))return;
      if(value.version!==version){fail({status:409});return;}
      setSource({key:id,value});
    }catch(err){if(valid(request,key))fail(err);}
    finally{if(valid(request,key))setBusy(false);}
  };
  const back=(focus:boolean)=>{
    ++seq;
    setSource();setBusy(false);
    if(focus && sourceButton?.isConnected)sourceButton.focus({preventScroll:true});
  };
  const selected=(step:InquiryStep,index:number)=>source()?.key===step.position+'/'+index;
  const choose=(action:string,binding:string)=>{
    if(!props.editable || props.disabled || busy() || identity!==composerIdentity())return;
    props.submit('/questions/'+encodeURIComponent(props.question)+'/inquiry/literature',
      {action,binding,confirm_once:action==='query'||action==='document'},props.followup.revision);
  };
  createEffect(()=>{
    const when=investigation()?.expires;
    if(!when)return;
    const reload=()=>{reset();if(box.open)void load();};
    const timer=window.setTimeout(reload,Math.min(2147483647,Math.max(1000,when*1000-Date.now()+100)));
    onCleanup(()=>clearTimeout(timer));
  });
  const sources=(step:InquiryStep)=><>
    <div class="rd-actions rf-refs">
      <For each={step.sources}>{ref=><button type="button" aria-expanded={selected(step,ref.index)}
        onClick={e=>selected(step,ref.index)?back(false):void openSource(step.position,ref.index,ref.version,e.currentTarget)}>
        {ref.counter?'反例 · ':''}{ref.label} {ref.index}
      </button>}</For>
    </div>
    <Show when={source()?.key.startsWith(step.position+'/') && source()?.value}>{item=>
      <aside class="rf-original" aria-label="已授权的原件">
        <small>原件 · 版本 {item().version.replace('sha256:','').slice(0,8)}</small>
        <p>{item().text}</p>
        <Show when={item().aggregate}><p>归档汇总 · {item().aggregate}</p></Show>
        <button type="button" onClick={()=>back(true)}>收起原件</button>
      </aside>}
    </Show>
  </>;
  createEffect(on(stamp,()=>{
    reset();
    if(box.open)void load();
  },{defer:true}));
  onCleanup(()=>{++seq;});
  return <>
    <div class="rd-line">
      <strong aria-live="polite">{props.value.change}</strong>
      <Show when={props.value.counter || props.value.investigation_disputed}><small>有反例待核对</small></Show>
    </div>
    <p>{props.value.next}</p>
    <details ref={box} class="rf-evidence" onToggle={event=>{
      if(event.currentTarget.open)void load();
      else reset();
    }} onKeyDown={e=>{
      if(e.key!=='Escape' || !box.open)return;
      e.preventDefault();e.stopPropagation();
      if(source())back(true);
      else{box.open=false;toggle.focus({preventScroll:true});}
    }}>
      <summary ref={toggle}>查看依据与反例</summary>
      <p>{props.value.basis}</p>
      <Show when={props.value.analysis}>{value=><details><summary>补充读数与缺失情况</summary>
        <SupplementTable result={value()}/></details>}</Show>
      <Show when={investigation()}>{info=><Literature info={info()} ws={props.ws}
        project={props.project} question={props.question} revision={props.followup.revision}
        choose={props.editable?choose:undefined} disabled={props.disabled || busy()}/>}</Show>
      <Show when={props.followup.observed}>{obs=><details>
        <summary>分组明细</summary>
        <small>{props.followup.basis} · {localTime(props.value.as_of)}</small>
        <Readings observed={obs()}/>
        <p>先求各组正确率，再按第一批的组别占比加权。只比较这两批记录，不能据此确定原因。</p>
      </details>}</Show>
      <Show when={records()[0]}>{head=><>
        <Show when={!head().unavailable} fallback={<p>旧依据已不可用。</p>}>
          <details><summary>解释与核对条件</summary>
          <Show when={head().interpretation}><p>{head().interpretation}</p></Show>
          <Show when={head().audit?.passed}>
            <small>已交叉核对原件。这一步只检查依据和预测，不代表实验验证。</small>
          </Show>
          <Show when={head().branches?.length}>
            <h5>需要区分的解释</h5>
            <For each={head().branches}>{b=><p><strong>{b.explanation}</strong>　{b.prediction}</p>}</For>
            <Show when={head().relations?.some(r=>r.kind==='complements')}>
              <small>构成和组内表现可能同时变化。</small>
            </Show>
          </Show>
          <Show when={head().check}><h5>{head().check}</h5>
            <For each={head().outcomes}>{pair=><p>{pair[0]} → {pair[1]}</p>}</For>
            <small>{head().stop}</small>
          </Show>
          </details>
          {sources(head())}
        </Show>
      </>}</Show>
      <Show when={records().length>1}>
        <button type="button" aria-expanded={previous()} onClick={()=>{
          back(false);setPrevious(p=>!p);
        }}>{previous()?'收起上次判断':'上次判断'}</button>
        <Show when={previous()}>
          <ol class="rf-log"><For each={records().slice(1)}>{entry=><li>
            <time>{localTime(entry.created)}</time> · {entry.stage}
            <Show when={!entry.unavailable} fallback={<p>依据已变化，这条记录已停用。</p>}>
              <p>{entry.change}。{entry.next}</p>
              <Show when={entry.observed}>{obs=><p>按第一批比例复算为 {percent.format(obs().adjusted)}。</p>}</Show>
              <Show when={entry.interpretation}><p>{entry.interpretation}</p></Show>
              <Show when={entry.audit?.issue && !entry.audit.passed}>
                <p>上次交叉核对未通过，未用于批准任何计算。</p>
              </Show>
              {sources(entry)}
            </Show>
          </li>}</For></ol>
          <Show when={before()}><button type="button" disabled={busy()} onClick={()=>void load(before())}>
            查看更早记录</button></Show>
        </Show>
      </Show>
      <Show when={busy()}><p role="status">正在核对原件…</p></Show>
      <Show when={error()}><p role="status">{error()}</p>
        <button type="button" onClick={()=>void load()}>重新读取</button>
      </Show>
    </details>
    <Show when={props.value.report_available}>
      <StudyButton project={props.project} question={props.question} ws={props.ws}/>
    </Show>
  </>;
}
