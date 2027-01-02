import {For, Show, createSignal} from 'solid-js';
import {localTime,projectPath} from '../api/researchControl';
import {roles,sourceVersion} from '../api/researchDecision';
import {executionState,modes,states,type Offer} from '../api/researchExecution';
import {reviewState,saveResearchBlob} from '../api/researchReview';
import type {ResearchExperiment} from '../api/research';

type Client = ReturnType<typeof executionState>;
type Props = {project:string; ws?:string; disabled?:boolean};

function ReadError(props:{client:Client}) {
  return <Show when={props.client.error()}><p class="rd-error" role="alert">{props.client.error()}
    {' '}<button type="button" onClick={()=>void props.client.refresh()}>重新核对</button></p></Show>;
}

function Scope(props:{client:Client; item:Offer; cancel:()=>void}) {
  const [count,setCount]=createSignal(1), [hours,setHours]=createSignal(1);
  const left=()=>Math.min(5,props.client.data()?.remaining||0);
  const confirm=async()=>{
    if(await props.client.setMode('limited',props.item,count(),hours()))props.cancel();
  };
  return <fieldset class="rd-confirm" disabled={props.client.busy()}>
    <legend>确认本次和后续范围</legend>
    <p>仅本课题的计划 {props.item.plan_revision} · {props.item.title}。含本次，沿用所选原批次和基线，
      仅接纳相同来源的新版本。限定本机，不使用模型或远程任务。</p>
    <p>{props.item.inputs.map(i=>i.source).join('、')}</p>
    <div class="rd-fields">
      <label>最多运行<select value={count()} onChange={e=>setCount(+e.currentTarget.value)}>
        <For each={Array.from({length:left()},(_,i)=>i+1)}>{n=><option value={n}>{n} 次</option>}</For>
      </select></label>
      <label>有效时间<select value={hours()} onChange={e=>setHours(+e.currentTarget.value)}>
        <For each={[1,8,24]}>{n=><option value={n}>{n} 小时</option>}</For></select></label>
    </div>
    <small>受课题原截止时间限制。范围变化会重新询问，可随时撤销。</small>
    <div class="rd-actions">
      <button type="button" class="rd-primary" disabled={!left() || count()>left()} onClick={()=>void confirm()}>确认范围并执行本次</button>
      <button type="button" onClick={props.cancel}>取消</button>
    </div>
  </fieldset>;
}

export function ExecutionSettings(props:Props & {name:string}) {
  const c=executionState(props.project,props.ws);
  const [show,setShow]=createSignal(false);
  const pref=()=>c.data()!.preference;
  const available=()=>!c.error() && c.data()?.enabled && !c.data()?.reason && c.row()?.state==='pending' && c.row()?.allow_scope;
  const exhausted=()=>pref().used>=(pref().scope.count||0);
  const expired=()=>(pref().scope.until||0)<=Date.now()/1000;
  const limitState=()=>{
    if (exhausted()) return '次数已用完';
    if (expired()) return '授权已到期';
    return pref().active?'限定授权生效中':'本次未匹配';
  };
  const notice=()=>{
    if (pref().mode==='suggest') return '只保留建议，已撤销尚未开始的许可。';
    if (pref().mode==='ask') return '默认先发待办。已读、采纳建议或不回复都不会开始新任务。';
    if (exhausted() || expired()) return '新任务需要重新确认。';
    return '仅在已授权范围和期限内，符合条件的新材料可自动复核，无需逐次确认。撤销后恢复逐次确认。';
  };
  return <section class="rd-section" aria-label="课题执行权限">
    <div class="rd-line"><h3>执行权限</h3>
      <Show when={c.data()}><span role="status">{pref().mode==='limited'?limitState():modes[pref().mode]}</span></Show>
    </div>
    <p>{props.name} · 启用后台分析或提醒不会批准实验。</p>
    <ReadError client={c}/>
    <Show when={c.data()}>
      <Show when={!c.data()!.enabled && c.data()!.reason}><p>{c.data()!.reason}</p></Show>
      <fieldset disabled={c.busy()||props.disabled}>
        <Show when={pref().mode==='limited'}>
          <p>{pref().scope.title} · 已用 {pref().used}/{pref().scope.count} 次，至 {localTime(pref().scope.until)}</p>
          <button type="button" onClick={()=>{setShow(false);void c.setMode('ask');}}>撤销限定授权</button>
        </Show>
        <div class="rd-actions rd-permissions" role="group" aria-label="选择执行方式">
          <For each={['suggest','ask'] as const}>{mode=>
            <button type="button" aria-pressed={pref().mode===mode} disabled={pref().mode===mode}
              onClick={()=>{setShow(false);void c.setMode(mode);}}>
              <Show when={pref().mode===mode}><span aria-hidden="true" class="rd-selected-tick"/></Show>{modes[mode]}
            </button>}</For>
          <button type="button" aria-expanded={show()} onClick={()=>setShow(!show())}>限定范围自动执行…</button>
        </div>
        <p>{notice()}</p>
        <Show when={show()}><Show keyed when={available() && c.row()}
          fallback={<small>在研究中心选择当前计划和可用材料。出现待确认的本地复核后，才能限定次数和期限。</small>}>
          {item=><Scope client={c} item={item} cancel={()=>setShow(false)}/>}</Show></Show>
      </fieldset>
      <ExecutionHistory project={props.project} ws={props.ws}/>
    </Show>
  </section>;
}

type Audit = {
  at:number;
  dispatch:{totals:Record<string,number>;errors:Record<string,number>;oldest_seconds:number;
    recent:{run_id:string;mode:string;state:string;updated:string}[]};
  activity:{changes:number;cards:number;rebuilding:number};
  account:{usage:Record<string,number>};
};

function ExecutionHistory(props:Props) {
  const audit=reviewState<Audit>(projectPath(props.project)+'/execution/audit', props.ws);
  const n=(key:string)=>audit.data()?.dispatch.totals[key]||0;
  const exportReport=()=>{
    if (audit.live() && audit.data()) saveResearchBlob(
      new Blob([JSON.stringify(audit.data(),null,2)],{type:'application/json'}),'research-activity.json');
  };
  return <details onToggle={e=>{if(e.currentTarget.open)void audit.reload();}}>
    <summary>执行记录与对账</summary>
    <Show when={audit.busy()}><small role="status">正在核对本课题的记录…</small></Show>
    <Show when={audit.error()}><p role="alert" class="rd-error">{audit.error()}</p></Show>
    <Show when={audit.data() && !audit.error() && audit.data()}>{a=><>
      <p>本地受理 {n('accepted')} 次 · 完成 {n('settled')} 次 · 待核账 {n('outstanding')} 次</p>
      <Show when={Object.keys(a().dispatch.errors).length}>
        <p role="alert" class="rd-warn">原判断、授权或回执未能对应。请先核对原运行，避免重复提交。</p>
      </Show>
      <Show when={n('outstanding')}>
        <small>最早一笔已等待 {Math.floor(a().dispatch.oldest_seconds/60)} 分钟。</small>
      </Show>
      <small>本课题有 {a().activity.changes} 次变化，合并为 {a().activity.cards} 条动态。
        后台请求 {a().account.usage.requests||0} 次，其中 {a().account.usage.unknown||0} 次未确认。</small>
      <For each={a().dispatch.recent}>{row=>
        <div class="rd-entry">
          <strong>{states[row.state]||row.state} · {row.mode==='once'?'单次确认':'限定授权'}</strong>
          <p><code>{row.run_id}</code></p><small>{localTime(row.updated)}</small>
        </div>
      }</For>
      <Show when={a().dispatch.recent.length===20}><small>仅列出最近 20 次，汇总包含全部记录。</small></Show>
      <small>核对时间 {localTime(a().at)}。导出包含内部编号，不含原始读数和收件人。</small>
    </>}</Show>
    <div class="rd-actions">
      <button type="button" disabled={audit.busy()} onClick={()=>void audit.reload()}>刷新对账</button>
      <button type="button" disabled={!audit.data()||audit.busy()||!!audit.error()} onClick={exportReport}>导出对账摘要</button>
    </div>
  </details>;
}

function Report(props:{item:Offer; ws?:string}) {
  const result=()=>props.item.result!;
  const review=reviewState('/experiments/'+encodeURIComponent(props.item.experiment_id||'')+'/outputs',props.ws);
  const download=()=>review.work(()=>review.download('/0','review.json'));
  return <div>
    <p role="status">{result().summary}</p>
    <Show when={result().results.independent}>{check=>
      <p>独立批次去掉单个读数后，{check().sensitivity_changes==null?'读数不足，无法估计敏感性。':
        check().sensitivity_changes+' 次改变判定。'}</p>}</Show>
    <For each={result().results.by_hour}>{r=>
      <p>{r.hour} 时 · {r.count} 个读数 · 均值 {Number(r.mean.toPrecision(5))}</p>}</For>
    <small>本地运行 {result().actual.runs} 次 · 模型请求 {result().actual.requests} 次 · 无外部费用</small>
    <div class="rd-actions"><button type="button" disabled={review.busy()||!props.item.experiment_id}
      onClick={()=>void download()}>{review.busy()?'正在核验原件…':'下载复核报告'}</button></div>
    <Show when={review.error()}><p class="rd-error" role="alert">{review.error()}</p></Show>
  </div>;
}

export function ExecutionCard(props:Props & {
  decision:string; experiment?:ResearchExperiment; changed:()=>void; freeze?:(e:ResearchExperiment)=>void;
  openInput:(id:string)=>void; explore?:()=>void;
}) {
  const c=executionState(props.project,props.ws,props.decision,props.changed);
  const disabled=()=>!!props.disabled||c.busy()||!!c.error();
  const [scope,setScope]=createSignal(false),[freezing,setFreezing]=createSignal(false);
  const current=()=>c.data()?.current_decision_id===props.decision;
  const canAct=()=>!!c.data()?.enabled && !c.data()!.reason && current();
  const discuss=(row:Offer)=>window.dispatchEvent(new CustomEvent('tcode-continue-research',{detail:{
    researchId:props.project,workspaceId:props.ws,
    prompt:'一起讨论“'+row.purpose.slice(0,100)+'”。请核对'+row.title+'的依据、局限和必要性，先不执行。',
  }}));
  return <Show when={c.error()||c.row()||current()&&c.data()?.enabled}>
    <section class="rd-execute" aria-label="本次执行" aria-busy={c.busy()}>
      <ReadError client={c}/>
      <Show when={current()&&c.data()?.enabled && !c.row() && c.data()?.reason}>
        <p>{c.data()!.reason}</p>
        <Show when={props.experiment && !props.experiment.frozen_at && c.data()!.preference.mode!=='suggest'}>
          <Show when={props.freeze && !props.experiment!.workflow_run_id && props.experiment!.status==='planned' &&
                      props.experiment!.execution_mode!=='git_worktree'}
            fallback={<Show when={props.explore}><button type="button" onClick={props.explore}>查看原实验</button></Show>}>
            <Show when={freezing()} fallback={<button type="button" disabled={disabled()} onClick={()=>setFreezing(true)}>完成原实验…</button>}>
              <p>冻结后原记录不可编辑，后续材料仍可单独补充。不会批准下一步。</p>
              <div class="rd-actions"><button type="button" disabled={disabled()} onClick={()=>props.freeze!(props.experiment!)}>确认冻结并复查</button>
                <button type="button" onClick={()=>setFreezing(false)}>取消</button></div>
            </Show>
          </Show>
        </Show>
      </Show>
      <Show when={c.row()} keyed>{row=><>
        <div class="rd-line"><h3>{row.title}</h3><strong role="status">{states[row.state]||row.state}</strong></div>
        <Show when={!row.result} fallback={<Report item={row} ws={props.ws}/>}>
          <p>{row.purpose.length>96?row.purpose.slice(0,96)+'…':row.purpose}</p>
          <p>{row.inputs.map(input=>input.source).join('、')}</p>
          <p>{row.step}。</p>
          <small>本地 1 次 · 无外部费用 · 不调用模型 · 耗时待定</small>
          <Show when={row.waiting}><p class="rd-warn">{row.waiting} {row.missing.join('、')}</p></Show>
          <Show when={row.reason && !['once','limited'].includes(row.reason)}><p>{row.reason}</p></Show>
          <Show when={current() && c.data()?.reason && ['pending','waiting_goal','deferred'].includes(row.state)}>
            <p class="rd-warn">{c.data()!.reason}</p>
          </Show>
          <Show when={row.state==='pending' && canAct()}>
            <div class="rd-actions rd-consent">
              <button type="button" class="rd-primary" disabled={disabled()} onClick={()=>void c.act(row,'approve')}>同意并执行本次</button>
              <button type="button" disabled={disabled()} onClick={()=>void c.act(row,'reject')}>拒绝本次</button>
              <button type="button" disabled={disabled()} onClick={()=>void c.act(row,'defer')}>暂缓</button>
              <button type="button" disabled={disabled()} onClick={()=>discuss(row)}>先讨论</button>
            </div>
          </Show>
          <Show when={row.state==='waiting_goal' && canAct() && !row.waiting}>
            <p>原目标已停下。交接只交还控制权，下一步仍需确认。</p>
            <button type="button" disabled={disabled()} onClick={()=>void c.act(row,'handoff')}>交给当前计划</button>
          </Show>
          <Show when={row.state==='deferred' && canAct()}>
            <button type="button" disabled={disabled()} onClick={()=>void c.act(row,'reopen')}>重新查看待办</button>
          </Show>
          <Show when={['waiting_goal','approved','reserved','prepared','linked','ready','deferred'].includes(row.state)}>
            <button type="button" disabled={disabled()} onClick={()=>void c.act(row,'withdraw')}>撤销本次</button>
          </Show>
          <Show when={row.state==='uncertain'}>
            <button type="button" disabled={disabled()} onClick={()=>void c.act(row,'reconcile')}>按原号核对</button>
          </Show>
        </Show>
        <details><summary>执行依据与范围</summary>
          <p>计划 {row.plan_revision}{row.result||row.purpose.length>96?' · '+row.purpose:''}</p><p>{row.basis}</p>
          <div class="rd-actions"><For each={row.inputs}>{input=>
            <button type="button" disabled={disabled()} onClick={()=>props.openInput(input.input_id)}>
              {roles[input.role]} · {input.source}（{sourceVersion(input.source_version)}）
            </button>}</For></div>
          <p>计划最多 {row.limits.max_runs} 次，时限 {row.limits.max_minutes} 分钟，等待时间计入。{row.stop}</p>
          <Show when={c.data()?.deadline}><p>截止 {localTime(c.data()!.deadline)}</p></Show>
          <Show when={row.run_id}><p>运行号 <code>{row.run_id}</code></p></Show>
          <Show when={row.result}><p>报告 SHA-256 <code>{row.result!.artifact.sha256}</code></p></Show>
          <small>更新于 {localTime(row.updated_at)}</small>
          <Show when={row.allow_scope && row.state==='pending' && canAct()}>
            <div class="rd-actions"><button type="button" aria-expanded={scope()} disabled={disabled()} onClick={()=>setScope(!scope())}>设置限定授权…</button></div>
            <Show when={scope()}><Scope client={c} item={row} cancel={()=>setScope(false)}/></Show>
          </Show>
        </details>
      </>}</Show>
      <Show when={c.data()?.can_prepare && current()}>
        <button type="button" disabled={disabled()} onClick={()=>void c.prepare()}>重新核对本次范围</button>
      </Show>
      <Show when={c.busy()}><p role="status">正在核对原记录，请稍候…</p></Show>
    </section>
  </Show>;
}
