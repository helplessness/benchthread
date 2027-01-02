import {For,Show,createEffect,createSignal,lazy,on,onCleanup,onMount} from 'solid-js';
import {composerIdentity} from '../stores/composer';
import type {FollowUp, QuestionDetails, QuestionOffer} from '../api/researchDecision';
import {localTime} from '../api/researchControl';
import {states} from '../api/researchExecution';
import {MethodDetail,preventEnter} from './ResearchEvidence';
import './ResearchFollowup.css';

const JobWorkspacePanel=lazy(()=>import('./JobWorkspacePanel'));
const ResearchInquiry=lazy(()=>import('./ResearchInquiry'));

type Props = {
  detail:QuestionDetails; project:string; ws?:string; disabled:boolean; editable:boolean;
  action:(name:string,more?:object)=>void;
  submit:(endpoint:string,payload:object,revision:number)=>void;
  refresh:()=>void;
};

const percent = new Intl.NumberFormat('zh-CN',{maximumFractionDigits:2});
const delta=(v:number)=>v===0?'持平':(v<0?'低 ':'高 ')+(Math.abs(v)<.005?'不到 0.005':percent.format(Math.abs(v)))+' 个百分点';

function explanation(f:FollowUp){
  if(f.state==='unavailable')return '依据或权限有变化';
  if(f.state==='paused')return '持续跟踪已暂停';
  if(f.observed)return '按原构成复算后'+delta(f.observed.points);
  if(f.state==='stale')return '原件已变化';
  if(f.state==='review')return f.options?'请核对两份明细':'有新依据待核对';
  return '正在持续跟踪';
}

function Job(props:Props & {offer:QuestionOffer}) {
  const item=()=>props.offer;
  const [review,setReview]=createSignal('');
  const compact=()=>!!item().analysis && item().state==='pending';
  const expanded=()=>!compact() || review()===item().binding;
  let toggle:HTMLButtonElement|undefined;
  const collapse=()=>{setReview('');queueMicrotask(()=>toggle?.focus({preventScroll:true}));};
  const [expired,setExpired]=createSignal(false);
  createEffect(()=>{
    const left=item().expires*1000-Date.now();
    setExpired(left<=0);
    if(left>0) {
      const timer=window.setTimeout(()=>setExpired(true),left);
      onCleanup(()=>window.clearTimeout(timer));
    }
  });
  const unknown=()=>item().job_state==='unknown';
  const waiting=()=>['pending','deferred'].includes(item().state);
  const unavailable=()=>!!item().unavailable || expired() || item().limits.cost_micros!==0 ||
    (item().contract!=='prediction-counts/1' && !(item().analysis && item().analysis_digest));
  const rows=()=>item().inputs.reduce((total,file)=>total+(file.rows||0),0);
  const title=()=>{
    const o=item();
    if(unknown()) return '原回执待核对';
    if(o.state==='withdrawn' && o.job_state && !['cancelled','failed','settled','void'].includes(o.job_state))
      return '已请求取消，等待确认';
    if(o.state==='withdrawn')return o.job_state==='settled'?'已撤回，结果未用于判断':'已撤回';
    if(o.result_state==='validated')return '结果已核对';
    if(o.result_state==='invalid'||o.result_state==='stale')return '结果暂不可用';
    if(o.state==='approved')return o.job_state==='accepted'?'本机已受理':
      ['sending','running','closing'].includes(o.job_state||'')?'正在核对':'已确认，等待受理';
    if(waiting() && unavailable())return '本次范围需重新核对';
    return ({failed:'核对未完成',cancelled:'已取消'} as Record<string,string>)[o.state]||states[o.state]||'状态待核对';
  };
  const choose=(action:string)=>{
    const o=item();
    if(props.disabled || !props.editable || (action==='approve' && (!expanded()||unavailable()||o.state!=='pending'))) return;
    props.submit('/execution/actions',{kind:'question_check',action,offer_id:o.offer_id,
      ...(o.analysis && action==='approve'?{analysis_digest:o.analysis_digest}:{}),
      binding:o.binding,confirm_once:action==='approve'},o.revision);
  };
  const discuss=()=>window.dispatchEvent(new CustomEvent('tcode-continue-research',{detail:{
    researchId:props.project,workspaceId:props.ws,
    prompt:'先讨论“'+item().title+'”是否有必要，以及怎样排除其他解释。请先不执行。',
  }}));
  return <section class="rd-execute rf-execute" aria-label="本次计算" onKeyDown={e=>{
    if(e.key==='Escape' && compact() && expanded()){e.stopPropagation();e.preventDefault();collapse();}
  }}>
    <div class="rd-line"><strong>{item().title}</strong><small role="status">{title()}</small></div>
    <Show when={waiting()}>
      <p class="rf-terms">仅本机 · {rows()?rows().toLocaleString()+' 条 · ':''}最多 {item().limits.wall_seconds} 秒 · {item().limits.cost_micros===0?'免费':'费用待核对'}</p>
      <Show when={expanded()}>
        <Show when={item().analysis} fallback={<p>{item().step}。分母、样本或标签不一致就停止。</p>}>{plan=><>
          <p>{plan().exploratory?'探索性 · ':''}{plan().metric}。只读两份预测表，不联网。</p>
          <p>{item().inputs.map((i,n)=>i.label+' '+i.version+' · '+plan().labels?.[n]).join(' → ')}</p>
          <MethodDetail plan={plan()}/>
        </>}</Show>
        <small>仅限一次 · {localTime(item().expires)} 前确认</small>
      </Show>
    </Show>
    <Show when={item().reason || waiting() && expired()}>
      <p>{item().reason||'已过确认期限。原批准不能继续使用。'}</p>
    </Show>
    <Show when={unknown()}><p>保留原任务和额度，只核对原号，不会重复提交。</p></Show>
    <Show when={props.editable}><div class="rd-actions">
      <Show when={waiting() && !unavailable()}>
        <Show when={item().state==='pending'} fallback={
          <button type="button" disabled={props.disabled} onClick={()=>choose('reopen')}>重新查看本次申请</button>}>
          <Show when={expanded()} fallback={
            <button ref={toggle} type="button" class="rd-primary rf-review" disabled={props.disabled}
              onClick={()=>setReview(item().binding)}>查看核对建议</button>}>
            <button type="button" class="rd-primary" disabled={props.disabled} onKeyDown={preventEnter}
              aria-keyshortcuts="Space" onClick={()=>choose('approve')}>同意并执行本次</button>
            <button type="button" disabled={props.disabled} onClick={()=>choose('defer')}>暂缓</button>
            <button type="button" disabled={props.disabled} onClick={discuss}>先讨论</button>
          </Show>
          <button type="button" disabled={props.disabled} onClick={()=>choose('reject')}>拒绝本次</button>
          <Show when={compact() && expanded()}><button type="button" onClick={collapse}>收起</button></Show>
        </Show>
      </Show>
      <Show when={unknown()}><button type="button" disabled={props.disabled} onClick={()=>choose('reconcile')}>核对原回执</button></Show>
      <Show when={['approved','dispatched','uncertain'].includes(item().state)}>
        <button type="button" disabled={props.disabled} onClick={()=>choose('withdraw')}>
          {item().accepted_id?'请求取消':'撤回本次批准'}</button>
      </Show>
    </div></Show>
    <Show when={!waiting() || !item().analysis}><details><summary>本次范围与记录</summary>
      <For each={item().inputs}>{file=><p>{file.label} · {file.rows?file.rows+' 条 · ':''}冻结版本 {file.version} · {file.size} 字节</p>}</For>
      <Show when={item().contract==='prediction-counts/1'} fallback={<Show when={!waiting() && item().analysis}>{p=><MethodDetail plan={p()}/>}</Show>}>
      <p>逐行比较预测与真实标签。只保存分组统计，不发给模型。</p>
      <p>本机分组计数 · {item().contract} · 版本 {item().target_version}</p>
      <p>以来源分组，标签须完全相同。缺值、样本重复或口径不同就停止。</p>
      </Show>
      <Show when={item().workspace}>{workspace=><JobWorkspacePanel workspace={workspace()} hideQuestion/>}</Show>
      <Show when={item().charge?.rows}><p>核对 {item().charge!.rows} 行，用时 {item().charge!.elapsed_ms} 毫秒。</p></Show>
    </details></Show>
  </section>;
}

export default function ResearchFollowup(props:Props){
  const status=()=>props.detail.followup, offer=()=>props.detail.question_offer;
  const canChange=()=>props.editable && props.detail.question.tracking_state==='tracking';
  const find=(selection='')=>props.submit('/execution/prepare',{kind:'question_check',selection,
    question_id:props.detail.question.question_id,follow_revision:status()!.revision},props.detail.question.revision);
  const identity=composerIdentity();
  const refresh=()=>{
    if(!props.disabled && !document.hidden && composerIdentity()===identity)props.refresh();
  };
  // A short bounded catch-up after a local action. No idle interval or new
  // background polling loop. Further changes ride the normal completion hint.
  createEffect(on(()=>[props.detail.question.question_id,status()?.revision,status()?.checked_at,
    offer()?.offer_id,offer()?.state,offer()?.job_state].join('/'),()=>{
    if(!status() || (!offer() && status()?.checked_at) ||
       (offer() && !['approved','dispatched'].includes(offer()!.state)))return;
    const timers=[1800,6200,15500,31000].map(delay=>window.setTimeout(refresh,delay));
    onCleanup(()=>timers.forEach(t=>window.clearTimeout(t)));
  }));
  onMount(()=>{
    const update=(event:Event)=>{
      const hint=(event as CustomEvent).detail;
      if(hint?.workspace && props.ws && hint.workspace!==props.ws)return;
      if(hint?.identity && hint.identity!==identity)return;
      refresh();
    };
    window.addEventListener('tcode:research-progress',update);
    window.addEventListener('online',refresh);
    document.addEventListener('visibilitychange',update);
    onCleanup(()=>{
      window.removeEventListener('tcode:research-progress',update);
      window.removeEventListener('online',refresh);
      document.removeEventListener('visibilitychange',update);
    });
  });
  return <div class="rf-area">
    <Show when={status()}>{f=><section class="rf-status" aria-label="持续跟踪">
      <Show when={props.detail.inquiry} fallback={<>
      <div class="rd-line">
        <strong aria-live="polite">{explanation(f())}</strong>
        <Show when={f().change}><small>判断有变化</small></Show>
      </div>
      <Show when={f().observed} fallback={<p>{f().summary||f().waiting}</p>}>{obs=><>
        <p>按第一批比例复算为 {percent.format(obs().adjusted*100)}%。
          {f().reason==='within_group'?'构成变化无法解释全部差距，先核对组内变化。':
           f().reason==='mix'?'结果与构成变化一致，还不能据此确定原因。':'各组的变化可能相互抵消，请分别核对。'}</p>
        <details><summary>看这次依据</summary>
          <p>{f().basis} · {localTime(f().checked_at)}</p>
          <table><caption>各组正确数 / 样本数</caption><thead><tr><th scope="col">来源</th><th scope="col">第一批</th><th scope="col">第二批</th></tr></thead>
            <tbody><For each={obs().groups}>{g=><tr><th scope="row">{g.name}</th><td>{g.first.join('/')}</td><td>{g.second.join('/')}</td></tr>}</For></tbody>
            <tfoot><tr><th scope="row">合计</th><td>{obs().before.join('/')}</td><td>{obs().after.join('/')}</td></tr></tfoot>
          </table><p>{f().summary}</p>
        </details>
      </>}</Show>
      <Show when={f().previous && f().previous!==f().summary}><details><summary>查看上次判断</summary><p>{f().previous}</p></details></Show>
      <Show when={f().forecast}>{plan=><details>
        <summary>当时的预测与停止条件</summary>
        <p>{localTime(plan().locked_at)} · 发现版本 {plan().origin}</p>
        <For each={plan().alternatives}>{a=><p><strong>{a.explanation}</strong>　{a.prediction}</p>}</For>
        <p>{plan().minimum_check}</p>
        <p>{plan().stop_when}</p>
        <For each={plan().unknowns}>{u=><small>{u}</small>}</For>
      </details>}</Show>
      <Show when={f().trail?.length}><details>
        <summary>此前的复核记录</summary>
        <p>以下记录已被更正，以本次核对为准。</p>
        <ol class="rf-log"><For each={f().trail}>{entry=><li>
          <time>{localTime(entry.checked_at)}</time>
          <p>按原构成复算为 {percent.format(entry.observed.adjusted*100)}%，与第一批相比{delta(entry.observed.points)}。</p>
          <small>{entry.observed.groups.map(g=>g.name+'组 '+g.first.join('/')+' → '+g.second.join('/')).join('，')}</small>
        </li>}</For></ol>
      </details></Show>
      </>}>{summary=><ResearchInquiry value={summary()} project={props.project} ws={props.ws}
        editable={props.editable} disabled={props.disabled} submit={props.submit}
        followup={f()} question={props.detail.question.question_id} refresh={props.refresh}/>}</Show>
      <Show when={canChange() && f().options}><div class="rd-actions">
        <For each={f().options}>{o=><button type="button" disabled={props.disabled} onClick={()=>props.action('select_evidence',{
          follow_revision:f().revision,preview_digest:f().selection_digest,option_id:o.id,
        })}>{o.label}</button>}</For><small>可暂不选择，两份记录都会保留。</small>
      </div></Show>
      <Show when={props.editable}><details><summary>跟踪方式</summary>
        <p>{f().waiting} 在已有授权内复查，另跑计算会先问你。</p>
        <Show when={f().original!=='manual'}><p>结束后保留原有复查条件。</p></Show>
        <button type="button" disabled={props.disabled} onClick={()=>props.action('end_follow',{follow_revision:f().revision})}>
          {f().original==='manual'?'改为手动':'结束本次持续跟踪'}</button>
      </details></Show>
    </section>}</Show>
    <Show when={canChange() && props.detail.follow_preview}>{p=><section class="rf-start">
      <p>{p().inquiry?'在已授权的资料中分次查找依据和反例。':p().waiting} 另跑计算会先问你。</p>
      <button type="button" disabled={props.disabled} onClick={()=>props.action('start_follow',{preview_digest:p().preview_digest})}>持续跟踪</button>
    </section>}</Show>
    <Show when={offer()}>{row=><Job {...props} offer={row()}/>}</Show>
    <Show when={props.detail.method_preview}>{p=><details class="rf-method" aria-label="方法建议">
      <summary>查看方法建议</summary>
      <strong>{p().title}</strong>
      <p>{p().limitation||'现有材料只够讨论方法，未发起计算。'}</p>
      <MethodDetail plan={p()}/>
    </details>}</Show>
    <Show when={canChange() && status() && props.detail.can_propose}>
      <button type="button" disabled={props.disabled} onClick={()=>find()}>
        {offer()?'重新核对本次范围':'查看本机核对建议'}
      </button>
    </Show>
    <Show when={canChange() && status() && props.detail.file_options}>{items=>
      <details><summary>有多份原表，选择要核对的版本</summary>
        <p>仅查看核对建议，暂不执行。</p>
        <For each={items()}>{o=><button type="button" disabled={props.disabled} onClick={()=>find(o.id)}>{o.label}</button>}</For>
      </details>}
    </Show>
  </div>;
}
