import {For, Show, createSignal, onCleanup, onMount} from 'solid-js';
import {Portal} from 'solid-js/web';
import {explain, readResearch, listenResearchChanges, type AccountView, type Notice} from '../api/researchControl';
import {amount} from './ResearchUsage';
import {StudyButton} from './ResearchStudy';

type Item = Pick<Notice,'notice_id'|'title'|'summary'|'research_id'|'version'|'urgent'> & {workspace_id:string};
type Group = {key:string;count:number;items:Item[]};
type Brief = {groups:Group[];reports?:{research_id:string;title:string}[];timezone:string;usage:null | (Pick<AccountView['usage'],
  'requests'|'tokens'|'reserved_tokens'|'spent_micros'|'reserved_micros'|'unknown_requests'> & {currency:string;timezone:string})};
type Props = {ws?:string; delivery?:string; current:()=>boolean; busy:boolean;
  inspect:(item:Item,target:HTMLButtonElement)=>void};
const names:Record<string,string>={pending:'需要决定',impact:'影响判断',stopped:'停止的路线',progress:'其他进展'};

// Deliberately mounted only on opening. Keep one snapshot while the reader
// scans; no model, background billing request or optimistic read receipt.
export function ResearchBrief(props:Props) {
  const [data,setData]=createSignal<Brief>();
  const [error,setError]=createSignal(''), [loading,setLoading]=createSignal(false);
  let disposed=false, epoch=0;
  onCleanup(()=>{disposed=true;++epoch;});
  async function load(group?:Group) {
    if (loading() || !props.current()) return;
    const request=++epoch;
    setLoading(true);setError('');
    try {
      const result=await readResearch<Brief>('/notice-brief',props.ws,
        {delivery_id:props.delivery||'',section:group?.key||'',offset:group?.items.length||0});
      if (!props.current() || disposed || request!==epoch) return;
      if (!group) {setData(result);return;}
      const extra=result.groups[0];
      if (!extra || extra.count!==group.count || extra.items.some(n=>group.items.some(r=>r.notice_id===n.notice_id))) {
        setError('简报有更新，请刷新查看。');return;
      }
      setData(d=>d && ({...d,groups:d.groups.map(g=>g===group?{...g,items:g.items.concat(extra.items)}:g)}));
    } catch(err) {
      if (props.current() && !disposed && request===epoch) {setData();setError(explain(err));}
    } finally {if(!disposed && request===epoch)setLoading(false);}
  }
  onMount(()=>{
    void load();
    const invalidate=()=>{
      ++epoch;setData();setLoading(false);
      if(props.current())void load();
    };
    onCleanup(listenResearchChanges(kind=>{
      if(['autonomy','record','execution'].includes(kind))invalidate();
    }));
    const updated=(event:Event)=>{
      const scope=(event as CustomEvent).detail?.workspace;
      if(!scope || !props.ws || scope===props.ws)invalidate();
    };
    window.addEventListener('tcode:research-progress',updated);
    onCleanup(()=>window.removeEventListener('tcode:research-progress',updated));
  });
  return <section class="rd-brief" aria-label="简报内容" aria-busy={loading()}>
    <div class="rd-line"><small>{props.delivery?'仅列出仍可查看的原版本':'当前工作区 · '+(data()?.timezone===Intl.DateTimeFormat().resolvedOptions().timeZone?'本地时间':data()?.timezone||'')}</small>
      <button type="button" disabled={loading()} onClick={()=>void load()}>刷新简报</button></div>
    <Show when={error()}><p class="rd-error" role="alert">{error()}</p></Show>
    <Show when={loading()}><p role="status">正在读取简报…</p></Show>
    <Show when={data()}>{brief=><>
      <For each={brief().groups} fallback={<p>{props.delivery?'原记录已更新或不可用。':'今天没有需要汇总的变化。'}</p>}>{group=>
        <div class="rd-entry"><strong>{names[group.key]} · {group.count}</strong>
          <For each={group.items}>{item=>
            <button class="rd-notice" type="button" disabled={props.busy} onClick={e=>props.inspect(item,e.currentTarget)}>
              <span>{item.urgent?'即将到期 · ':''}{item.title}</span><span>{item.summary}</span>
            </button>}</For>
          <Show when={group.count>group.items.length}><button type="button" disabled={loading()}
            onClick={()=>void load(group)}>再看{names[group.key]}（余 {group.count-group.items.length} 项）</button></Show>
        </div>}</For>
      <Show when={!props.delivery && brief().reports?.length}>
        <Show when={brief().reports!.length>1} fallback={
          <StudyButton project={brief().reports![0].research_id} ws={props.ws} label="查看课题专题报告"/>
        }>
          <details><summary>课题专题报告（{brief().reports!.length}）</summary>
            <div class="rd-actions"><For each={brief().reports}>{p=>
              <StudyButton project={p.research_id} ws={props.ws} label={p.title}/>
            }</For></div>
          </details>
        </Show>
      </Show>
      <Show when={brief().usage}>{u=><div class="rd-entry">
        <strong>后台研究用量</strong>
        <p>今日 {u().requests} 次请求，已结算 {u().tokens} token，预留 {u().reserved_tokens} token。</p>
        <p>本月已结算 {amount(u().spent_micros,u().currency)}，预留 {amount(u().reserved_micros,u().currency)}。</p>
        <Show when={u().spent_micros==null || u().reserved_micros==null}>
          <small>部分请求缺少计价信息，费用暂时无法合计。</small>
        </Show>
        <Show when={u().unknown_requests}><p>待核对 {u().unknown_requests} 笔。</p></Show>
        <small>本站点同一账号共享 · {u().timezone}</small>
      </div>}</Show>
    </>}</Show>
  </section>;
}

export function DigestDialog(props:Props & {close:()=>void}) {
  let dialog!:HTMLDialogElement;
  onMount(()=>dialog.showModal());
  onCleanup(()=>dialog.close());
  return <Portal mount={document.querySelector('.studio-shell') || document.body}>
    <dialog ref={dialog} class="rd-dialog" aria-label="科研简报" onKeyDown={e=>e.stopPropagation()}
      onCancel={e=>{e.preventDefault();props.close();}}>
      <div class="rd"><div class="rd-line"><h3>科研简报</h3>
        <button type="button" onClick={props.close}>关闭</button></div>
        <ResearchBrief {...props}/>
      </div>
    </dialog>
  </Portal>;
}
