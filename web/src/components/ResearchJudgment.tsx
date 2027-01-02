import {ruleVersion,sourceVersion} from '../api/researchDecision';
import {For, Show, createSignal} from 'solid-js';
import {choices, needs, reviewLabels, roles, type RouteDecision} from '../api/researchDecision';
import {localTime} from '../api/researchControl';

const quality: Record<string,string> = {stale:'原依据已失效',incompatible:'口径待核对',insufficient:'材料不足',usable:'材料可用',unverified:'待核实'};
const outcomes: Record<string,string> = {met:'达到阈值',missed:'未达阈值',incompatible:'口径不一致',insufficient:'材料不足'};
const execution: Record<string,string> = {not_started:'尚未运行',running:'运行中',succeeded:'已完成',completed:'已完成',failed:'运行失败',cancelled:'已取消',unknown:'执行情况未知'};
const observation: Record<string,string> = {metric:'指标',method:'方法',conditions:'条件',unit:'单位',mean:'均值',delta:'差值',count:'次数',
  lower:'下界',upper:'上界',threshold:'阈值',paired_count:'配对计数',sample_id:'样本',label_version:'标签版本',n:'样本数',
  baseline_mean:'基线均值',statistic:'统计量',min_repeats:'最少重复',value:'观察值',met:'达到阈值'};
const replay: Record<string,string> = {matched:'按原版依据重算一致',different:'与原判断存在差异，请核对规则',
  missing_input:'缺少原始材料，无法重算',record_only:'此事件仅供查阅'};
export function Judgment(props: {
  value: RouteDecision; foldReview?:boolean; busy?:boolean; replay?:string; waiting?:string; title?:string;
  onInput?:(id:string)=>void; onReplay?:()=>void; onPrevious?:(id:string)=>void;
  onReview?:(action:string,reason:string)=>void;
}) {
  const d = () => props.value;
  const [action,setAction] = createSignal('');
  let reason!: HTMLInputElement;
  const was = () => d().previous?.required_information || props.waiting || d().previous?.summary;
  const checkName = (key:string) => d().check_advice ? key : needs[key] || key;
  const remaining = () => {
    const ids=d().check_advice?.remaining || [];
    return d().revisit_when?.[0]?.comparison?.worlds.filter(w=>ids.includes(w.id)) || [];
  };
  const live = () => remaining().map(w=>w.explanation || w.id).join('、');
  const forecast = () => {
    const advice=d().check_advice;
    if (d().quality!=='usable' || advice?.reason!=='sufficient') return '';
    if (advice.forecast) return '若登记的解释成立，预计「'+advice.forecast+'」。仍需后续实测。';
    const predictions=remaining().map(w=>w.forecast);
    if (!predictions.some(Boolean)) return '';
    return predictions.every(Boolean) && new Set(predictions).size>1
      ? '下一步相同，后续结果仍有分歧，暂不预测。'
      : '部分解释缺少后续预测，暂不判断结果。';
  };
  const needed = () => {
    const key = d().required_information, o = d().observation;
    if (key==='readings_missing' && o?.missing) return '补充 '+o.missing+' 次 '+o.unit+' 读数';
    return checkName(key);
  };
  const facts = () => Object.entries(d().observation || {}).filter(([k,v])=>observation[k] && v!=null && typeof v!=='object');
  const valueText = (key:string,value:string|boolean|number) => {
    if (key==='statistic') return value==='delta'?'均值差':'均值';
    if (typeof value==='boolean') return value?'是':'否';
    return value;
  };
  return <article class="rd-judgment" aria-label={props.title || '科研判断'} data-quality={d().quality}>
    <div class="rd-line"><h3>{props.title || '建议'} · {d().action_label || choices[d().action] || d().action}</h3>
      <small>{quality[d().quality] || d().quality} · {execution[d().execution] || d().execution}</small></div>
    <dl>
      <Show when={was()}><dt>原先在等</dt><dd>{checkName(was()!)}</dd></Show>
      <dt>本次判断</dt><dd>{d().summary}</dd>
      <Show when={live()}><dt>仍可能是</dt><dd>{live()}</dd></Show>
      <Show when={forecast()}>{value=><><dt>规则预测</dt><dd>{value()}</dd></>}</Show>
      <Show when={needed()}><dt>最少还需</dt><dd>{needed()}</dd></Show>
      <Show when={d().scope}><dt>适用范围</dt><dd>{d().scope}</dd></Show>
    </dl>
    <Show when={facts().length}><p>{facts().map(([k,v])=>observation[k]+' '+valueText(k,v)).join('，')}</p></Show>
    <Show when={d().evidence?.length}>
      <div class="rd-actions"><strong>判断依据</strong>
        <For each={d().evidence}>{e=><button type="button" disabled={!props.onInput || props.busy} onClick={()=>props.onInput?.(e.input_id)}>
          {roles[e.role || ''] || '材料'} {e.source}（{sourceVersion(e.source_version)}）</button>}</For>
      </div>
    </Show>
    <Show when={d().alternatives?.length}><details><summary>候选方案、成本与放弃理由</summary>
      <For each={d().alternatives}>{item=><p>{outcomes[item.when || ''] || checkName(item.check || '')}
        {' '}{choices[item.action || ''] || item.prediction} {item.cost}{item.rejected && '，未选用。' + item.rejected}</p>}</For>
    </details></Show>
    <Show when={d().model_exits?.length || d().proposal}><details><summary>目标回合中的模型建议</summary>
      <For each={d().model_exits}>{row=><p>{row.outlet==='checkpoint'?'检查点':'普通答复'} · {row.method}
        {row.invalid?'，引用或格式无效，保留规则判断。':row.delivered?'，已提供方法。':''}</p>}</For>
      <For each={d().proposal?.actions}>{row=><p>{choices[row.action]} · {row.reason}</p>}</For>
      <Show when={d().proposal_conflict}><p class="rd-warn">模型建议与已登记的判据不一致，需人工复核。</p></Show>
    </details></Show>
    <div class="rd-actions">
      <small>{ruleVersion(d().rules_version)} {d().created_at && localTime(d().created_at)}</small>
      <Show when={d().supersedes_id && props.onPrevious}><button type="button" disabled={props.busy} onClick={()=>props.onPrevious!(d().supersedes_id!)}>查看上一版</button></Show>
      <Show when={props.onReplay}><button type="button" disabled={props.busy} onClick={props.onReplay}>按原材料回放</button></Show>
      <Show when={props.replay}><span role="status">{replay[props.replay!] || props.replay}</span></Show>
    </div>
    <Show when={d().superseded_by}><p class="rd-warn">已被后续判断替代，此版本仅供查阅。</p></Show>
    <Show when={d().review}>{r=><p>人工复核 · {reviewLabels[r().action]} {r().reason} {localTime(r().reviewed_at)}</p>}</Show>
    <Show when={props.onReview && !d().review && !d().superseded_by}>
      <details open={!props.foldReview}>
        <summary>记录对判断的意见</summary>
      <div class="rd-actions">
        <For each={Object.entries(reviewLabels).filter(([key])=>key!=='close_route'||d().plan_revision)}>{([key,label])=>
          <button type="button" aria-pressed={action()===key} disabled={props.busy || key==='accept' && d().quality==='stale'}
            onClick={()=>setAction(key)}>{label}</button>}</For>
      </div>
      <Show when={action()}><form class="rd-confirm" onSubmit={event=>{
        event.preventDefault(); props.onReview?.(action(),reason.value.trim());
      }}>
        <label>复核说明<input ref={reason} maxLength={1000} placeholder="可选，留空也能确认" /></label>
        <p>只记录复核结果，不启动实验或批准其他操作。{action()==='close_route' && '本条路线将停止。'}</p>
        <button type="submit" disabled={props.busy}>确认{reviewLabels[action()]}</button>
        <button type="button" onClick={()=>setAction('')}>取消</button>
      </form></Show>
      </details>
    </Show>
  </article>;
}
