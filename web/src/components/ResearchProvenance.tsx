import {For,Show,createSignal} from 'solid-js';
import {researchWriter} from '../api/researchControl';
import {sourceVersion,type DecisionInput} from '../api/researchDecision';
import {reviewState} from '../api/researchReview';

type Node={type:string;key:string;version:string;title:string;stale:boolean};
type Trace={
  record:Node;total:number;affected:Node[];sources:Node[];findings:Node[];
  possible:{input_id:string;source:string;relation:string}[];relations:Record<string,string>;uses:Record<string,string>;
  review?:{source_id:string;relation:string;purpose:string;revision:number;reviewer:string};
  issue?:string;
};
const labels:Record<string,string>={input:'材料',decision:'判断',experiment:'后继实验',plan:'计划',protocol:'设计',dataset:'统计复核',finding:'结论',unknown:'缺失'};
export default function ResearchProvenance(props:{path:string;ws?:string;input:DecisionInput;materials:DecisionInput[];
  editable:boolean;changed:()=>void;show:(id:string)=>void}) {
  const key=props.input.input_id, path=props.path+'/provenance';
  const {data,busy,work,load,reload,error,say,notice}=reviewState<Trace>(path+'/'+encodeURIComponent(key),props.ws);
  const write=researchWriter(props.ws);
  const [offset,move]=createSignal(0);
  const options=()=>props.materials.filter(m=>m.input_id!==key&&!m.stale&&m.source_type!=='withdraw');
  const page=(next:number)=>void work(async()=>{await load({offset:next});move(next);});
  const ref=(node:Node)=><p>{labels[node.type]} · {node.title} · {sourceVersion(node.version)} {node.stale?' · 待复核':''}
    <Show when={node.type==='input'}> <button type="button" onClick={()=>props.show(node.key)}>核对原文</button></Show>
  </p>;
  function verify(form:FormData) {
    void work(async()=>{
      await write(path+'/reviews',{input_id:key,source_id:form.get('source_id'),relation:form.get('relation'),
        purpose:form.get('purpose'),confirm:true},data()?.review?.revision||0);
      props.changed();
    });
  }
  return <details class="rd-sources" onToggle={e=>{if(e.currentTarget.open&&!data()) void reload();}}>
    <summary>同源核对与影响范围</summary>
    <Show when={error()}><p class="rd-error" role="alert">{error()}</p>
      <button type="button" onClick={()=>page(0)}>重新读取</button></Show>
    <Show when={notice()}><p role="status">{notice()}</p></Show>
    <Show when={data()}>{info=><>
      <Show when={info().issue}><strong>原件缺失或引用异常，需人工复核。</strong></Show>
      <Show when={info().review}>{r=><p>{r().reviewer} · {info().uses[r().purpose]} · {info().relations[r().relation]} · v{r().revision}</p>}</Show>
      <Show when={info().possible.length}>
        <p>可能同源 · {info().possible.map(v=>v.source).join('、')}</p>
      </Show>
      <Show when={info().sources.length}><details><summary>上游依据 · {info().sources.length}</summary>
        <For each={info().sources}>{ref}</For></details></Show>
      <details><summary>受影响记录 · {info().total}</summary><For each={info().affected}>{ref}</For>
        <Show when={offset()>0}><button type="button" onClick={()=>page(offset()-50)}>上一页</button></Show>
        <Show when={offset()+50<info().total}><button type="button" onClick={()=>page(offset()+50)}>下一页</button></Show>
      </details>
      <Show when={props.editable && !info().record.stale && options().length}>
        <form onSubmit={e=>{e.preventDefault();verify(new FormData(e.currentTarget));}}>
          <label>与哪份材料核对<select required name="source_id">
            <option value="">选择材料</option><For each={options()}>{m=>
              <option selected={m.input_id===info().review?.source_id} value={m.input_id}>{m.source} · {sourceVersion(m.source_version)}</option>
            }</For>
          </select></label>
          <div class="rd-fields">
            <label>本材料用途<select name="purpose" required><option value="">选择用途</option>
              <For each={Object.entries(info().uses)}>{([k,v])=><option selected={k===info().review?.purpose} value={k}>{v}</option>}</For>
            </select></label>
            <label>来源关系<select name="relation" required><option value="">选择关系</option>
              <For each={Object.entries(info().relations)}>{([k,v])=><option selected={k===info().review?.relation} value={k}>{v}</option>}</For>
            </select></label>
          </div>
          <small>来源变化将要求复核相关判断，并撤销相应执行确认。</small>
          <button type="submit" disabled={busy()}>确认来源关系</button>
        </form>
      </Show>
      <Show when={props.editable && !info().record.stale && info().findings.length}>
        <form onSubmit={e=>{
          e.preventDefault();
          const value=new FormData(e.currentTarget).get('finding');
          const finding=info().findings.find(f=>f.key===value);
          if (finding) void work(async()=>{
            await write(path+'/citations',{source_type:'input',source_id:key,source_version:info().record.version,
              finding_id:finding.key,confirm:true},Number(finding.version));
            await load();move(0);say('已记录这份材料与结论的关联。');
          });
        }}>
          <label>哪条结论引用了它<select required name="finding"><option value="">选择结论</option>
            <For each={info().findings}>{n=><option value={n.key}>{n.title} · v{n.version}</option>}</For>
          </select></label>
          <button type="submit" disabled={busy()}>确认引用</button>
        </form>
      </Show>
    </>}</Show>
  </details>;
}
