import {For,Show,createSignal,createEffect,on} from 'solid-js';
import {localTime} from '../api/researchControl';
import {ruleVersion,stageNames,textValue,type QuestionDetails} from '../api/researchDecision';
import {reviewState} from '../api/researchReview';

type Audit={
  check_experience?:{current:{status?:string;prediction?:string;observed_check?:string};verified:number;
    counts:Record<string,number>;excluded:Record<string,number>;
    examples?:Record<string,{field:string;predicted:string;observed:string;label:string;checked_at:string}>};
  revision:number;name:string;recommend:boolean;retired:boolean;
  origins:Record<string,string>;before:Record<string,string>;
  review?:{current:boolean;note_id:string;sealed_at:string;result:string;action_label:string;original:string;
    opinion:{eligible:boolean;reason:string;bounds?:number[];threshold?:number}};
  trial?:{adopted:boolean;before:string;data_kind:string};
  ready?:{source:string;input_id:string;count:number;expected:string};locked?:{expected:string};
  holdout?:{sample:string;source:string;input_id:string};result?:{passed:boolean};
  summary:{verified:number;failed:number;unresolved:number;inactive:number;can_draft:boolean;declined:number;
    unchanged:number;simulation:number;replay:number;unknown:number;reused:number;inapplicable:number;
    matching:number;matching_designs:number;fewer_values:number;reported_failure:number};
  draft?:{title:string;scope:string;steps:string[];stop:string};
};
const comparisons:Record<string,string>={agree:'与原判断一致',disagree:'与原判断有分歧',changed:'材料或适用范围已变'};
const outcomes:Record<string,string>={
  supported:'支持',counter:'不支持',pending:'等待首次测量',no_followup:'等待独立结果',
  invalid:'依据已变',duplicate:'重复样本',inapplicable:'不适用',failed:'测量失败',
  simulation:'模拟',replay:'回放',unverified:'来源待核对',sufficient:'现有材料足够',unresolved:'尚不能区分',
};
type Props={path:string;ws?:string;qid:string;detail:QuestionDetails;allow:boolean;editable:boolean;tracking:boolean;
  note:(stage:string,note:string)=>void;refresh:()=>void};

export default function ResearchMethodReview(p:Props) {
  const {work,save,load,reload,busy,notice,say,data,error,live}=reviewState<Audit>(
    p.path+'/method-reviews',p.ws,{question_id:p.qid});
  const [trying,setTrying]=createSignal(false);
  const allowed=()=>p.allow && p.editable && p.tracking;
  createEffect(on(()=>[p.detail?.question?.revision,p.detail?.decision?.decision_id,
    p.detail?.method_events.length].join('/'),()=>{
      if (data() && p.allow && !busy() && !trying())
        void work(()=>load(),()=>[data()?.revision,data()?.ready?.input_id,data()?.review?.current].join('/'));
    },{defer:true}));
  const commit=(step:string,more:object={})=>void work(async()=>{
    const value=data()!;
    await save('',{question_id:p.qid,step,confirm:true,...more},value.revision);
    setTrying(false);
    await load();
    if (!live()) return;
    if (['skip','adopt','validate'].includes(step)) p.refresh();
    if(step==='adopt') say('已登记核对方式。补充计数后可锁定判断。');
    if(step==='skip') say('已记录未采用。');
  });
  return <details class="rd-method-review" onToggle={e=>{if(p.allow&&e.currentTarget.open&&!trying()) void reload();}}>
    <summary>独立复核与方法记录{p.detail.method_events.length?` · ${p.detail.method_events.length}`:''}</summary>
    <Show when={error()}><p role="alert" class="rd-error">{error()}</p>
      <button type="button" disabled={busy()} onClick={()=>void reload()}>重新读取</button></Show>
    <Show when={notice()}><p role="status">{notice()}</p></Show>
    <Show when={busy() && !data()}><small role="status">正在读取复核记录…</small></Show>
    <Show when={data()}>{d=><>
      <Show when={d().check_experience}>{audit=><section class="rd-entry" aria-label="同条件核对">
        <strong>可比核对 {audit().verified} 次 · 支持 {audit().counts.supported} 次，不支持 {audit().counts.counter} 次</strong>
        <Show when={audit().current.status}>{status=><p>本次进展　{outcomes[status()]||'待核对'}</p>}</Show>
        <details><summary>哪些结果计入</summary>
          <p>只统计条件、分组与标签版本相同，有独立后续结果的首次核对。记录供复核，不会自动改变建议或执行计算。</p>
          <Show when={audit().current.prediction}>{value=><p>事前预测　{value()}</p>}</Show>
          <For each={['counter','supported']}>{name=><Show when={audit().examples?.[name]}>{v=><div>
            <strong>{name==='counter'?'最近的反例':'最近的支持记录'}</strong>
            <p>{v().field}　预测 {v().predicted}，实测 {v().observed}</p>
            <small>标签 {v().label} · {localTime(v().checked_at)}</small>
          </div>}</Show>}</For>
          <For each={Object.entries(audit().counts).filter(([k,v])=>v>0 && k!=='supported' && k!=='counter')}>
            {([name,count])=><p>{outcomes[name]||'其他未计入'} · {count} 次</p>}
          </For>
          <Show when={Object.keys(audit().excluded).length}><p>另有 {Object.values(audit().excluded).reduce((a,b)=>a+b,0)} 条读数不符合事先确定的条件。</p></Show>
        </details>
      </section>}</Show>
      <Show when={allowed() && !d().review?.current}>
        <div class="rd-actions">
          <button type="button" disabled={busy()} onClick={()=>commit('review')}>按原件独立复算</button>
          <small>本地规则先复算，再与原判断对照。不会调用模型。</small>
        </div>
      </Show>
      <Show when={d().recommend}><p>本课题已有 {d().summary.matching} 次相同门槛和分组结构的复核。可先补一个配对计数，仍需核对来源。</p></Show>
      <Show when={d().review}>{r=><div class="rd-entry">
        <strong>{r().current?comparisons[r().result]:'上次复算 · 依据已更新'} · {r().action_label}</strong>
        <p>{r().opinion.reason}</p>
        <Show when={r().opinion.bounds}>{bounds=><p>仅 B 答对 {bounds().join(' 至 ')} 个 · 门槛 {r().opinion.threshold}</p>}</Show>
        <details><summary>原判断与复算时间</summary>
          <p>{r().original}</p><small>{localTime(r().sealed_at)} · 同数据复算，未使用独立新样本</small>
        </details>
        <Show when={allowed() && r().current && !d().trial && r().result==='agree' && r().opinion.eligible}>
          <Show when={trying()} fallback={<div class="rd-actions">
            <button type="button" disabled={busy()} onClick={()=>setTrying(true)}>试用最小证据法</button>
            <button type="button" disabled={busy()} onClick={()=>commit('skip',{review_id:r().note_id})}>暂不采用</button>
          </div>}>
            <form onSubmit={e=>{
              e.preventDefault();const form=new FormData(e.currentTarget);
              commit('adopt',{review_id:r().note_id,before:form.get('before'),data_kind:form.get('data_kind')});
            }}>
              <p>这次只补一个计数。先登记原本打算查什么，之后用新批次检验。</p>
              <div class="rd-fields">
                <label>原本计划<select name="before" required>
                  <option value="">选择一种</option>
                  <For each={Object.entries(d().before)}>{([key,label])=><option value={key}>{label}</option>}</For>
                </select></label>
                <label>数据类别<select name="data_kind">
                  <For each={Object.entries(d().origins)}>{([key,label])=><option value={key}>{label}</option>}</For>
                </select></label>
              </div>
              <div class="rd-actions">
                <button type="submit" disabled={busy()}>登记这次试用</button>
                <button type="button" disabled={busy()} onClick={()=>setTrying(false)}>取消</button>
              </div>
            </form>
          </Show>
        </Show>
      </div>}</Show>
      <Show when={d().trial?.adopted}>
        <p>{d().name} · {d().origins[d().trial!.data_kind]} · 原计划核对{d().before[d().trial!.before]}</p>
        <Show when={!d().retired} fallback={<p class="rd-warn">原件已发生变化。本次结果不再计入推荐。</p>}>
          <Show when={d().result}>{result=>
            <p>{result().passed?'新批次与预测一致':'新批次与预测不同，需收窄适用范围'}。单次结果不能证明方法普遍有效。</p>
          }</Show>
          <Show when={!d().result && allowed()}>
            <Show when={d().ready}>{input=><div class="rd-confirm">
              <p>{input().source} · {input().count} 个。预测新批次仍需{input().expected}。</p>
              <button type="button" disabled={busy()} onClick={()=>commit('lock',{input_id:input().input_id})}>锁定本次预测</button>
            </div>}</Show>
            <Show when={d().locked && !d().holdout}><p>已锁定。等待下一个相同判据、不同样本的跟踪问题，沿用已有记录即可。</p></Show>
            <Show when={d().holdout}>{v=><div class="rd-confirm">
              <p>下一批 · {v().sample} · {v().source}</p>
              <p>请核对两批数据来源独立，且同为{d().origins[d().trial!.data_kind]}。</p>
              <button type="button" disabled={busy()} onClick={()=>commit('validate',{
                input_id:v().input_id,data_kind:d().trial!.data_kind})}>确认独立并比对</button>
            </div>}</Show>
          </Show>
        </Show>
      </Show>
      <Show when={d().trial || d().summary.verified || d().summary.failed || d().summary.reported_failure}>
        <details><summary>本课题的方法验证范围</summary>
          <p>实测后续一致 {d().summary.verified} · 不一致 {d().summary.failed} · 等待结果 {d().summary.unresolved} · 依据变化 {d().summary.inactive}</p>
          <p>模拟 {d().summary.simulation} · 历史 {d().summary.replay} · 未核实 {d().summary.unknown} · 重复 {d().summary.reused}</p>
          <p>未采用 {d().summary.declined} · 未减少所需数据 {d().summary.unchanged} · 不适用 {d().summary.inapplicable}</p>
          <Show when={d().summary.matching}>
            <p>与本次判据相符 {d().summary.matching} 次 · 共 {d().summary.matching_designs} 种设计。
              按登记时的计划，合计少核对 {d().summary.fewer_values} 个数值。</p>
          </Show>
          <Show when={d().summary.reported_failure}>
            <p class="rd-warn">有 {d().summary.reported_failure} 条失败反馈，已暂停推荐和整理草稿。</p>
          </Show>
          <small>实测与独立性由使用者确认。个人反馈不计入实测结果，少填数据不能证明判断更准确。</small>
          <Show when={allowed() && d().summary.can_draft && !d().draft}>
            <div class="rd-actions"><button type="button" disabled={busy()} onClick={()=>commit('draft')}>整理工作流草稿</button></div>
          </Show>
          <Show when={d().draft}>{outline=><div class="rd-entry">
            <strong>{outline().title} · 待评审草稿</strong><p>{outline().scope}</p>
            <ol><For each={outline().steps}>{step=><li>{step}</li>}</For></ol>
            <p>{outline().stop}</p><small>仅供审阅，未安装或执行。</small>
          </div>}</Show>
        </details>
      </Show>
    </>}</Show>
    <For each={p.detail.method_events}>{m=><div class="rd-entry">
      {stageNames[m.stage]} · {ruleVersion(m.rules_version)} · {localTime(m.recorded_at)}<p>{m.note}</p>
    </div>}</For>
    <Show when={p.editable}>
      <details><summary>补记个人反馈</summary>
        <form onSubmit={e=>{e.preventDefault();const form=new FormData(e.currentTarget);
          p.note(textValue(form,'stage'),textValue(form,'note'));}}>
          <label>本次记录<select name="stage"><For each={Object.entries(stageNames)}>{([k,v])=><option value={k}>{v}</option>}</For></select></label>
          <label>说明（选填）<input name="note" maxLength={160}/></label>
          <button type="submit" disabled={busy()}>保存方法记录</button>
        </form>
      </details>
    </Show>
  </details>;
}
