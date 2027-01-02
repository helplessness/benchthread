import {For,Show,createEffect,createMemo,createSignal,onCleanup,onMount} from 'solid-js';
import {composerIdentity} from '../stores/composer';
import {explain,listenResearchChanges,localTime,postResearch,projectPath,readResearch,researchWriter,
  type AccountView,type HistoryGrant} from '../api/researchControl';
import {historyDefaults,pickScope,previewHistory,sameScope,type HistoryAction,type HistoryDetail,
  type HistoryItem,type HistoryOverview} from '../api/researchHistory';
import ResearchHistoryScope from './ResearchHistoryScope';
import './ResearchControls.css';
import './ResearchHistory.css';

const status:Record<string,string>={
  empty:'还没有可比较的记录。有合适材料时再看。',exhausted:'这次没有发现值得提醒的新问题。',
  pending:'已开启，将在允许的时段回顾。',paused:'已暂停，不会发起新分析。',
  incomplete:'部分来源暂时无法核对。恢复后继续，不会重复计费。',scan:'正在分批核对旧资料。',
  reviewing:'正在核对资料，结果还没出来。',waiting:'还有待核对的方向，将在条件允许时继续。',
  compare:'正在比较记录中的不同解释。',idle:'本轮回顾完成。',
};
const exclusion:Record<string,string>={
  not_visible:'不符合可见性、完成状态或范围要求的对话',
  not_verified:'暂无法核实原文的知识资料',
  not_eligible:'不满足比较条件的课题记录',
};
const gaps:Record<string,string>={
  object_identity:'原始对象的标识不全，或已核对没有重叠。跳过重复判断。',
  unconfirmed:'还缺少能独立核对的记录。',
  subject:'研究对象不同或尚未核对，暂不能合并比较。',
  unit:'单位不同，暂不能合并比较。',scope:'样本定义不同，暂不能合并比较。',
  label:'标签版本不同，需先核对口径。',condition:'测量条件不同，暂不能合并比较。',
  method:'测量方法不同，需先校准。',confounded:'缺少可比的记录或明细，暂时无法区分原因。',
  baseline:'缺少可比基线。',different_control:'使用了不同对照，暂不能比较。',
  output_limit:'单次输出上限不足以容纳完整的问题，已跳过模型核对。',
  counter_missing:'有相关反例未能一起核对，暂不提出问题。',
  receipt_unknown:'上次请求的用量尚待对账，不会重复提交。',
  result_lost:'上次用量已结算，未能保存结果，不会重复提交。',
  result_withheld:'上次核对期间设置或依据已变化，回复未用于提出问题。',
  model_unavailable:'当前模型暂不可用，已保留进度。',
  invalid_output:'有一项模型回复无法核验，已跳过，未自动重试。',
  not_testable:'有一项推断缺少可核对的依据，已跳过，未自动重试。',
  indistinguishable:'已有记录还不能区分两种解释。',
  insufficient:'已有记录不足以提出可核对的问题。',
};
const states:Record<HistoryItem['state'],string>={
  proposed:'待核对',snoozed:'已暂缓',ignored:'已忽略',incorrect:'已标为不准确',known:'已知问题',
  stale:'依据已变化',tracked:'已跟踪',
};
const roles:Record<string,string>={
  measurement:'实测',report:'实验报告',intent:'研究意图',observation:'记录',failure:'运行失败',
  constraint:'条件',hypothesis:'推测',prediction:'预测',counter:'反例',literature:'文献',
};
type Props={project:string;ws?:string;initial?:string;onTracked?:(qid:string)=>void;title?:string;
  onBudget?:(value:HistoryOverview['budget'])=>void};
function progressLabel(data:HistoryOverview) {
  if(data.status==='exhausted') {
    if(data.reasons?.receipt_unknown)return '有一次模型用量待核对。';
    if(data.reasons?.invalid_output)return '有模型回复无法核验，暂未提出问题。';
    if(data.reasons?.not_testable||data.reasons?.indistinguishable||data.reasons?.insufficient)return '依据不足，暂未提出问题。';
    if(Object.keys(gaps).some(k=>data.reasons?.[k]))return '部分记录暂时无法比较。';
  }
  return status[data.status]||'查看进度';
}
export default function ResearchHistory(props:Props){
  return <Show keyed when={JSON.stringify([composerIdentity(),props.project,props.ws,props.initial])}>
    {_key=> <Review {...props}/>}
  </Show>;
}

function Review(props:Props){
  const identity=composerIdentity(), ws=props.ws;
  const path=projectPath(props.project)+'/history-review';
  const write=researchWriter(ws);
  const [summary,setSummary]=createSignal<HistoryOverview>();
  const [detail,setDetail]=createSignal<HistoryDetail>();
  const [excerpt,setExcerpt]=createSignal<{ref_id:string;text:string}>();
  const [view,setView]=createSignal<AccountView>();
  const [scope,setScope]=createSignal<HistoryGrant>();
  const [more,setMore]=createSignal(false);
  const [announcement,setAnnouncement]=createSignal('');
  const [error,setError]=createSignal('');
  const [info,setInfo]=createSignal('');
  const [busy,setBusy]=createSignal(false);
  const [defer,setDefer]=createSignal(false);
  const items=()=>summary()?.items||[];
  const main=createMemo(()=>items().find(x=>x.state==='proposed'&&x.important));
  const model=()=>view()?.capabilities.models.find(m=>m.model===view()?.settings.model);
  const refPath=(id:string)=>path+'/'+encodeURIComponent(id);
  let disposed=false, sequence=0, previous:HTMLElement|undefined, heading:HTMLHeadingElement|undefined;
  let root:HTMLElement|undefined;
  const live=(n:number)=>!disposed&&sequence===n&&identity===composerIdentity();
  // A detail response can be prefetched, off screen or in a hidden window.
  // Record one visible version only. This never acknowledges, adopts or approves it.
  createEffect(()=>{
    const current=detail(), version=current?.usage?.exposure;
    if(!version||!current||typeof IntersectionObserver==='undefined')return;
    let cancelled=false, observer:IntersectionObserver|undefined;
    const observe=()=>{
      observer?.disconnect();
      if(cancelled||document.hidden||!heading||!heading.isConnected)return;
      observer=new IntersectionObserver(entries=>{
        if(cancelled||document.hidden||!entries.some(e=>e.isIntersecting&&e.intersectionRatio>0)||
          current!==detail()||identity!==composerIdentity())return;
        cancelled=true;
        observer?.disconnect();
        void postResearch(refPath(current.finding_id)+'/display',{version,revision:current.revision},ws).catch(()=>{});
      });
      observer.observe(heading);
    };
    queueMicrotask(observe);
    document.addEventListener('visibilitychange',observe);
    onCleanup(()=>{
      cancelled=true;
      observer?.disconnect();
      document.removeEventListener('visibilitychange',observe);
    });
  });
  const reset=()=>{setDetail();setExcerpt();setScope();setView();setDefer(false);};
  const clear=()=>{sequence++;reset();setSummary();setInfo('');setError('');setAnnouncement('');setBusy(false);};
  const focus=(node?:HTMLElement)=>queueMicrotask(()=>{
    if(disposed)return;
    const id=node?.dataset.historyKey;
    const replacement=id?root?.querySelector<HTMLElement>('[data-history-key="'+CSS.escape(id)+'"]'):null;
    (node?.isConnected?node:replacement||root)?.focus();
  });
  const run=async(fn:(n:number)=>Promise<void>,quiet=false)=>{
    const n=++sequence;
    setError('');setInfo('');setBusy(true);
    try {await fn(n);}
    catch(err) {
      if(!live(n))return;
      const code=(err as {status?:number})?.status;
      if(code===403||code===404||code===409||code===401||!code){
        reset();setSummary();
      }
      if(!quiet || (code!==401 && code!==403 && code!==404))
        setError(code===409?'设置或依据已变化，请重新核对。':code===404?'这条记录已不可用。':explain(err));
    } finally {if(live(n)) setBusy(false);}
  };
  const read=async(n:number,before=0)=>{
    const data=await readResearch<HistoryOverview>(path,ws,{before});
    if(!live(n))return;
    const append=before&&data.enabled&&data.grant_revision&&data.grant_revision===summary()?.grant_revision;
    if(data.enabled && data.budget!==undefined)props.onBudget?.(data.budget);
    setSummary(append?{...data,items:[...items(),...data.items]}:data);
  };
  const open=async(n:number,id:string)=>{
    setExcerpt();setDefer(false);
    const data=await readResearch<HistoryDetail>(refPath(id),ws);
    if(live(n)){setDetail(data);if(!props.initial)focus(heading);}
  };
  const refresh=()=>void run(n=>props.initial?open(n,props.initial):read(n),!props.initial);
  const close=()=>{reset();setInfo('');if(!summary()&&!props.initial)refresh();focus(previous);};
  const openSettings=()=>window.dispatchEvent(new Event('tcode:open-research-settings'));
  onMount(()=>{
    refresh();
    // Reuse the existing completion hint. An open project can receive its
    // first finding without polling the project or interrupting a draft.
    let refreshId=0;
    const progress=async(event:Event)=>{
      const peer=(event as CustomEvent<{identity:string;workspace:string}>).detail;
      if(peer?.identity!==identity || peer.workspace!==(ws||summary()?.workspace_id) ||
         busy() || scope() || (!summary()?.enabled&&!detail()))return;
      const id=++refreshId, n=sequence, key=detail()?.finding_id;
      const current=()=>live(n)&&id===refreshId&&!busy()&&!scope()&&detail()?.finding_id===key;
      try {
        const data=props.initial?undefined:await readResearch<HistoryOverview>(path,ws);
        if(!current())return;
        if(data){
          const same=data.enabled && data.grant_revision===summary()?.grant_revision;
          const prior=main()?.finding_id;
          if(!same){reset();setInfo('');setAnnouncement('');}
          if(data.enabled && data.budget!==undefined)props.onBudget?.(data.budget);
          setSummary(data);
          if(!same)return;
          if(!key && prior!==main()?.finding_id)
            setAnnouncement(main()?'历史回顾有一个新问题可以核对。':'');
        }
        if(key) {
          const latest=await readResearch<HistoryDetail>(refPath(key),ws);
          if(current()&&(latest.revision!==detail()?.revision||latest.state!==detail()?.state)){
            setExcerpt();setDefer(false);setDetail(latest);
          }
        }
      } catch {
        if(current()){clear();setError('当前无法核对回顾权限，请重试。');}
      }
    };
    window.addEventListener('tcode:research-progress',progress);
    const remove=listenResearchChanges(kind=>{
      if(kind==='autonomy'||kind==='suggestions'){clear();refresh();}
      else if(kind==='record'&&!busy()&&!scope()) {
        const key=detail()?.finding_id;
        if(key) void run(n=>open(n,key));else refresh();
      }
    });
    const offline=()=>{clear();setError('已断开连接，重新连接后可核对当前权限。');};
    const verify=()=>{
      if(!document.hidden && !busy() && (detail()||summary()?.enabled||scope()||error())){
        const key=detail()?.finding_id;
        clear();
        if(key)void run(async n=>{if(!props.initial)await read(n);if(live(n))await open(n,key);});else refresh();
      }
    };
    window.addEventListener('offline',offline);window.addEventListener('online',verify);
    document.addEventListener('visibilitychange',verify);
    onCleanup(()=>{disposed=true;remove();window.removeEventListener('offline',offline);
      window.removeEventListener('tcode:research-progress',progress);
      window.removeEventListener('online',verify);document.removeEventListener('visibilitychange',verify);});
  });
  const prepare=async(n:number,account:AccountView,change:HistoryGrant)=>{
    const checked=await previewHistory(account,account.settings,change);
    if(live(n)) setScope(checked);
  };
  const setup=(node:HTMLButtonElement)=>{
    previous=node;
    void run(async n=>{
      const account=await readResearch<AccountView>('/autonomy');
      if(!live(n))return;
      const workspace=summary()?.workspace_id;
      if(!workspace || (ws && ws!==workspace))throw new Error('课题所在的工作区已变化，请刷新。');
      const project=account.settings.projects.find(p=>p.research_id===props.project&&p.workspace_id===workspace);
      if(!account.enabled || !project){openSettings();return;}
      setView(account);
      const old=account.history?.find(g=>sameScope(g,project));
      const change:HistoryGrant=old?{...historyDefaults(project,account),sources:old.sources,model_sources:old.model_sources}:
          historyDefaults(project,account);
      setScope(change);
      if(old||account.blocked||!model())return;
      await prepare(n,account,change);
    });
  };
  const adjust=(change:HistoryGrant)=>{
    setScope(change);
    const account=view();
    if(account && !account.blocked && change.sources.length && change.sources.every(key=>account.capabilities.history?.[key]))
      void run(n=>prepare(n,account,change));
  };
  const configure=(enable:boolean)=>void run(async n=>{
    const account=view()!, change=scope()!;
    await write('/autonomy',enable?
      {action:'enable',settings:account.settings,model_revision:model()?.revision,confirm:true,history_changes:[change]}:
      {action:'revoke_history',history_changes:[pickScope(change)]},account.revision,'PATCH');
    // The writer broadcasts the new revision to this and all other windows.
    if(live(n)){close();await read(n);}
    if(!disposed)focus(root);
  });
  const viewItem=(item:HistoryItem,button:HTMLButtonElement)=>{
    previous=button;
    void run(n=>open(n,item.finding_id));
  };
  const act=(action:HistoryAction,later?:string)=>void run(async n=>{
    const item=detail()!;
    const result=await write<Pick<HistoryItem,'state'|'revision'|'tracked'>>(refPath(item.finding_id)+'/actions',
      action==='follow'?{action,preview_digest:item.follow_preview?.preview_digest}:later?{action,later}:{action},item.revision);
    if(!live(n))return;
    setDefer(false);setExcerpt();
    // A display token belongs to one server-rendered version. An action only
    // updates the state, so never pair the previous token with its new revision.
    setDetail({...item,...result,usage:undefined});
    if(!props.initial)await read(n);
    if(!live(n))return;
    setInfo(action==='follow'?'已持续跟踪。需要计算时会先征得你的同意。':
      result.state==='tracked'?'已加入问题跟踪，默认手动复查。':states[result.state]);
    focus(heading);
  });
  const row=(item:HistoryItem)=><button type="button" class="rh-row" data-history-key={item.finding_id} disabled={busy()}
      onClick={e=>viewItem(item,e.currentTarget)}>
      <span>{item.question}</span><small>{states[item.state]}</small>
    </button>;

  const origin=(id:string)=>{
    if(excerpt()?.ref_id===id){setExcerpt();return;}
    const url=refPath(detail()!.finding_id)+'/sources/'+encodeURIComponent(id);
    void run(async n=>{
      const data=await readResearch<{ref_id:string;text:string}>(url,ws);
      if(live(n))setExcerpt(data);
    });
  };
  return <section class="rd rh-review" ref={root} tabIndex={-1} aria-label="历史回顾" aria-busy={busy()}
    onKeyDown={e=>{
      if(e.key!=='Escape'||busy())return;
      if(defer())setDefer(false);
      else if(excerpt())setExcerpt();
      else if(!props.initial&&(detail()||scope()))close();
      else return;
      e.preventDefault();e.stopPropagation();
    }}>
    <Show when={error()}><div class="rd-actions" role="alert"><span class="rd-error">{error()}</span>
      <button type="button" disabled={busy()} onClick={()=>{clear();refresh();}}>重试</button></div></Show>
    <Show when={info()}><p class="rd-result" role="status">{info()}</p></Show>
    <Show when={summary()?.enabled && !detail() && !scope()}>
      <span class="sr-only" role="status" aria-live="polite" aria-atomic="true">{announcement()}</span>
    </Show>
    <Show when={props.initial&&busy()&&!detail()}><p role="status">正在核对依据…</p></Show>
    <Show when={!detail()&&!scope()&&summary()}>{data=>
      <Show when={data().enabled} fallback={
        <Show when={data().available}>
          <button type="button" class="rh-link" disabled={busy()}
            data-history-key="setup"
            onClick={e=>data().configured?setup(e.currentTarget):openSettings()}>主动回顾历史，发现新问题</button>
        </Show>}>
        <Show when={main()}>{item=><div class="rh-lead">
          <small>值得核对</small>
          <h3>{item().question}</h3>
          <p>{item().decision_at_stake}</p>
          <p>先核对　{item().minimum_check}</p>
          <button type="button" class="rd-primary" disabled={busy()} data-history-key={item().finding_id} onClick={e=>viewItem(item(),e.currentTarget)}>查看问题与依据</button>
        </div>}</Show>
        <details open={more()} onToggle={e=>setMore(e.currentTarget.open)}>
          <summary>历史回顾 <small>{main()?'进度与其他问题':progressLabel(data())}</small></summary>
          <div class="rh-progress">
            <Show when={main()}><p>{status[data().status]}</p></Show>
            <p>已检查 {data().scanned||0} 份资料，排除 {data().excluded||0} 份，待核对 {data().remaining||0} 个方向。</p>
            <Show when={data().excluded}>
              <For each={Object.entries(data().excluded_by_reason||{})}>{([key,n])=>
                <small>{exclusion[key]||'暂不可用'} {n} 份　</small>}
              </For>
            </Show>
            <Show when={data().last_scan}>{stamp=>
              <small>上次完成扫描　{localTime(stamp(),data().timezone)}</small>}
            </Show>
            <Show when={data().coverage}>{totals=>
              <Show when={Object.keys(totals()).length}>
                <p>{(['project','chat','knowledge'] as const).filter(key=>totals()[key]).map(key=>
                  ({project:'课题记录',chat:'对话片段',knowledge:'知识资料'})[key]+' '+totals()[key]).join(' · ')}</p>
              </Show>}
            </Show>
            <Show when={data().latest_usage}>{entry=><>
              <p>最近一次模型核对　{entry().state==='reserved'?'已预留额度，尚未发送':
                entry().state==='submitted'?'已提交，等待回执':
                entry().tokens==null?'用量待核对':entry().tokens+' token'}</p>
              <Show when={entry().state!=='settled' && !!entry().reserved_tokens}>
                <small>本次暂留 {entry().reserved_tokens} token，收到用量后按实际值结算。</small>
              </Show></>}
            </Show>
            <Show when={data().blocked}>{reason=><p>{explain(reason())}</p>}</Show>
            <Show when={Object.keys(gaps).find(k=>data().reasons?.[k])}>
              {key=><p>{gaps[key()]}</p>}
            </Show>
            <Show when={data().next_check&&data().status!=='paused'}>
              <p>最早下次检查　{localTime(data().next_check,data().timezone)}</p></Show>
            <div class="rd-actions"><button type="button" disabled={busy()} data-history-key="setup" onClick={e=>setup(e.currentTarget)}>范围与关闭</button>
              <button type="button" disabled={busy()} onClick={refresh}>刷新进度</button>
              <button type="button" disabled={busy()} onClick={openSettings}>查看额度</button>
            </div>
            <For each={items().filter(i=>i!==main())}>{row}</For>
            <Show when={data().next_before}><button type="button" disabled={busy()}
              onClick={()=>void run(n=>read(n,data().next_before))}>更早的记录</button></Show>
          </div>
        </details>
      </Show>}
    </Show>
    <Show when={scope()}>{grant=><div class="rd-confirm">
      <h3>主动回顾历史，发现新问题</h3>
      <Show when={summary()?.title||props.title}>{name=><p>仅限课题　{name()}</p>}</Show>
      <ResearchHistoryScope value={grant()} view={view()!} model={model()} update={adjust}/>
      <Show when={view()?.blocked||!model()} fallback={
        <Show when={!summary()?.enabled||grant().confirmation}>
          <Show when={summary()?.enabled}>
            <small>变更范围后会按新授权重新核对。原回顾内容将清除，已跟踪的问题和用量保留。</small>
          </Show>
          <button type="button" class="rd-primary" disabled={busy()||!grant().confirmation}
            onClick={()=>configure(true)}>{summary()?.enabled?'确认范围':'确认开启'}</button>
        </Show>}>
        <p>当前无法确认后台服务或模型，请先检查设置。</p>
        <button type="button" onClick={openSettings}>后台研究设置</button>
      </Show>
      <button type="button" onClick={close} disabled={busy()}>取消</button>
      <Show when={summary()?.enabled}>
        <button type="button" disabled={busy()} onClick={()=>configure(false)}>关闭历史回顾</button>
        <small>关闭后清除复盘内容，保留已跟踪的问题和已发生的用量。</small>
      </Show>
    </div>}</Show>
    <Show when={detail()}>{item=><article class="rh-detail">
      <div class="rd-line">
        <small>{states[item().state]}{item().via==='local'?' · 本站比对':item().via==='model'?' · 模型建议':''}</small>
        <Show when={!props.initial}><button class="rh-link" type="button" disabled={busy()} onClick={close}>返回课题</button></Show>
      </div>
      <h3 ref={heading} tabIndex={-1}>{item().question}</h3>
      <p>{item().decision_at_stake}</p>
      <Show when={item().state!=='stale'}>
        <p class="rh-min"><strong>先核对　</strong>{item().minimum_check}</p>
        <details><summary>两种可能的解释</summary>
          <For each={item().alternatives}>{alt=><div class="rd-entry">
            <h4>{alt.explanation}</h4><p>预期　{alt.prediction}</p>
          </div>}</For>
          <For each={item().unknowns}>{text=><p>待确认　{text}</p>}</For>
          <p>何时停止判断　{item().stop_when}</p>
        </details>
        <details onToggle={e=>{if(!e.currentTarget.open)setExcerpt();}}>
          <summary>依据与反例（{item().sources?.length||0}）</summary>
          <Show when={item().why_now}>{why=><p><strong>为什么现在值得看　</strong>{why()}</p>}</Show>
          <small>以下是可核对的记录。解释和预测仍需验证。</small>
          <For each={item().claims}>{claim=><p>{claim.text} <small>{claim.ref_ids.join('、')}</small></p>}</For>
          <For each={item().sources}>{src=><div class="rh-cite">
            <button type="button" aria-disabled={busy()} aria-expanded={excerpt()?.ref_id===src.ref_id}
              onClick={()=>!busy()&&origin(src.ref_id)}>{src.ref_id} · {src.label} · {roles[src.kind]||'记录'}
              {item().counter_refs?.includes(src.ref_id)&&src.kind!=='failure'?' · 需对照':''} · {excerpt()?.ref_id===src.ref_id?'收起':'查看原件'}</button>
            <Show when={excerpt()?.ref_id===src.ref_id}>
              <blockquote>{excerpt()?.text}</blockquote><small>原件版本　{src.version.slice(0,20)}</small>
            </Show>
          </div>}</For>
        </details>
        <Show when={item().state==='proposed' && item().follow_preview}>{p=>
          <Show when={!p().existing} fallback={<p>{p().exact?'已有同题记录，保留原有条件。':'有相似的跟踪问题，材料尚未合并。'}</p>}>
            <p class="rh-next">{p().waiting}</p>
            <small>跟踪后由你手动复查。持续跟踪仅用已授权的资料，另跑计算会先问你。</small>
          </Show>}
        </Show>
        <div class="rd-actions">
          <Show when={item().state==='proposed'} fallback={
            <Show when={item().state==='tracked'} fallback={
              <button type="button" disabled={busy()} onClick={()=>act('restore')}>撤销</button>}>
              <Show when={props.onTracked}>
                <button type="button" disabled={busy()} onClick={() => {const id=item().tracked!;close();props.onTracked?.(id);}}>打开已跟踪问题</button>
              </Show>
            </Show>}>
            <Show when={item().follow_preview?.existing} fallback={<>
              <button class="rd-primary" type="button" disabled={busy()} onClick={()=>act('track')}>跟踪</button>
              <Show when={item().follow_preview?.preview_digest}>
                <button type="button" disabled={busy()} onClick={()=>act('follow')}>持续跟踪</button>
              </Show>
            </>}>
              <Show when={props.onTracked}>
                <button type="button" disabled={busy()} onClick={()=>{const id=item().follow_preview!.question_id!;close();props.onTracked?.(id);}}>查看原问题</button>
              </Show>
            </Show>
            <button type="button" disabled={busy()} aria-expanded={defer()} onClick={()=>setDefer(v=>!v)}>稍后</button>
            <button type="button" disabled={busy()} onClick={()=>act('ignore')}>忽略</button>
            <details><summary>其他反馈</summary>
              <button type="button" disabled={busy()} onClick={()=>act('known')}>已知</button>
              <button type="button" disabled={busy()} onClick={()=>act('incorrect')}>不准确</button>
            </details>
          </Show>
        </div>
        <Show when={defer()}><div class="rd-actions" role="group" aria-label="稍后提醒">
          <button type="button" disabled={busy()} onClick={()=>act('snooze','tomorrow')}>明天</button>
          <button type="button" disabled={busy()} onClick={()=>act('snooze','week')}>下周</button>
          <button type="button" disabled={busy()} onClick={()=>act('snooze','change')}>有实质变化时</button>
        </div></Show>
        <Show when={!item().follow_preview && item().state==='proposed'}>
          <small>跟踪只保存问题和依据，运行实验时会另行征求同意。</small>
        </Show>
      </Show>
    </article>}</Show>
  </section>;
}
