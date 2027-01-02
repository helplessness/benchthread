import {For,Show,createSignal,onCleanup} from 'solid-js';
import {workspaceQuery,type ResearchExperiment} from '../api/research';
import {listenResearchChanges,localTime,postResearch,readResearch,signalResearchChange} from '../api/researchControl';
import {reviewState,saveResearchBlob} from '../api/researchReview';
import {needs,type ResearchQuestion} from '../api/researchDecision';
import {ReadingPage} from './ResearchReadings';

type Entry={
  ref:string;category:string;version:string;title:string;detail:string;when:string;next_step:string;review:string;limit:string;
  refs:string[];readings:number[];original:string;stale:boolean;locator:string;supersedes?:string;
};
type Copy={title:string;items:Entry[]};
type LocalCopy=Copy & {digest:string;handoff_id:string};
type Preview={preview_digest:string;selection:Copy & {redactions:number};missing:number;total_readings:number};
type History={items:{handoff_id:string;title:string;created_at:string}[];next_cursor?:number;import_enabled:boolean};
const categories:Record<string,string>={question:'问题',experiment:'实验',hypothesis:'假说',plan:'计划',protocol:'设计',
  decision:'判断',failure:'重试条件',statistics:'统计',material:'材料'};

function ReadOnly(props:{value:Copy}) {
  const [filter,select]=createSignal('');
  const [focus,show]=createSignal('');
  const [size,more]=createSignal(30);
  const index=()=>new Map(props.value.items.map(i=>[i.ref,i]));
  const entries=()=>props.value.items.filter(i=>focus()?i.ref===focus():!filter()||i.category===filter()).slice().reverse();
  return <section aria-label="交接内容">
    <p>只读历史 · {props.value.items.length} 条。引用需在当前工作区重新核对。</p>
    <Show when={!focus()} fallback={<button type="button" onClick={()=>show('')}>返回记录</button>}>
      <label>查看内容<select value={filter()} onChange={e=>select(e.currentTarget.value)}>
        <option value="">全部版本</option>
        <For each={Object.entries(categories).filter(([key])=>props.value.items.some(i=>i.category===key))}>
          {([k,v])=><option value={k} selected={filter()===k}>{v}</option>}</For>
      </select></label>
    </Show>
    <div class="rd-copy-list"><For each={entries().slice(0,size())}>{entry=>
      <details class="rd-entry" open={!!focus()}>
        <summary>{categories[entry.category]} · {entry.title} · v{entry.version}{entry.stale?' · 待复核':''}</summary>
        <p>{entry.detail}</p>
        <Show when={entry.review}><p>复核 · {entry.review}</p></Show>
        <Show when={entry.next_step}><p>下一步 · {entry.category==='decision'?(needs[entry.next_step]||entry.next_step):entry.next_step}</p></Show>
        <Show when={entry.limit}><p>范围 · {entry.limit}</p></Show>
        <small>{localTime(entry.when)} {entry.original==='reference'?'仅含出处':''}</small>
        <Show when={entry.locator}><small>来源摘要 {entry.locator}</small></Show>
        <Show when={entry.readings.length}><ReadingPage values={entry.readings}/></Show>
        <div class="rd-actions">
          <Show when={entry.supersedes}><button type="button" onClick={()=>show(entry.supersedes!)}>上一版本</button></Show>
          <For each={entry.refs}>{ref=><button type="button" onClick={()=>show(ref)}>查阅 · {index().get(ref)?.title}</button>}</For>
        </div>
      </details>
    }</For>
      <Show when={size()<entries().length}><button type="button" onClick={()=>more(size()+30)}>更多记录</button></Show>
    </div>
  </section>;
}

function archiveContent(file:File) {
  if (!file || file.size>2*1024*1024 || !file.size) throw new Error('请选择 2 MiB 内的研究交接文件。');
  return new Promise<string>((resolve,reject)=>{
    const reader=new FileReader();
    reader.onload=()=>resolve(String(reader.result).split(',')[1]);
    reader.onerror=()=>reject(new Error('读取失败，请重新选择研究包。'));
    reader.readAsDataURL(file);
  });
}

export default function ResearchHandoff(props:{path:string;ws?:string;readOnly?:boolean;questions:ResearchQuestion[];experiments:ResearchExperiment[]}) {
  const path=props.path+'/handoffs', ws=props.ws;
  const {work,busy,notice,say,data,error,reload,load,live,save,invalidate}=reviewState<History>(path,ws);
  const [stage,choose]=createSignal<''|'export'|'import'|'read'>('');
  const [preview,setPreview]=createSignal<Preview>();
  const [copy,open]=createSignal<LocalCopy>();
  const [removing,setRemoving]=createSignal(false);
  let section!:HTMLDetailsElement,epoch=0,refresh=false;
  let archive='',chosen:object={};
  function reset() {++epoch;archive='';setPreview();open();chosen={};say('');setRemoving(false);}
  function change(to:ReturnType<typeof stage>) {reset();choose(to);}
  // A peer may remove this copy while a detail response is still in flight.
  // Keep the user's independent import/export draft in place.
  function forget() {
    ++epoch;
    if(stage()==='export'||stage()==='import') {refresh=true;return;}
    // Both the same-page event and BroadcastChannel may reach the writer.
    // A second invalidation must not erase its acknowledgement.
    if(stage()==='read')change('');
    invalidate();
    if(section.open)void load().catch(()=>{if(live())say('交接列表已变化，请重新打开。');});
  }
  onCleanup(listenResearchChanges(kind=>{if(kind==='handoff-removed'&&live())forget();}));
  function back() {
    change('');
    if(refresh){refresh=false;invalidate();void reload();}
  }
  function check(form:FormData) {
    void work(async()=>{
      reset();
      if (stage()==='export') {
        chosen={questions:form.getAll('q'),experiments:form.getAll('e'),originals:form.has('readings')};
        if (!form.has('q')&&!form.has('e')) throw new Error('请先勾选一个问题或实验。');
      } else {
        archive=await archiveContent(form.get('file') as File);
        if(!live())return;
      }
      const value=await postResearch<Preview>(path+(archive?'/inspect':'/preview'),archive?{archive}:chosen,ws);
      if(live()) setPreview(value);
    });
  }
  async function read(key:string) {
    const version=++epoch;
    const value=await readResearch<LocalCopy>(path+'/'+encodeURIComponent(key),ws);
    if (live() && version===epoch && section.open) {change('read');open(value);}
  }
  function remove(value:LocalCopy) {
    if(!removing()||props.readOnly||value!==copy())return;
    void work(async()=>{
      await save('/'+encodeURIComponent(value.handoff_id)+'/withdraw',{digest:value.digest,confirm:true},1);
      if(!live())return;
      signalResearchChange('handoff-removed');
      say('已从当前课题移除只读副本。');
      section.querySelector('summary')?.focus();
    });
  }
  function finish() {
    void work(async()=>{
      const consent={confirm:true,preview_digest:preview()!.preview_digest};
      if (stage()==='import') {
        const item=await save<{handoff_id:string;duplicate:boolean}>('/import',{...consent,archive},0);
        await load();await read(item.handoff_id);
        say(item.duplicate?'已打开原有交接记录。':'已导入只读历史，未恢复跟踪或执行授权。');
      } else {
        const response=await fetch('/api/research'+path+'/download?'+workspaceQuery(ws),{
          method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({...chosen,...consent}),
        });
        if(!response.ok) throw new Error((await response.json().catch(()=>({}))).detail||'生成失败，请重新预览。');
        const blob=await response.blob();
        if(live()) {saveResearchBlob(blob,'review.researchpack.zip');say('研究包已生成。');}
      }
    });
  }
  return <details ref={section} class="rd-options rd-handoff" onToggle={e=>{
    if(e.target!==e.currentTarget)return;
    if(e.currentTarget.open){if(!data())void reload();}
    else if(stage()==='read'||!stage()){change('');invalidate();}
  }}>
    <summary>只读研究交接</summary>
    <Show when={data()}>{info=><>
      <Show when={!stage()}>
        <div class="rd-actions">
          <button type="button" disabled={busy()} onClick={()=>change('export')}>选择交接内容</button>
          <Show when={info().import_enabled && !props.readOnly}><button type="button" disabled={busy()} onClick={()=>change('import')}>导入交接包</button></Show>
        </div>
        <For each={info().items}>{row=><button class="rd-line" type="button" disabled={busy()} onClick={()=>void work(()=>read(row.handoff_id))}>
          {row.title} · {localTime(row.created_at)}
        </button>}</For>
        <Show when={info().next_cursor}><button type="button" onClick={()=>void reload({cursor:info().next_cursor!})}>更早的交接</button></Show>
      </Show>
      <Show when={stage()==='export'||stage()==='import'}>
        <form onSubmit={e=>{e.preventDefault();check(new FormData(e.currentTarget));}} onChange={reset}>
          <fieldset disabled={busy()}>
            <Show when={stage()==='export'} fallback={<label>研究交接文件<input type="file" name="file" accept=".zip" required/></label>}>
              <p>选择问题或实验，一起带上相关判断、修订和出处。</p>
              <div class="rd-copy-list">
                <For each={props.questions}>{q=><label class="rd-check"><input type="checkbox" name="q" value={q.question_id}/>{q.text}</label>}</For>
                <For each={props.experiments}>{ex=><label class="rd-check"><input type="checkbox" name="e" value={ex.experiment_id}/>{ex.title}</label>}</For>
              </div>
              <label class="rd-check"><input type="checkbox" name="readings"/>附上所选记录的实测读数</label>
            </Show>
            <small>排除聊天、审批、配置、推送对象和运行状态。原始文件留在原工作区。</small>
            <button type="submit">预览交接内容</button>
          </fieldset>
        </form>
        <Show when={preview()}>{v=><>
          <p>包含 {v().total_readings} 个读数 · {v().missing} 项仅含出处 · 已脱敏 {v().selection.redactions} 处</p>
          <ReadOnly value={v().selection}/>
          <small>{stage()==='export'?'请核对敏感内容。下载的副本无法远程撤回。':'只保存为历史参考。交接内容不授予任何权限。'}</small>
          <button type="button" class="rd-primary" disabled={busy()} onClick={finish}>
            {stage()==='export'?'确认下载交接包':'确认只读导入'}
          </button>
        </>}</Show>
      </Show>
      <Show when={copy()}>{c=><>
        <ReadOnly value={c()}/>
        <Show when={!props.readOnly && info().import_enabled}>
          <Show when={removing()} fallback={<button type="button" disabled={busy()} onClick={()=>setRemoving(true)}>移除此副本</button>}>
            <p role="status">将从当前课题和检索结果中移除这份只读副本。原课题和已下载的文件不受影响。</p>
            <div class="rd-actions">
              <button type="button" disabled={busy()} onClick={()=>setRemoving(false)}>取消</button>
              <button type="button" disabled={busy()} onClick={()=>remove(c())}>确认移除</button>
            </div>
          </Show>
        </Show>
      </>}</Show>
      <Show when={stage()}><button type="button" disabled={busy()} onClick={back}>返回交接列表</button></Show>
    </>}</Show>
    <Show when={notice()}><p role="status">{notice()}</p></Show>
    <Show when={error()}><p class="rd-error" role="alert">{error()}</p></Show>
  </details>;
}
