import {ruleVersion,sourceVersion} from '../api/researchDecision';
import {For, Show, createSignal} from 'solid-js';
import type {ResearchExperiment, ResearchHypothesis} from '../api/research';
import {postResearch, researchWriter} from '../api/researchControl';
import {choices, textValue, type DecisionInput, type PlanPreview, type PlanView, type ResearchPlan, type ResearchQuestion,
  type RouteDecision} from '../api/researchDecision';
import {batchSources,sameMeasurement,type LiveGoal} from '../utils/researchSources';
import {Judgment} from './ResearchJudgment';

export function PlanSummary(props:{plan:ResearchPlan;version?:number}) {
  const p = () => props.plan, rule = () => p().observation;
  return <section aria-label="科研计划摘要" class="rd-help">
    <h4>计划 {props.version || ''} · {p().purpose}</h4>
    <p>{p().prospective?'事前登记':'已有材料，作为事后补充'} · {ruleVersion(p().rules_version)}</p>
    <p>主假说（版本 {p().hypothesis_revision}）{p().hypothesis.statement}</p>
    <Show when={p().alternative}>{h=><p>备选假说（版本 {p().alternative_revision}）{h().statement}</p>}</Show>
    <p>{rule().method}，{rule().conditions}。{rule().metric} {rule().statistic==='delta'?'与基线之差':'均值'}
      {rule().direction==='le'?' ≤ ':' ≥ '}{rule().threshold} {rule().unit}。至少 {rule().min_repeats} 次读数。
      {rule().baseline_required && '需要基线。'}</p>
    <p>达标后{choices[p().met]}，未达标时{choices[p().missed]}。{p().next_check}</p>
    <small>{p().stop_condition}</small>
  </section>;
}

export default function ResearchPlanForm(props:{path:string; ws?:string; mode:string; current:PlanView;
  experiment:ResearchExperiment; hypotheses:ResearchHypothesis[]; questions:ResearchQuestion[]; live?:LiveGoal;
  materials:DecisionInput[]; onSaved:()=>void; onCancel:()=>void}) {
  const ex=props.experiment;
  const previous=props.current.plan;
  const prev=previous?.experiment_id===ex.experiment_id ? previous : null;
  const primary=props.hypotheses.find(h=>h.hypothesis_id===ex.hypothesis_id);
  const write=researchWriter(props.ws);
  const [preview,setPreview]=createSignal<PlanPreview>();
  const [comparison,setComparison]=createSignal<{original?:{hypothesis_id:string;uses:number};proposed:RouteDecision}>();
  const [busy,setBusy]=createSignal(false), [issue,setIssue]=createSignal('');
  const [takeover,setTakeover]=createSignal(false);
  const accepted=props.hypotheses.filter(h=>['approved','testing'].includes(h.status) && h.hypothesis_id!==ex.hypothesis_id);
  const batches=batchSources(ex,props.live);
  const options=[
    ...batches.map(s=>({label:s.title,rule:s.batch})),
    ...props.materials.filter(m=>m.experiment_id===ex.experiment_id && !m.stale && m.batch)
      .map(m=>({label:m.source+'（'+sourceVersion(m.source_version)+'）',rule:m.batch!})),
  ].filter(s=>s.rule.kind==='measurement');
  const identical = options.every(s=>sameMeasurement(options[0].rule,s.rule) &&
    s.rule.threshold===options[0].rule.threshold && s.rule.direction===options[0].rule.direction &&
    s.rule.min_repeats===options[0].rule.min_repeats);
  const [template,choose]=createSignal(prev?-2:options.length && identical?0:-1);
  const rule = () => template()===-2 ? prev?.observation : options[template()]?.rule;
  const [linked,link]=createSignal(prev?.question_id || '');
  const question=()=>props.questions.find(q=>q.question_id===linked());
  const purpose = () => prev?.purpose || question()?.text || ex.reason || primary?.statement || ex.title;
  const [met,setMet]=createSignal(prev?.met || 'VERIFY');
  const [missed,setMissed]=createSignal(prev?.missed || 'REVIEW');
  const [alt,setAlt]=createSignal(prev?.alternative_id || '');
  const [statistic,setStatistic]=createSignal(prev?.observation.statistic || 'mean');
  const [direction,setDirection]=createSignal(rule()?.direction || 'le');
  const limits=previous?.limits;
  const [nextCheck, setNextCheck] = createSignal(prev?.next_check || '');
  let draft:object;
  const reset = () => {setPreview();setComparison();setTakeover(false);setIssue('');};
  const values = (el:HTMLFormElement) => {
    const data = new FormData(el);
    const field = (key:string)=>textValue(data,key);
    const alternate = accepted.find(h=>h.hypothesis_id===alt());
    const q = question();
    return {experiment_id:ex.experiment_id,hypothesis_revision:ex.hypothesis_revision,
      observations_seen:!!batches.length || !!previous?.observations_seen,
      purpose:field('purpose') || purpose().slice(0,2000),
      alternative_id:alternate?.hypothesis_id||'',alternative_revision:alternate?.revision||0,
      question_id:q ? q.question_id : '',question_revision:q ? q.revision : 0,
      observation:{metric:field('metric'),unit:field('unit'),method:field('method'),conditions:field('conditions'),
        min_repeats:+field('repeats'),statistic:statistic(),threshold:+field('threshold'),
        direction:direction(),baseline_required:data.has('base') || statistic()==='delta'},
      step_id:field('step'),met:met(),missed:missed(),next_check:field('next'),
      limits:{...limits,max_runs:+field('runs'),max_minutes:+field('minutes')}};
  };
  const submit = async (el:HTMLFormElement, compare:boolean) => {
    if (busy()) return;
    const fields = values(el);
    reset(); setBusy(true);
    try {
      draft = {...fields,mode:compare || props.mode==='shadow'?'shadow':'suggest'};
      const path = props.path+'/research-plans/';
      if (compare) setComparison(await write(path+'compare',{plan:draft},props.current.revision));
      else setPreview(await postResearch<PlanPreview>(path+'preview',draft,props.ws));
    } catch (err) {setIssue((err as Error).message);}
    finally {setBusy(false);}
  };
  const save = async () => {
    const data = preview();
    if (!data || busy()) return;
    setIssue('');setBusy(true);
    try {
      await write(props.path+'/research-plans/confirm',{plan:draft,take_over:takeover(),preview_digest:data.preview_digest},data.revision);
      props.onSaved();
    } catch(err) {setIssue((err as Error).message);}
    finally {setBusy(false);}
  };
  return <section class="rd-section">
    <form onInput={reset} onSubmit={e=>{e.preventDefault();void submit(e.currentTarget,false);}}>
      <fieldset disabled={busy()}>
        <legend>{prev?'修订判定条件':'设置判定条件'}</legend>
        <p>{primary?.statement || ex.title} · 假说版本 {ex.hypothesis_revision}</p>
        <Show when={batches.length || options.length}>
          <p>实验已有读数，本次计划按事后补充记录。</p>
        </Show>
        <Show when={props.questions.length}>
          <label>关联跟踪问题（可选）<select name="question" value={linked()} onChange={e=>{link(e.currentTarget.value);reset();}}>
            <option value="">不关联问题</option>
            <For each={props.questions}>{q=><option selected={linked()===q.question_id} value={q.question_id}>{q.text}</option>}</For>
          </select></label>
          <Show when={prev?.question_id && linked()!==prev.question_id}><p class="rd-warn">保存后将更改原计划关联的问题。</p></Show>
          <Show when={prev?.question_id && linked()===prev.question_id && prev.question_revision!==question()?.revision}>
            <p class="rd-warn">关联问题有更新。保存后将采用所选问题的最新版本。</p>
          </Show>
        </Show>
        <Show when={options.length}>
          <label>沿用测量条件<select value={String(template())} onChange={e=>{
            choose(+e.currentTarget.value);setDirection(rule()?.direction||'le');reset();
          }}>
            <Show when={prev}><option value="-2">原计划</option></Show>
            <option value="-1">自己填写</option>
            <For each={options}>{(s,i)=><option value={i()}>{s.label}</option>}</For>
          </select></label>
        </Show>
        <div class="rd-fields">
          <label>指标<input name="metric" required maxLength={80} value={rule()?.metric || ''}/></label>
          <label>单位<input name="unit" required maxLength={40} value={rule()?.unit || ''}/></label>
          <label>测量方法<input name="method" required maxLength={160} value={rule()?.method || ''}/></label>
          <label>实验条件<input name="conditions" required maxLength={400} value={rule()?.conditions || ''}/></label>
        </div>
        <div class="rd-fields">
          <label>达标方向<select name="direction" value={direction()} onChange={e=>setDirection(e.currentTarget.value==='ge'?'ge':'le')}>
            <option value="le">不超过 ≤</option><option value="ge">不低于 ≥</option>
          </select></label>
          <label>判定阈值<input name="threshold" type="number" step="any" required value={rule()?.threshold??''}/></label>
          <label>最少重复次数<input name="repeats" type="number" required min="1" max="1000" value={rule()?.min_repeats || 3}/></label>
        </div>
        <label class="rd-check"><input type="checkbox" name="base" checked={statistic()==='delta' || (prev?.observation.baseline_required??true)}
          disabled={statistic()==='delta'}/>需要匹配基线</label>
        <details class="rd-options"><summary>达标后{choices[met()]}，未达标时{choices[missed()]} · 调整</summary>
          <div class="rd-fields">
            <label>统计量<select name="statistic" value={statistic()} onChange={e=>setStatistic(e.currentTarget.value==='delta'?'delta':'mean')}>
              <option value="mean">均值</option><option value="delta">均值减基线</option></select></label>
            <label>检查阶段<select name="step" value={prev?.step_id||'first_check'}>
              <option value="first_check">首次核对</option><option value="independent_check">独立验证</option>
              <option value="check_times">核对采样时段</option></select></label>
            <label>达到阈值<select name="met" value={met()} onChange={e=>setMet(e.currentTarget.value)}>
              <For each={['VERIFY','REPLICATE','CONTINUE','REVIEW','STOP']}>{action=><option value={action}>{choices[action]}</option>}</For></select></label>
            <label>未达到阈值<select name="missed" value={missed()} onChange={e=>{
              setMissed(e.currentTarget.value);if (missed()==='BRANCH' && accepted.length===1) setAlt(accepted[0].hypothesis_id);
            }}><For each={['REVIEW','BRANCH','ADD_CONTROL','REVISE_HYPOTHESIS','STOP']}>
              {action=><option value={action} disabled={action==='BRANCH'&&!accepted.length}>{choices[action]}</option>}</For></select></label>
          </div>
          <Show when={accepted.length}><label>备选解释<select name="alt" required={missed()==='BRANCH'} value={alt()} onChange={e=>setAlt(e.currentTarget.value)}>
            <option value="">不指定</option>
            <For each={accepted}>{h=><option value={h.hypothesis_id}>{h.statement}（版本 {h.revision}）</option>}</For>
          </select></label></Show>
          <label>下一步检查和停止条件<input name="next" maxLength={400} required={['REPLICATE','CONTINUE'].includes(met())}
            value={nextCheck()} onInput={e=>setNextCheck(e.currentTarget.value)} placeholder="选继续或补重复时填写"/></label>
          <Show when={['REPLICATE','CONTINUE'].includes(met())}>
            <div class="rd-actions">
              <For each={['独立复测一次后停止并复核','补一组匹配对照后停止并比较']}>{choice=>
                <button type="button" aria-pressed={choice===nextCheck()}
                  onClick={()=>{setNextCheck(choice);reset();}}>{choice}</button>}</For>
            </div>
          </Show>
          <label>判断目的<input name="purpose" maxLength={2000} placeholder={purpose()} /></label>
          <div class="rd-fields">
            <label>计划运行上限<input name="runs" type="number" min="1" max="1000" required readOnly={!!limits} value={limits?.max_runs||2}/></label>
            <label>计划时限（分钟）<input name="minutes" type="number" min="1" max="525600" required readOnly={!!limits} value={limits?.max_minutes||60}/></label>
          </div>
          <small>已有续跑沿用原额度，接管不重置计数。后台模型额度在自主研究设置中另计。</small>
        </details>
        <div class="rd-actions">
          <button type="submit" class="rd-primary">预览计划</button>
          <button type="button" onClick={e=>{const el=e.currentTarget.form!;if(el.reportValidity())void submit(el,true);}}>对照旧策略</button>
          <button type="button" onClick={props.onCancel}>取消</button>
        </div>
      </fieldset>
    </form>
    <Show when={preview()}>{v=><>
      <PlanSummary plan={v().plan} version={v().plan_revision}/>
      <p>{v().gaps.join('。')}</p>
      <Show when={props.mode==='suggest'}>
        <Show when={v().take_over}><label class="rd-check"><input type="checkbox" checked={takeover()} onChange={e=>setTakeover(e.currentTarget.checked)}/>
          确认接管旧续跑，保留历史用量，停止自动选路</label></Show>
        <button class="rd-primary" type="button" onClick={save} disabled={busy()||v().take_over&&!takeover()}>确认保存计划</button>
      </Show>
    </>}</Show>
    <Show when={comparison()}>{v=><>
      <p>原策略选择 {props.hypotheses.find(h=>h.hypothesis_id===v().original?.hypothesis_id)?.statement || '无合适假说'}。
        已保存对照记录，不影响正式计划。</p>
      <Judgment value={v().proposed} title="新策略建议"/>
    </>}</Show>
    <Show when={issue()}><p role="alert" class="rd-error">{issue()}</p></Show>
  </section>;
}
