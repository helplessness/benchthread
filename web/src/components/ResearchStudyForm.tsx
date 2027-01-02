import {For,Show,createSignal,createUniqueId} from 'solid-js';
import type {ResearchHypothesis} from '../api/research';
import type {DecisionInput,ResearchPlan} from '../api/researchDecision';
import {designs,expected,type Study,type StudyView} from '../api/researchReview';

export function StudyForm(props:{plan:ResearchPlan;materials:DecisionInput[];old?:Study;tasks:StudyView['tasks'];hypotheses:ResearchHypothesis[];
  busy:boolean;lock:(body:object)=>void;close:()=>void}) {
  const old=props.old?.body;
  const plan=props.plan, rule=plan.observation;
  const [kind,setKind]=createSignal(old?.task||'verify');
  const [design,setDesign]=createSignal(old?.design||'description');
  const compare=()=>['paired','groups'].includes(design());
  const priority=(h:ResearchHypothesis)=>h.hypothesis_id===plan.hypothesis.id?0:
    old?.predictions.some(p=>p.hypothesis===h.hypothesis_id)?1:2;
  const choices=()=>props.hypotheses.filter(h=>['approved','testing'].includes(h.status))
    .sort((a,b)=>priority(a)-priority(b)).slice(0,10);
  const listId=createUniqueId();
  const norm=(text:string)=>text.trim().toLowerCase();
  const [metrics,setMetrics]=createSignal((old?.comparisons||[]).filter(m=>norm(m)!==norm(rule.metric)));
  const [draft,setDraft]=createSignal('');
  const known=(text:string)=>[rule.metric,...metrics()].some(m=>norm(m)===norm(text));
  const candidates=()=>[...new Set(props.materials.filter(m=>!m.stale)
    .map(m=>m.batch?.metric||m.field).filter(m=>!!m&&!known(m)))];
  const canAdd=()=>!!draft().trim() && !known(draft()) && metrics().length<12;
  function addMetric() {
    if (canAdd()) setMetrics([...metrics(),draft().trim()]);
    setDraft('');
  }
  const chosen=(h:ResearchHypothesis)=>old?.predictions.find(p=>p.hypothesis===h.hypothesis_id && p.revision===h.revision)
    ?.expected||(h.hypothesis_id===plan.hypothesis.id?'met':'');
  function removeMetric(metric:string) {
    if (norm(draft())===norm(metric)) setDraft('');
    setMetrics(metrics().filter(v=>v!==metric));
  }
  function submit(form:FormData) {
    const val=(name:string)=>String(form.get(name)??'').trim();
    const predictions=choices().filter(h=>val(h.hypothesis_id)).map(h=>({
      hypothesis_id:h.hypothesis_id,revision:h.revision,expected:val(h.hypothesis_id),
    }));
    props.lock({
      task:kind(), design:design(),confirm:true,predictions,changes:val('changes'),
      groups:compare()?[val('first'),val('second')]:[],meaningful:Number(val('meaningful')),
      unit_of_analysis:val('unit')||'unknown',stratified:form.has('stratified'),
      split:val('split')||'none',holdout:val('holdout'),original_version:val('version'),
      timing:plan.prospective?val('timing'):'seen',interim:val('interim')||'final',
      comparisons:canAdd()?[...metrics(),draft().trim()]:metrics(),multiple:val('multiple')||'explore',
    });
  }
  return <form onSubmit={e=>{e.preventDefault();submit(new FormData(e.currentTarget));}}>
    <div class="rd-fields">
      <label>复核目的<select value={kind()} onChange={e=>setKind(e.currentTarget.value)}>
        <For each={Object.entries(props.tasks)}>{([key,labels])=><option value={key} selected={kind()===key}>{labels[0]}</option>}</For>
      </select></label>
      <label>比较方式<select value={design()} onChange={e=>setDesign(e.currentTarget.value)}>
        <For each={Object.entries(designs)}>{([key,label])=><option value={key} selected={design()===key}>{label}</option>}</For>
      </select></label>
      <Show when={design()!=='description'}>
        <label>独立单元<select name="unit" required>
          <option value="">选择单元</option>
          <For each={Object.entries({object:'对象',batch:'批次',source:'来源',...(design()==='paired'?{pair:'配对'}:{})})}>
            {([key,label])=><option value={key} selected={old?.unit_of_analysis===key}>{label}</option>}</For>
        </select></label>
      </Show>
      <Show when={compare()}>
        <label>对照组名<input name="first" required maxlength="128" value={old?.groups[0]||'A'}/></label>
        <label>比较组名<input name="second" required maxlength="128" value={old?.groups[1]||'B'}/></label>
      </Show>
      <Show when={plan.prospective}>
        <label>结果可见性<select name="timing">
          <option value="unknown">不确定</option><option value="unseen">还没看过结果</option><option value="seen">已经看过</option>
        </select></label>
      </Show>
      <Show when={kind()==='predict'}>
        <label>划分依据<select name="split" required>
          <option value="source">来源</option><option value="time" selected={old?.split==='time'}>时间</option>
          <option value="object" selected={old?.split==='object'}>对象</option>
        </select></label>
        <label>未使用的保留集<input name="holdout" maxlength="140" placeholder="名称或文件名" required/></label>
      </Show>
      <Show when={kind()==='replicate'}>
        <label>原版方案<input name="version" maxlength="120" value={old?.original_version||''} placeholder="原始版本号" required/></label>
      </Show>
      <Show when={props.old}>
        <label>修订原因<select name="changes" required><option value="">请选择</option>
          <For each={['调整比较方式','补齐独立样本','修订判据或范围','更换保留集','更新预测','分析目的变化']}>
            {v=><option>{v}</option>}</For>
        </select></label>
      </Show>
    </div>
    <small>需核对{props.tasks[kind()]?.[1]}。{props.tasks[kind()]?.[3]}。</small>
    <p>沿用 {rule.metric} · {rule.statistic==='delta'?'比较组减对照组':'均值'} {rule.direction==='le'?'≤':'≥'} {rule.threshold} {rule.unit}
      。{plan.prospective?'已有结果会按事后分析处理。':'当前仅作事后分析。'}</p>
    <Show when={design()!=='description' && (compare()!==(rule.statistic==='delta') || (rule.baseline_required && !compare()))}>
      <p class="rd-error">比较方式与判据或对照要求不一致，只能描述读数。</p>
    </Show>
    <details>
      <summary>联合预测与分析选项</summary>
      <For each={choices()}>{h=><label>{h.statement} · v{h.revision}
        <select name={h.hypothesis_id}>
          <Show when={h.hypothesis_id!==plan.hypothesis.id}><option value="">不纳入本次</option></Show>
          <For each={Object.entries(expected)}>{([key,label])=><option value={key} selected={chosen(h)===key}>{label}</option>}</For>
        </select></label>}</For>
      <div class="rd-fields">
        <label>超出判据的最小幅度（{rule.unit}）<input name="meaningful" type="number" step="any" min="0" value={old?.meaningful??0}/></label>
        <label>查看时点<select name="interim"><option value="final">只看最终结果</option>
          <option value="explore" selected={old?.interim==='explore'}>中途查看，仅供探索</option></select></label>
        <label>多次比较<select name="multiple">
          <option value="explore">仅探索</option><option value="bonferroni" selected={old?.multiple==='bonferroni'}>Bonferroni 校正</option>
        </select></label>
      </div>
      <label class="rd-check"><input type="checkbox" name="stratified" checked={old?.stratified||false}/>按层分别统计</label>
      <p>主指标 · {rule.metric}</p>
      <For each={metrics()}>{m=><div class="rd-line">
        <span>{m}</span>
        <button type="button" aria-label={'移除'+m} onClick={()=>removeMetric(m)}>移除</button>
      </div>}</For>
      <Show when={metrics().length<12}>
        <div class="rd-line">
          <label>其他比较（选填）<input list={listId} value={draft()} maxlength="80" placeholder="选已有指标或填写简称"
            onInput={e=>setDraft(e.currentTarget.value)}
            onKeyDown={e=>{if(e.key==='Enter'&&!e.isComposing){e.preventDefault();addMetric();}}}/></label>
          <datalist id={listId}><For each={candidates()}>{m=><option value={m}/>}</For></datalist>
          <button type="button" disabled={!canAdd()} onClick={addMetric}>添加比较</button>
        </div>
        <Show when={draft().trim()&&known(draft())}><small role="status">已在比较范围内，只计一次。</small></Show>
      </Show>
      <small>本次只分析主指标。登记其他比较后，默认仅供探索，选用校正时一并计数。</small>
      <small>缺失值单列，保留离群值。满足设计时按独立单元重抽样 2,000 次，给出 95% 区间。</small>
    </details>
    <small>登记保留历史版本，撤销此前待执行的确认和限定授权。不会启动工作流。</small>
    <div class="rd-actions">
      <button type="submit" class="rd-primary" disabled={props.busy}>确认登记设计</button>
      <button type="button" disabled={props.busy} onClick={props.close}>取消</button>
    </div>
  </form>;
}
