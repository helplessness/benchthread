import {For,Show,createEffect,createSignal,on,onCleanup} from 'solid-js';
import {listenResearchChanges,localTime,readResearch} from '../api/researchControl';
import {reviewState} from '../api/researchReview';
import {sourceVersion} from '../api/researchDecision';

type Lead={
  finding_id:string;revision:number;state:'proposed'|'tracked'|'dismissed';kind:string;title:string;inactive:boolean;
  reason?:string;tracked?:string;parents?:string[];change:string;impact:string;check:string;stop:string;created_at:string;
  sources:{key?:string;source:string;version:string;domain:string;locator?:string;baseline_id?:string}[];
};
type SourceView={
  active:boolean;permitted:boolean;paused:boolean;local_available:boolean;expired:boolean;
  revision:number;question_revision:number;items:Lead[];reasons:Record<string,string>;
  settings:{days?:number;workspace?:boolean;category?:string};categories:Record<string,string>;
  last:number;status:string;stats:{scanned?:number;pending?:number};
};
const status:Record<string,string>={
  checking:'检查中',checked:'已检查',limited:'本轮外部请求已达上限',interrupted:'已中断',
  source_unavailable:'订阅源暂不可用',missing_anchor:'原件已变更，请重新选择跟踪范围',
};
type Props={path:string;ws?:string;qid:string;editable:boolean;tracking:boolean;proposed:number;version:string;autoOpen:boolean;
  show:(id:string)=>void;open:(id:string)=>void};

export default function ResearchDiscovery(p:Props) {
  const {work,save,load:readList,busy,notice,say,data,error,live}=
    reviewState<SourceView>(p.path+'/discoveries',p.ws,{question_id:p.qid});
  const [editing,edit]=createSignal(false), [category,setCategory]=createSignal('');
  const [days,setDays]=createSignal(7), [workspace,setWorkspace]=createSignal(false);
  const [dirty,markDirty]=createSignal(false), [editVersion,remember]=createSignal('');
  let expanded=false;
  const [omitting,dismiss]=createSignal('');
  type Original={title:string;kind:string;text:string};
  const [original,showOriginal]=createSignal<{id:string;value:Original}>();
  let sourceVersionId=0;
  const clearOriginal=()=>{sourceVersionId++;showOriginal(undefined);};
  function readOriginal(id:string) {
    if(original()?.id===id) {clearOriginal();return;}
    clearOriginal();
    const version=sourceVersionId;
    void work(async()=>{
      const value=await readResearch<Original>(p.path+'/discoveries/'+encodeURIComponent(id)+'/original',p.ws);
      if(live() && version===sourceVersionId)showOriginal({id,value});
    });
  }
  const pending=()=>data()?.items.filter(v=>v.state==='proposed'&&!v.inactive).length ?? p.proposed;
  const version=()=>[data()?.revision,data()?.question_revision,!!data()?.expired,!!data()?.local_available].join('/');
  const stale=()=>editing() && version()!==editVersion();
  const begin=()=>{
    const saved=data()?.settings;
    setDays(saved?.days||7);setCategory(saved?.category||'');setWorkspace(!!saved?.workspace);
    remember(version());edit(true);
  };
  const active=()=>p.editable && p.tracking;
  async function load() {
    clearOriginal();markDirty(false);
    await readList();
    if(live() && (!active() || !data()?.permitted)) edit(false);
  }
  const reload=()=>work(load,version);
  function changed() {
    clearOriginal();
    if(expanded) markDirty(true);
  }
  createEffect(on(()=>p.version,changed,{defer:true}));
  createEffect(on([dirty,busy],([refresh,working])=>{
    if(refresh&&!working&&expanded) void reload();
  }));
  onCleanup(listenResearchChanges(kind=>{
    if(kind==='autonomy'||kind==='suggestions'||kind==='record') changed();
  }));
  function check() {
    void work(async()=>{
      const r=await save<{created:string[]}>('/check',{question_id:p.qid},data()!.question_revision);
      await load();
      say(r.created.length?'新线索已列在下方。':'现有材料中没有发现新的可比差异。');
    });
  }
  function subscribe(form?:FormData) {
    if(form && (dirty()||stale())) return;
    void work(async()=>{
      const value=data()!;
      await save('/subscription',{
        question_id:p.qid,question_revision:value.question_revision,enabled:!!form,confirm:!!form,
        days:Number(form?.get('days')||7),workspace:!!form?.has('workspace'),category:form?category():'',
        confirm_public:!!form?.has('confirm_public'),
      },value.revision,'PATCH');
      edit(false);await load();
      say(form?'已开始按范围跟踪，仅提醒新线索。':'已关闭本问题的定期检查。');
    });
  }
  function choose(v:Lead,reason?:string) {
    void work(async()=>{
      const answer=await save<{tracked:string}>('/actions',{
        finding_id:v.finding_id,action:reason?'dismiss':'track',reason,
      },v.revision);
      if (answer.tracked && live()) {p.open(answer.tracked);return;}
      dismiss('');await load();say('已保留原因，这条线索不会重复提醒。');
    });
  }
  return <details class="rd-sources rd-discovery" open={p.autoOpen && p.proposed>0}
    onToggle={e=>{expanded=e.currentTarget.open;clearOriginal();markDirty(expanded);}}>
    <summary>新线索与来源{pending()?` · ${pending()} 条待核对`:''}</summary>
    <Show when={error()}><p role="alert" class="rd-error">{error()}</p>
      <button type="button" disabled={busy()} onClick={()=>void reload()}>重新读取</button></Show>
    <Show when={notice()}><p role="status">{notice()}</p></Show>
    <Show when={busy() && !data()}><small role="status">正在读取线索…</small></Show>
    <Show when={data()}>{d=><>
      <Show when={d().expired}><p>先前的授权已失效，恢复研究不会自动重开来源。</p></Show>
      <Show when={d().active}>
        <p>{!p.tracking||d().paused?'已暂停':'跟踪中'} · 每 {d().settings.days} 天 · 本课题
          {d().settings.workspace?'、工作区知识':''}
          {d().settings.category?'、arXiv '+d().settings.category:''}</p>
        <Show when={d().last}><small>
          {localTime(new Date(d().last*1000).toISOString())} · {status[d().status]||'待检查'}
          {d().stats.scanned!=null?` · 已查看 ${d().stats.scanned} 条`:''}
        </small></Show>
      </Show>
      <Show when={!editing() || !active() || !d().permitted}>
        <div class="rd-actions">
          <Show when={active()}><button type="button" disabled={busy()} onClick={check}>对照课题材料</button></Show>
          <Show when={active() && d().permitted}>
            <button type="button" disabled={busy()} onClick={begin}>{d().active?'调整来源':'定期检查'}</button>
          </Show>
          <Show when={p.editable && (d().active||d().expired)}>
            <button type="button" disabled={busy()} onClick={()=>subscribe()}>关闭定期检查</button>
          </Show>
        </div>
        <Show when={active() && !d().permitted}><small>可单次对照课题材料。定期检查需先在自主研究设置中启用此课题。</small></Show>
      </Show>
      <Show when={editing() && active() && d().permitted}>
        <form onSubmit={e=>{e.preventDefault();subscribe(new FormData(e.currentTarget));}}>
          <p>以此问题的原始材料为参照。沿用自主研究的时段和上限，每个课题每天最多检查一个问题。</p>
          <div class="rd-fields">
            <label>检查间隔<select name="days" onChange={e=>setDays(Number(e.currentTarget.value))}>
              <For each={[7,3,1]}>{day=><option value={day} selected={day===days()}>{day===1?'每天':'每 '+day+' 天'}</option>}</For>
            </select></label>
            <label>外部订阅<select value={category()} onChange={e=>setCategory(e.currentTarget.value)}>
              <option value="">不访问外部来源</option>
              <For each={Object.entries(d().categories)}>{([key,title])=>
                <option value={key} selected={key===category()}>arXiv · {title}</option>}</For>
            </select></label>
          </div>
          <Show when={d().local_available}>
            <label class="rd-check"><input name="workspace" type="checkbox" checked={workspace()} onChange={e=>setWorkspace(e.currentTarget.checked)}/>
              同时检查此工作区的证据与知识页（本地检索）</label>
          </Show>
          <Show keyed when={!stale() && category()}>{value=>
            <label class="rd-check"><input required type="checkbox" name="confirm_public"/>
              允许向 arXiv 获取 {value} 的公开摘要。每次占用 1 轮和 1 次请求，问题和课题内容留在本地。</label>
          }</Show>
          <div class="rd-actions">
            <Show when={stale()} fallback={
              <button type="submit" class="rd-primary" disabled={busy()||dirty()}>{d().active?'确认更新范围':'确认定期检查'}</button>
            }>
              <p role="status">问题或来源已更新。{!d().active?'定期检查当前已关闭。':''}已保留你的选择，请先核对。</p>
              <button type="button" disabled={busy()} onClick={()=>remember(version())}>已核对，保留我的选择</button>
            </Show>
            <button type="button" disabled={busy()} onClick={()=>edit(false)}>取消</button>
          </div>
        </form>
      </Show>
      <For each={d().items}>{v=>
        <details class="rd-entry" open={v.state==='proposed' && !v.inactive}>
          <summary>{v.state==='tracked'?'已跟踪':v.state==='dismissed'?'已略过':v.inactive?'原件或范围已变更':v.kind==='analogy'?'待核对的类比':v.kind==='alignment'?'合并复查建议':'待核对'} · {v.title}</summary>
          <p>{v.change} {v.impact}</p>
          <For each={v.sources}>{source=><div class="rd-line">
            <Show when={source.domain==='project' && source.key} fallback={<small>{source.source}</small>}>
              <button type="button" onClick={()=>p.show(source.key!)}>{source.source}</button></Show>
            <small>{source.version ? sourceVersion(source.version) : ''}</small>
            <Show when={source.locator && /^https:\/\/arxiv\.org\/abs\/\d{4}\.\d{4,5}(v\d+)?$/.test(source.locator)}>
              <a href={source.locator} rel="noopener noreferrer" target="_blank">在 arXiv 查看</a>
            </Show>
            <Show when={source.domain==='workspace' && !v.inactive}>
              <button type="button" aria-expanded={original()?.id===v.finding_id} disabled={busy()}
                onClick={()=>readOriginal(v.finding_id)}>{original()?.id===v.finding_id?'收起原文':'查阅原文'}</button>
            </Show>
          </div>}</For>
          <Show when={!v.inactive && original()?.id===v.finding_id && original()?.value}>{value=>
            <div class="rd-brief"><strong>{value().title}</strong><small>{value().kind} · 原文节选</small>
              <p>{value().text}</p></div>
          }</Show>
          <For each={[...new Set(v.sources.flatMap(s=>s.baseline_id?[s.baseline_id]:[]))]}>{(id,i)=>
            <button type="button" onClick={()=>p.show(id)}>{v.kind==='alignment'?'查看第 '+(i()+1)+' 组基线':'查看共同基线'}</button>
          }</For>
          <Show when={v.parents?.length && !v.inactive}>
            <div class="rd-actions"><For each={v.parents}>{(id,i)=>
              <button type="button" onClick={()=>p.open(id)}>查看相关问题 {i()+1}</button>
            }</For></div>
          </Show>
          <p>{v.check} {v.stop}</p>
          <Show when={v.tracked}>{id=><button type="button" onClick={()=>p.open(id())}>查看新问题</button>}</Show>
          <Show when={v.reason}>{why=><small>{d().reasons[why()]}</small>}</Show>
          <Show when={v.state==='proposed' && p.editable}>
            <Show when={omitting()!==v.finding_id} fallback={<div class="rd-actions">
              <For each={Object.entries(d().reasons)}>{([key,label])=>
                <button type="button" disabled={busy()} onClick={()=>choose(v,key)}>{label}</button>}</For>
              <button type="button" onClick={()=>dismiss('')}>取消</button>
            </div>}>
              <div class="rd-actions">
                <Show when={!v.inactive && active()}>
                  <button type="button" disabled={busy()} onClick={()=>choose(v)}>作为新问题跟踪</button>
                </Show>
                <button type="button" disabled={busy()} onClick={()=>dismiss(v.finding_id)}>略过</button>
              </div>
            </Show>
          </Show>
        </details>
      }</For>
    </>}</Show>
  </details>;
}
