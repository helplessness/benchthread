import {For,Show} from 'solid-js';
import type {AccountView, HistoryGrant, HistorySource, ModelOption} from '../api/researchControl';

const labels={project:'实验与判断',chat:'课题对话',knowledge:'工作区知识页和证据'};
const sources:HistorySource[]=['project','chat','knowledge'];
export const sourceNames=(values:HistorySource[])=>values.map(k=>labels[k]).join('、');
export default function ResearchHistoryScope(props:{
  value:HistoryGrant;view:AccountView;model?:ModelOption;update:(value:HistoryGrant)=>void;
}) {
  const enabled=(k:HistorySource)=>props.view.capabilities.history?.[k];
  const mode=(k:HistorySource)=>props.value.model_sources.includes(k)?'model':props.value.sources.includes(k)?'local':'off';
  const update=(key:HistorySource,target:string)=>{
    const all=sources.filter(k=>k===key?target!=='off':mode(k)!=='off');
    const model=all.filter(k=>k===key?target==='model':mode(k)==='model');
    props.update({...props.value,sources:all,model_sources:model,confirmation:undefined});
  };
  const local=()=>/^https?:\/\/(?:localhost|127\.0\.0\.1|\[::1\])(?::\d+)?$/i.test(props.model?.endpoint || '');
  return <div class="rh-scope">
    <p>没有新材料时也会比较旧记录。{props.value.inquiry
      ? '选「持续跟踪」后，会在这些资料和原预算内分次查找依据与反例。实验每次都先问你。'
      : '只提问题，执行实验仍需你确认。'}</p>
    <Show when={props.value.sources.length} fallback={<p class="rd-warn">请保留至少一类来源，或取消回顾。</p>}>
      <p><strong>回顾范围</strong>　{sourceNames(props.value.sources)}，包括已有和今后纳入的记录。</p>
      <Show when={props.value.model_sources.length} fallback={<p>仅在本站核对，历史资料不会发送给模型。</p>}>
        <p><strong>脱敏分析</strong>　{props.model?.model} 仅接收{props.value.model_sources.length===props.value.sources.length?
          '上述资料':sourceNames(props.value.model_sources)}的必要片段。</p>
        <Show when={props.model}>{m=><p>{local()?'本站回环地址':'外部接收端'}　{m().endpoint}</p>}</Show>
        <p>每个课题每 24 小时至多一次，共用后台额度，可能产生费用。</p>
        <details><summary>查看发送示例</summary>
          <p>示例片段「本轮正确 156/200」。会标明它属于报告或记录，不附带完整对话、文件路径和账号。</p>
        </details>
      </Show>
    </Show>
    <details><summary>调整范围与提醒</summary>
      <For each={sources}>{key=><Show when={enabled(key)||mode(key)!=='off'}>
        <label class="rh-source">{labels[key]}
          <select value={mode(key)} onChange={e=>update(key,e.currentTarget.value)}>
            <option value="model" disabled={!enabled(key)}>允许脱敏分析</option>
            <option value="local" disabled={!enabled(key)}>仅在本站核对</option>
            <option value="off">不使用</option>
          </select>
        </label>
        <Show when={!enabled(key)}><small>此来源暂不可用，已停止读取。可选择不使用。</small></Show>
      </Show>}</For>
      <small>对话限本人已完成的课题交流或明确纳入的单条消息，不含侧聊、草稿或其他课题。</small>
      <p>默认只在应用内提醒。可在科研提醒中选择将新问题数量加入简报。</p>
    </details>
  </div>;
}
