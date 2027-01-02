import {For, Show, createSignal} from 'solid-js';
import type {CheckPlan} from '../api/researchDecision';

// Preserve the ID of each explanation across edits. Removing a middle column
// must not move its predictions to another explanation.
export function createCheckFields(plan?:CheckPlan) {
  let next=1;
  function world(row?:CheckPlan['worlds'][number]) {
    const [name,rename]=createSignal(row?.explanation || '');
    let id=row?.id;
    while (!id) {
      const candidate='w'+next++;
      if (!plan?.worlds.some(w=>w.id===candidate)) id=candidate;
    }
    return {id,name,rename,action:row?.action || '',forecast:row?.forecast || ''};
  }
  function check(row?:CheckPlan['choices'][number]) {
    return {key:row?.key || '',title:row?.title || '',cost:String(row?.cost ?? ''),
      available:row?.available ?? false, values:new Map(Object.entries(row?.predictions || {}))};
  }
  let budget=String(plan?.budget ?? '');
  const [worlds,setWorlds]=createSignal(plan?.worlds.map(world) || [world(),world()]);
  const [checks,setChecks]=createSignal(plan?.choices.map(check) || [check()]);

  function read():CheckPlan {
    const hypotheses=worlds().map(w=>({id:w.id,explanation:w.name().trim(),action:w.action.trim(),forecast:w.forecast.trim()}));
    if (hypotheses.some(w=>!w.action || !w.explanation)) throw new Error('请填写每种解释及其对应的下一步。');
    if (!budget || checks().some(c=>!c.cost)) throw new Error('请填写本次可用额度和各项检查的成本。');
    const choices=checks().map(c=>({key:c.key.trim(),title:c.title,cost:Number(c.cost),available:c.available,
      predictions:Object.fromEntries(hypotheses.map(w=>[w.id,c.values.get(w.id)?.trim() || null]))}));
    if (choices.some(c=>!c.key) || new Set(choices.map(c=>c.key)).size!==choices.length)
      throw new Error('请给每项检查填写不同的名称。');
    return {worlds:hypotheses,choices,budget:Number(budget)};
  }

  function Fields() {
    return <div class="rd-group">
      <h4>哪些解释会改变下一步</h4>
      <For each={worlds()}>{(w,i)=><div class="rd-fields">
        <label>解释 {i()+1}<input required maxLength={400} value={w.name()} placeholder={i()?'例如，负载变化':'例如，仪器偏移'}
          onInput={e=>w.rename(e.currentTarget.value)}/></label>
        <label>解释 {i()+1} 成立时的下一步<input required maxLength={200} value={w.action}
          onInput={e=>w.action=e.currentTarget.value}/></label>
        <label>解释 {i()+1} 对后续结果的预测（可选）<input maxLength={200} value={w.forecast}
          placeholder="例如，次日读数仍偏高" onInput={e=>w.forecast=e.currentTarget.value}/></label>
        <Show when={worlds().length>2}><button type="button" onClick={()=>setWorlds(rows=>rows.filter(r=>r!==w))}>
          移除解释 {i()+1}</button></Show>
      </div>}</For>
      <small>每种解释都登记后续预测后，已获授权的模型可以按实测读数独立判断。模型意见仍需核实。</small>
      <div class="rd-actions"><button type="button" disabled={worlds().length>=16}
        onClick={()=>setWorlds(rows=>[...rows,world()])}>添加解释</button></div>
      <label>本次可用额度<input type="number" required min="0" max={1e9} value={budget}
        onInput={e=>budget=e.currentTarget.value}/></label>
      <small>额度和成本用同一单位填写。请勾选当前可取得的项目。最多建议一项检查，不会自动执行。</small>
      <For each={checks()}>{(c,i)=><div class="rd-entry" role="group" aria-label={'检查 '+(i()+1)}>
        <div class="rd-fields">
          <label>检查 {i()+1} 名称<input required maxLength={200} value={c.key}
            placeholder="例如，标准件读数" onInput={e=>c.key=e.currentTarget.value}/></label>
          <label>检查 {i()+1} 成本<input type="number" required min="0" max={1e9} value={c.cost}
            onInput={e=>c.cost=e.currentTarget.value}/></label>
        </div>
        <div class="rd-fields"><For each={worlds()}>{(w,j)=><label>{w.name().trim() || '解释 '+(j()+1)} 的预测
          <input maxLength={200} value={c.values.get(w.id) || ''} placeholder="未知可留空"
            onInput={e=>c.values.set(w.id,e.currentTarget.value)}/></label>}</For></div>
        <div class="rd-actions">
          <label class="rd-check"><input type="checkbox" checked={c.available}
            onChange={e=>c.available=e.currentTarget.checked}/>当前可取得</label>
          <button type="button" onClick={()=>setChecks(rows=>rows.filter(r=>r!==c))}>移除检查 {i()+1}</button>
        </div>
      </div>}</For>
      <div class="rd-actions"><button type="button" disabled={checks().length>=32}
        onClick={()=>setChecks(rows=>[...rows,check()])}>添加检查</button></div>
      <small>用简短的结果名称填写预测。添加事实时按名称匹配，遇到预测外结果会暂停判断。</small>
    </div>;
  }
  return {Fields,read};
}
