import {For,Show,createSignal} from 'solid-js';
import type {ResearchHypothesis} from '../api/research';
import type {DecisionInput,ResearchPlan} from '../api/researchDecision';
import {localTime,signalResearchChange} from '../api/researchControl';
import {reviewState,designs,timing,expected,effects,warnings,type StudyView,type Observations,type Study} from '../api/researchReview';
import {StudyForm} from './ResearchStudyForm';
import {StudyData} from './ResearchStudyData';

const format=(n:number|null|undefined)=>n==null?'不可估':Number(n.toPrecision(6)).toString();

function AnalysisSummary(props:{data:Observations;study:Study}) {
  const d=()=>props.data, r=()=>d().result, summary=()=>r().summary, unit=()=>d().metadata.unit;
  return <section class="rd-brief" aria-label="统计复核结果">
    <strong>{d().stale?'原依据已变化 · ':''}{r().evidence==='registered_estimate'?'按登记设计估计':'描述统计'}
      {' · '}{timing[r().timing]}</strong>
    <p>读数 {summary().n} · 独立单元 {r().independent_n??'未知'} · 缺失 {r().missing} · 离群 {summary().outliers}</p>
    <Show when={r().groups.length<=1} fallback={<For each={r().groups}>{g=>
      <p>{[g.stratum,g.group].filter(Boolean).join(' · ')} · {g.n} 条 · 均值 {format(g.mean)} {unit()} · 标准差 {format(g.sd)} · 中位数 {format(g.median)}</p>
    }</For>}>
      <p>均值 {format(summary().mean)} {unit()} · 标准差 {format(summary().sd)} · 中位数 {format(summary().median)}</p>
    </Show>
    <For each={r().strata}>{s=><Show when={s.estimate!=null}>
      <p>{s.stratum} {props.study.body.design==='single'?'独立单元均值':'差值'} {format(s.estimate)} {unit()}
        <Show when={s.interval}> · 95% 区间 {s.interval?.map(format).join(' 至 ')}</Show>
        <Show when={s.p_adjusted!=null}> · 双侧符号检验 p = {format(s.p_adjusted)}</Show>
      </p>
      <Show when={s.practical!=null && !d().stale}><small>本次估计{s.practical?'达到':'未达到'}计划幅度，限当前条件。</small></Show>
    </Show>}</For>
    <Show when={!d().stale && r().evidence==='registered_estimate'}>
      <For each={r().effects}>{effect=>{
        const p=()=>props.study.body.predictions.find(p=>p.prediction_id===effect.prediction_id);
        return <p>{p()?.statement} · v{p()?.revision} · {effects[effect.relation]}</p>;
      }}</For>
    </Show>
    <small>{r().warnings.map(w=>warnings[w]).filter(Boolean).join(' · ')}</small>
    <details><summary>统计方法与来源</summary>
      <p>{d().source} · 版本 {d().metadata.source_version} · {d().metadata.method} · {d().metadata.conditions}</p>
      <p>{d().metadata.origin==='measurement'?'声明为实测，待核实':d().metadata.origin==='prediction'?'计算预测':'文献报告'}
        {' · '}设计 v{props.study.revision} · {localTime(d().created_at)}</p>
      <Show when={d().metadata.edit_row!=null}><p>更正了第 {d().metadata.edit_row!+1} 行</p></Show>
      <For each={r().groups}>{g=><p>{g.stratum} {g.group} 四分位数 {format(g.q1)}、{format(g.q3)} {unit()}</p>}</For>
      <p>{r().algorithm} · 随机种子 {r().seed}</p>
      <Show when={r().draws}><p>按独立单元重抽样 {r().draws} 次，百分位区间。
        {(r().comparisons||0)>1?'对 '+r().comparisons+' 项比较使用 Bonferroni 校正。':''}符号检验只核对方向。</p></Show>
      <small>输入摘要 {r().input_digest}</small>
    </details>
  </section>;
}

export default function ResearchMethods(props:{path:string;ws?:string;plan:ResearchPlan;revision:number;editable:boolean;
  materials:DecisionInput[];hypotheses:ResearchHypothesis[];busy:boolean}) {
  const state=reviewState<StudyView>(props.path+'/methods',props.ws,{experiment_id:props.plan.experiment_id});
  const {data,load,reload,busy,error,notice,say,work,save}=state;
  const results=reviewState<{items:{identifier:string;level:string;tool?:string;version?:string;issues:string[]}[];scope:string}>(
    props.path+'/methods/reproduction',props.ws,{experiment_id:props.plan.experiment_id});
  const [edit,setEdit]=createSignal<''|'study'|'data'|'note'>('');
  const [chosen,choose]=createSignal('');
  const [row,setRow]=createSignal<number>();
  const [history,setHistory]=createSignal('');
  const start=(key:'study'|'data'|'note')=>{say('');setEdit(key);};
  const protocol=()=>data()?.protocols[0];
  const viewing=()=>data()?.protocols.find(p=>p.protocol_id===history())||protocol();
  const current=()=>viewing() && viewing()===protocol() && protocol()?.plan_revision===props.revision;
  const studies=()=>data()?.datasets.filter(item=>item.protocol_id===viewing()?.protocol_id)||[];
  const item=()=>studies().find(item=>item.dataset_id===chosen())||studies()[0];
  const disabled=()=>props.busy||busy();
  function register(draft:object) {
    void work(async()=>{
      await save('/protocols',{...draft,plan_revision:props.revision},protocol()?.revision??0);
      signalResearchChange('execution');
      await load();setHistory('');choose('');setEdit('');say('研究设计已保存。');
    });
  }
  function analyze(draft:()=>Promise<object>) {
    void work(async()=>{
      const body=await draft();
      if (!state.live()) return;
      const result=await save<{dataset_id:string;duplicate:boolean}>('/datasets',body,studies().length);
      await load();choose(result.dataset_id);setEdit('');setRow();
      say(result.duplicate?'已找到相同记录。':'已保存复核结果。');
    });
  }
  function correct(d:Observations,index:number,value:string) {
    const metadata=d.metadata;
    analyze(async()=>({
      protocol_id:d.protocol_id,source:d.source,method:metadata.method,conditions:metadata.conditions,unit:metadata.unit,
      confirm:true,supersedes_id:d.dataset_id,edit_row:(d.offset||0)+index,
      correction:{...d.rows![index],value:value===''?null:Number(value)},
    }));
  }
  const page=(d:Observations,offset:number)=>{setRow();void reload({dataset_id:d.dataset_id,offset});};
  return <details class="rd-options rd-methods" onToggle={e=>{
    if(e.currentTarget.open && !data()) void reload();
  }}>
    <summary>研究设计与统计复核</summary>
    <Show when={error()}><p class="rd-error" role="alert">{error()}</p>
      <button type="button" disabled={disabled()} onClick={()=>void reload()}>刷新记录</button></Show>
    <Show when={notice()}><p role="status" class="rd-result">{notice()}</p></Show>
    <Show when={data()} fallback={<Show when={busy()}>正在读取设计…</Show>}>{info=>
      <>
        <For each={info().notes}>{note=><p class="rd-help">{note.title} · {note.condition}。重试条件为{note.retry}。</p>}</For>
        <Show when={info().protocols.length>1&&!edit()}><label>设计版本<select disabled={disabled()} onChange={e=>{setHistory(e.currentTarget.value);choose('');setRow();}}>
          <For each={info().protocols}>{p=><option selected={viewing()?.protocol_id===p.protocol_id} value={p.protocol_id}>
            v{p.revision} · {timing[p.timing]} · {localTime(p.locked_at)}
          </option>}</For>
        </select></label></Show>
        <Show when={viewing()} fallback={<p>沿用本实验的判据，补充独立单元或直接做描述统计。</p>}>{p=>
          <details>
            <summary>设计 v{p().revision} · {info().tasks[p().body.task][0]} · {designs[p().body.design]} · {timing[p().timing]}</summary>
            <p>计划 v{p().plan_revision} · {localTime(p().locked_at)} · {p().body.purpose}</p>
            <p>主指标 · {p().body.rule.metric}</p>
            <Show when={p().body.comparisons.length>1}>
              <p>其他比较 · {p().body.comparisons.slice(1).join('、')} · {p().body.multiple==='bonferroni'?'Bonferroni 校正':'仅探索'}</p>
            </Show>
            <For each={p().body.predictions}>{pred=><p>{pred.statement} · v{pred.revision} · {expected[pred.expected]}<br/>
              <small>{pred.premise} · 反例条件为{pred.counterexample}</small></p>}</For>
            <p>{p().body.next_check}。{p().body.stop}。</p>
            <Show when={p().body.changes}><p>修订原因 · {p().body.changes}</p></Show>
          </details>
        }</Show>
        <Show when={props.editable && !edit() && row()===undefined}>
          <div class="rd-actions">
            <Show when={current()}><button type="button" class="rd-primary" disabled={disabled()} onClick={()=>start('data')}>复核数据</button></Show>
            <button type="button" disabled={disabled()} onClick={()=>{setHistory('');start('study');}}>{protocol()?'修订设计':'登记研究设计'}</button>
            <button type="button" disabled={disabled()} onClick={()=>start('note')}>记录重试条件</button>
          </div>
        </Show>
        <Show when={edit()==='study'}><StudyForm busy={disabled()} plan={props.plan} materials={props.materials} old={protocol()} tasks={info().tasks}
          hypotheses={props.hypotheses} lock={register} close={()=>setEdit('')}/></Show>
        <Show when={edit()==='data' && current()}><StudyData study={protocol()!} busy={disabled()}
          materials={props.materials} analyze={analyze} close={()=>setEdit('')}/></Show>
        <Show when={edit()==='note'}>
          <form onSubmit={e=>{
            e.preventDefault();const form=new FormData(e.currentTarget);
            void work(async()=>{
              await save('/notes',{subject:item()?.dataset_id||props.plan.experiment_id,kind:form.get('issue')},
                item()?viewing()!.revision:props.plan.hypothesis_revision);
              await load();setEdit('');say('已记录，条件变化后仍可重试。');
            });
          }}>
            <label>当前问题 · {item()?.source||'实验'}<select name="issue">
              <For each={Object.entries(info().failures).filter(([k])=>!['negative','counter'].includes(k)||
                item()?.result.effects.some(e=>e.relation==='inconsistent'))}>{([k,v])=><option value={k}>{v}</option>}</For>
            </select></label>
            <div class="rd-actions"><button type="submit" disabled={disabled()||item()?.stale}>保存重试条件</button>
              <button type="button" disabled={disabled()} onClick={()=>setEdit('')}>取消</button></div>
          </form>
        </Show>
        <Show when={studies().length>1&&!edit()}><label>复核记录<select disabled={disabled()} onChange={e=>{choose(e.currentTarget.value);setRow();}}>
          <For each={studies()}>{d=><option selected={item()?.dataset_id===d.dataset_id} value={d.dataset_id}>
            {d.source} · {localTime(d.created_at)}{d.stale?' · 需重查':''}
          </option>}</For>
        </select></label></Show>
        <Show when={item() && !edit() ? item():undefined}>{d=>
          <>
            <AnalysisSummary data={d()} study={viewing()!}/>
            <div class="rd-actions">
              <button type="button" disabled={disabled()} onClick={()=>page(d(),0)}>核对读数</button>
              <Show when={d().metadata.sha256}><button type="button" disabled={disabled()}
                onClick={()=>void work(()=>state.download('/datasets/'+encodeURIComponent(d().dataset_id)+'/original',
                  d().metadata.filename?.toLowerCase().endsWith('.tsv')?'observations.tsv':'observations.csv'))}>下载原件</button></Show>
            </div>
            <Show when={d().rows}>
              <div class="rd-actions">
                <button type="button" disabled={disabled()||!d().offset} onClick={()=>page(d(),d().offset!-20)}>前 20 行</button>
                <span>{d().offset!+1}–{d().offset!+d().rows!.length} / {d().n}</span>
                <button type="button" disabled={disabled()||d().offset!+20>=d().n} onClick={()=>page(d(),d().offset!+20)}>后 20 行</button>
              </div>
              <For each={d().rows}>{(r,i)=><div class="rd-line">
                <span>{(d().offset||0)+i()+1} · {[r.unit_id,r.group,r.pair_id].filter(Boolean).join(' ')} {r.value??'缺失'} {d().metadata.unit}</span>
                <Show when={props.editable && current() && !d().stale && !d().metadata.input_ids.length}>
                  <Show when={row()===i()} fallback={<button type="button" disabled={disabled()} aria-label={'更正第 '+((d().offset||0)+i()+1)+' 行'}
                    onClick={()=>setRow(i())}>更正</button>}>
                    <form class="rd-actions" onSubmit={e=>{e.preventDefault();correct(d(),i(),String(new FormData(e.currentTarget).get('replacement')));}}>
                      <label>新读数（空值表示缺失）<input type="number" step="any" name="replacement" value={r.value??''}/></label>
                      <button type="submit" disabled={disabled()}>保存更正</button>
                      <button type="button" disabled={disabled()} onClick={()=>setRow()}>取消</button>
                    </form>
                  </Show>
                </Show>
              </div>}</For>
              <Show when={d().metadata.input_ids.length}><small>沿用的批次请从原材料更正。</small></Show>
            </Show>
          </>
        }</Show>
      </>
    }</Show>
    <details onToggle={e=>{if(e.currentTarget.open)void results.reload();}}>
      <summary>核对计算回执与复现条件</summary>
      <Show when={results.error()}><p role="alert">{results.error()}</p></Show>
      <Show when={results.busy()} fallback={<Show when={results.data()}>{r=><>
        <small>{r().scope}</small>
        <For each={r().items} fallback={<p>当前无已受理的目标作业。</p>}>{entry=>
          <div class="rd-entry">
            <strong>{entry.level}</strong>
            <p>{[entry.tool,entry.version,entry.identifier].filter(Boolean).join(' · ')}</p>
            <small>{entry.issues.join(' · ')}</small>
          </div>
        }</For>
      </>}</Show>}>正在核对回执…</Show>
    </details>
  </details>;
}
