import {createEffect, createMemo, createSignal, For, on, onCleanup, onMount, Show} from 'solid-js';
import {Portal} from 'solid-js/web';
import {useClientPlatform} from '../clientPlatform';
import {composerIdentity} from '../stores/composer';
import {explain, listenResearchChanges, localTime, readResearch, researchWriter,
  type Inbox, type Notice, type ResearchPopup,type NoticeTarget} from '../api/researchControl';
import {connectResearchDelivery, type Hint} from '../utils/researchDelivery';
import NoticeList from './NoticeList';
import {DigestDialog,ResearchBrief} from './ResearchBrief';
import ResearchDecisionPanel from './ResearchDecisionPanel';
import ResearchHistory from './ResearchHistory';
import './ResearchControls.css';

export type ResearchTab = {summary:(value:import('../utils/actionNotices').ResearchActions)=>void;isOpen:()=>boolean};
const messages = {duplicate:'重复',frequent:'太频繁',irrelevant:'与我无关',incorrect:'判断有误'};
const feedbackHelp:Record<string,string> = {
  duplicate:'本版已静默。有实质变化时恢复提醒。',
  frequent:'普通变化只进简报，紧急事项仍按原设置提醒。',
  irrelevant:'本条动态已静默。可随时清除偏好。',
  incorrect:'已记录复核请求。原判断保留，可打开依据重新核对。',
};
const labels = ['过程','线索','待汇总','重要变化','需要处理'];
const detailPath = (id:string) => '/notices/'+encodeURIComponent(id);
const currentQuestion=(item:Notice)=>item.question_id && ['follow_review','research_execution'].includes(item.original_channel||'') ? item.question_id : '';

function LinkedResearch(props:{item:Notice;ws:string}) {
  const [tracked,showTracked]=createSignal('');
  return <Show when={tracked() || currentQuestion(props.item)} keyed fallback={
    <Show when={props.item.finding_id} keyed fallback={
      <ResearchDecisionPanel researchId={props.item.research_id} workspaceId={props.ws}
        initialQuestion={props.item.question_id} initialDecision={props.item.decision_id}/>
    }>{key=><ResearchHistory initial={key} project={props.item.research_id} ws={props.ws} onTracked={showTracked}/>}</Show>
  }>{id=><ResearchDecisionPanel compact researchId={props.item.research_id} workspaceId={props.ws} initialQuestion={id}/>}</Show>;
}

function ResearchDialog(props:{item:Notice;ws:string;close:()=>void}) {
  let dialog!:HTMLDialogElement;
  onMount(()=>dialog.showModal());
  onCleanup(()=>dialog.close());
  return <Portal mount={document.querySelector('.studio-shell') || document.body}><dialog class="rd-dialog" ref={dialog} aria-label="查看科研动态" onCancel={e=>{e.preventDefault();props.close();}}
    onKeyDown={e=>e.stopPropagation()}>
    <div class="rd"><div class="rd-line">
      <h3>{props.item.finding_id?'值得核对':props.item.title}</h3><button type="button" onClick={props.close}>关闭</button>
    </div><Show when={!props.item.finding_id}><p>{props.item.summary}</p></Show></div>
    <LinkedResearch item={props.item} ws={props.ws}/>
  </dialog></Portal>;
}

export default function ResearchNotices(props:{tab:ResearchTab;workspace?:string;hint?:Hint|null;close:()=>void;refresh:()=>void}) {
  const platform = useClientPlatform(), identity=composerIdentity();
  const [inbox,setInbox] = createSignal<Inbox>();
  const [detail,setDetail] = createSignal<Notice>();
  const inline=()=>detail() && (detail()!.finding_id || currentQuestion(detail()!)) ? detail()!.notice_id : '';
  const [brief,setBrief]=createSignal(false), [digest,setDigest]=createSignal('');
  const [dialog,setDialog] = createSignal<{item:Notice;ws:string}>();
  const [error,setError] = createSignal(''), [message,setMessage] = createSignal('');
  const [busy,setBusy] = createSignal(false);
  const [loadingError,setLoadingError] = createSignal('');
  const [confirm,setConfirm] = createSignal('');
  const [snapshot,setSnapshot] = createSignal(0);
  let disposed=false, generation=0, turn=0;
  let quietRevision:string|undefined;
  let back:HTMLButtonElement|undefined, trigger:HTMLButtonElement|undefined;
  const current = (key=generation) => !disposed && key===generation && composerIdentity()===identity;
  const write = createMemo(()=>researchWriter(props.workspace));
  const active = () => !!props.hint && !!props.workspace;
  const open = () => props.tab.isOpen() && active();
  const denied = () => {
    setBrief(false);setDigest('');setInbox();setDialog();setDetail();setError('');setLoadingError('');setMessage('');setConfirm('');setBusy(false);
  };
  const reload = async (more=false) => {
    if (!active() || !current()) return;
    const stamp=props.hint?.inbox_revision;
    const key=generation, n=++turn, cursor=more?inbox()?.next_cursor || 0:0;
    try {
      const result=await readResearch<Inbox>('/notices',props.workspace,{cursor,limit:more?50:Math.max(50,Math.min(inbox()?.items.length || 0,200))});
      if (!current(key) || turn!==n) return;
      setLoadingError('');
      const prior=cursor?inbox()?.items || []:[];
      // A closed bell containing only undated review suggestions does not
      // need to reopen every original on every completed-task refresh.
      quietRevision=!cursor && !result.next_cursor && !result.pending && !result.snoozed &&
        !result.pending_actions?.length && result.items.every(r=>r.kind==='history'&&!r.deadline) ? stamp : undefined;
      const seen=new Set(prior.map(n=>n.notice_id));
      setInbox({...result,items:prior.concat(result.items.filter(row=>!seen.has(row.notice_id)))});
      const row = detail();
      if (row && !busy()) {
        const latest = await readResearch<Notice>(detailPath(row.notice_id),props.workspace);
        if (current(key) && n===turn && row.notice_id===detail()?.notice_id && !busy()) setDetail(latest);
      }
    } catch(err) {
      if (current(key) && turn===n) {
        // Keep the last view and unsent input during a transient disconnect.
        if ([401,403,404,410].includes((err as {status?:number}).status || 0)) denied();
        setLoadingError(explain(err));
      }
    }
  };
  const run = async (fn:(key:number)=>Promise<void>)=>{
    if (busy() || !current()) return;
    const key=generation;setBusy(true);setError('');setMessage('');setConfirm('');
    try {await fn(key);}
    catch(err) {if(current(key))setError(explain(err));}
    finally {if(current(key))setBusy(false);}
  };
  const launch = (item:ResearchPopup | (NoticeTarget & {purpose?:never}), fromDigest=false) => void run(async key=>{
    if (item.purpose==='digest') {
      setDialog();setDigest(item.delivery_id);return;
    }
    const latest=await readResearch<Notice>(detailPath(item.notice_id),item.workspace_id);
    if (!current(key) || !props.hint || latest.research_id!==item.research_id ||
        latest.version<item.version || latest.muted || (!fromDigest && !(latest.pending || latest.unread))) return;
    if (fromDigest && latest.version!==item.version) return;
    setDigest('');
    setDialog({item:latest,ws:item.workspace_id});
  });
  const delivery = connectResearchDelivery(platform.researchNotifications,current,item=>launch(item));
  const reset = () => {quietRevision=undefined;generation++;turn++;denied();};
  const scope = createMemo(()=>JSON.stringify([props.workspace,!!props.hint]));
  createEffect(on(scope,()=>{reset();}));
  createEffect(on(()=>props.workspace,()=>{if (active()) void reload();},{defer:true}));
  createEffect(on(()=>props.hint,hint=>{
    delivery.sync(hint || null);
    if (hint && active() && !busy() && (!quietRevision || quietRevision!==hint.inbox_revision ||
        open() || dialog() || loadingError())) void reload();
  },{defer:true}));
  createEffect(on(open,value=>{
    if (!value) {setBrief(false);setDetail();setConfirm('');setMessage('');}
    else void reload();
  }));
  createEffect(()=>delivery.viewing(dialog()?.item.notice_id || (open()?detail()?.notice_id:'') || ''));
  createEffect(()=>{
    const value = inbox();
    const actions = value?.items.filter(n => n.pending && !n.muted && n.notice_id).map(n => ({
      kind:'review' as const, page:'review' as const, title:n.title, sessionId:n.session_id || '',
      workspaceId:props.workspace, externalId:n.action_id, runtimeId:'research:' + n.notice_id,
      action:n.original_channel === 'human_review' && n.action_id ? undefined : 'research' as const,
      revision:String(n.version), progress:'科研',
      inspect:(target:HTMLButtonElement) => inspect(n.notice_id, target),
    })) || [];
    props.tab.summary({available:active() && (!!value?.items.length || !!loadingError() || !!error() || !!detail()),
      bell:value?.bell||0, pending:value?.pending_actions||[], actions,
      incomplete:!!loadingError() || !!value?.pending_actions?.some(id => !actions.some(n => n.externalId === id))});
  });
  onMount(()=>{
    if (props.hint) delivery.sync(props.hint);
    if (active()) void reload();
    const unsubscribe = listenResearchChanges(()=>{props.refresh();if(!busy())void reload();});
    onCleanup(unsubscribe);
  });
  onCleanup(()=>{disposed=true;generation++;delivery.dispose();});
  const rows = createMemo(()=>[...(inbox()?.items||[])].sort((a,b)=>Number(a.muted)-Number(b.muted) ||
    Number(b.pending)-Number(a.pending) || Number(b.urgent)-Number(a.urgent) || b.level-a.level || b.watermark-a.watermark));
  const inspect = (id:string,target:HTMLButtonElement)=>void run(async key=>{
    trigger=target;
    const result=await readResearch<Notice>(detailPath(id),props.workspace);
    if (current(key)&&open()) {
      setDetail(result);
      back?.focus();
    }
  });
  const list = () => {
    // Returning to the inbox never needs to wait for a write or a list refresh.
    setDetail();setConfirm('');setMessage('');setError('');
    if (trigger?.isConnected && !trigger.disabled) trigger.focus({preventScroll:true});
    else document.querySelector<HTMLButtonElement>('.studio-notices[open] .notice-kind[aria-pressed=true]')?.focus();
  };
  const action = (action:string,extra:object={})=>void run(async key=>{
    const d = detail()!;
    await write()(detailPath(d.notice_id)+'/actions',{action,version:d.version,question_revision:d.question_revision||0,...extra},d.state_revision);
    if (!current(key)) return;
    const value = await readResearch<Notice>(detailPath(d.notice_id),props.workspace);
    if (!current(key)) return;
    if (open() && detail()?.notice_id === d.notice_id) {
      setDetail(value);
      setMessage(action==='stop'?'已停止跟踪，实验保持不变。':action==='read'?'已标记阅读的版本。':'已记录。');
    }
    await reload();
  });
  const readAll = () => void run(async key=>{
    const result=await write()<{marked:number}>('/notices/read-all',{watermark:snapshot()},0);
    if (!current(key)) return;
    setMessage('已标记 '+result.marked+' 条科研动态。');await reload();
  });
  const visit = () => void run(async key=>{
    const d = detail()!;
    const latest = await readResearch<Notice>(detailPath(d.notice_id),props.workspace);
    if (!current(key) || !open() || detail()?.notice_id !== d.notice_id) return;
    if (latest.version!==d.version || latest.pending!==d.pending) {
      setDetail(latest);setMessage('状态已变化，请核对当前版本。');return;
    }
    props.close();
    if (latest.pending && latest.original_channel==='human_review') {
      window.dispatchEvent(new CustomEvent('tcode-reveal-human-review-panel',{detail:{reviewId:latest.action_id}}));
    } else setDialog({item:latest,ws:props.workspace!});
  });
  return <>
    <Show when={open()}><div class="rd rd-inbox" role="group" aria-label="科研动态" onKeyDown={e=>{
      if(e.key!=='Escape'||e.defaultPrevented||e.isComposing||(!detail()&&!confirm()))return;
      e.preventDefault();e.stopPropagation();if(confirm())setConfirm('');else list();
    }}>
      <Show when={error() || loadingError()}><p role="alert" class="rd-error">{error() || loadingError()} <button type="button" onClick={()=>{setError('');void reload();}}>重新加载</button></p></Show>
      <Show when={message()}><p role="status" class="rd-result">{message()}</p></Show>
      <div hidden={!!detail()}>
        <div class="rd-line"><strong>今日变化 {inbox()?.today.count || 0}</strong><small>待处理 {inbox()?.pending || 0}，已静默 {inbox()?.snoozed || 0}</small></div>
        <details onToggle={e=>setBrief(e.currentTarget.open)}><summary>今日简报</summary>
          <Show when={brief()}><ResearchBrief ws={props.workspace} current={current} busy={busy()}
            inspect={(item,target)=>inspect(item.notice_id,target)}/></Show>
        </details>
        <div hidden={brief()}>
        <NoticeList label="科研动态" searchPlaceholder="搜索问题或变化…" items={rows()} keyOf={item=>item.notice_id}
          searchText={item=>[item.title,item.summary,item.reason].join(' ')} empty="暂无科研变化">
          {item=><button type="button" class="rd-notice" disabled={busy()} onClick={e=>inspect(item.notice_id,e.currentTarget)}>
            <span class="rd-line"><strong>{item.title}</strong>
              <small>{item.muted?'已静默':labels[item.level]}{item.urgent && !item.muted?' · 1 小时内截止':''}{item.unread && !item.muted?' · 未读':''}</small>
            </span><span>{item.summary}</span>
          </button>}
        </NoticeList>
        </div>
        <div class="rd-actions">
          <Show when={!brief() && inbox()?.next_cursor}><button type="button" disabled={busy()} onClick={()=>void reload(true)}>加载更早动态</button></Show>
          <Show when={inbox()?.unread}><button type="button" disabled={busy()} onClick={()=>{setSnapshot(inbox()!.watermark);setConfirm('all');}}>科研动态全部已读</button></Show>
          <button type="button" onClick={()=>{props.close();window.dispatchEvent(new Event('tcode:open-research-settings'));}}>通知设置</button>
        </div>
        <Show when={confirm()==='all'}><div class="rd-confirm"><p>仅标记当前工作区此刻已有的科研动态。待处理事项和任务回执保持不变。</p>
          <button type="button" disabled={busy()} onClick={readAll}>确认全部已读</button>
          <button type="button" onClick={()=>setConfirm('')}>取消</button></div></Show>
      </div>
      <Show when={detail()}>{d=><article>
        <div class="rd-line"><button type="button" ref={back} onClick={list}>返回动态</button>
          <small>{labels[d().level]}{d().urgent?' · 1 小时内截止':''} · 第 {d().version} 版</small></div>
        <Show when={inline()} keyed fallback={<h3>{d().title}</h3>}>
          {_key=><LinkedResearch item={d()} ws={props.workspace!}/>}
        </Show>
        <Show when={d().previous}><p>此前 · {d().previous}</p></Show>
        <Show when={!inline()}><p>{d().summary}</p></Show>
        <Show when={d().has_analysis}><p>判断详情附有待核实的分析建议。</p></Show>
        <Show when={d().until_change}><p>已暂缓至下一次实质变化。</p></Show>
        <Show when={d().feedback}>{key=><p>{feedbackHelp[key()]}</p>}</Show>
        <Show when={d().deadline}><p class="rd-warn">处理截止 {localTime(d().deadline,props.hint?.timezone)}</p></Show>
        <small>{localTime(d().updated_at,props.hint?.timezone)} {d().snoozed_until && '暂缓至 '+localTime(d().snoozed_until)}</small>
        <div class="rd-actions">
          <Show when={!inline() && (d().decision_id || d().question_id || d().pending)}>
            <button type="button" disabled={busy()} class="rd-primary" onClick={visit}>{d().pending?'去处理':d().finding_id?'查看问题与依据':'查看判断与依据'}</button>
          </Show>
          <Show when={d().unread}><button type="button" disabled={busy()} onClick={()=>action('read')}>标为已读</button></Show>
          <Show when={d().muted || d().feedback || d().snoozed_until}>
            <button type="button" disabled={busy()} onClick={()=>action('resume')}>清除提醒偏好</button>
          </Show>
          <button type="button" disabled={busy()} onClick={()=>setConfirm('snooze')}>暂缓提醒</button>
          <Show when={!inline() && d().question_id}><button type="button" disabled={busy()} onClick={()=>setConfirm('stop')}>停止跟踪</button></Show>
        </div>
        <Show when={confirm()==='snooze'}><form class="rd-confirm" onSubmit={e=>{
          e.preventDefault();const until=String(new FormData(e.currentTarget).get('until'));
          action('snooze',{until:new Date(until).toISOString()});
        }}>
          <div class="rd-actions">
            <button type="button" disabled={busy()} onClick={()=>action('until_change')}>下次有变化再提醒</button>
            <button type="button" disabled={busy()} onClick={()=>action('snooze',{until:new Date(Date.now()+86400000).toISOString()})}>暂缓一天</button>
          </div>
          <label>暂缓到（本地时间）<input name="until" type="datetime-local" required/></label>
          <button type="submit" disabled={busy()}>确认暂缓</button><button type="button" onClick={()=>setConfirm('')}>取消</button>
        </form></Show>
        <Show when={confirm()==='stop'}><div class="rd-confirm"><p>停止跟踪该问题，保留已提交的实验。</p>
          <button type="button" disabled={busy()} onClick={()=>action('stop')}>确认停止跟踪</button>
          <button type="button" onClick={()=>setConfirm('')}>取消</button></div></Show>
        <details><summary>反馈</summary><div class="rd-actions">
          <For each={Object.entries(messages)}>{([key,label])=><button type="button" disabled={busy()}
            aria-pressed={key===d().feedback} onClick={()=>action('feedback',{feedback:key})}>{label}</button>}</For>
        </div><small>判断有误会记录复核请求，其他反馈只调整提醒。</small></details>
        <details><summary>全部变化（{d().history?.length || 0}）</summary>
          <For each={d().history}>{h=><div class="rd-entry"><small>版本 {h.version} · {localTime(h.created_at,props.hint?.timezone)}</small>
            <p>{h.summary}</p></div>}</For>
        </details>
      </article>}</Show>
    </div></Show>
    <Show when={digest()} keyed>{id=><DigestDialog ws={props.workspace} current={current} busy={busy()} delivery={id}
      close={()=>setDigest('')} inspect={item=>launch(item,true)}/>}</Show>
    <Show when={dialog()} keyed>{target=><ResearchDialog {...target} close={()=>setDialog()}/>}</Show>
  </>;
}
