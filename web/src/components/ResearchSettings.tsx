import {For, Show, createMemo, createSignal, onCleanup, onMount} from 'solid-js';
import {ExecutionSettings} from './ResearchExecution';
import ResearchHistoryScope,{sourceNames} from './ResearchHistoryScope';
import {historyDefaults,pickScope,previewHistory,sameScope} from '../api/researchHistory';
import type {HistoryGrant,HistoryRecipient} from '../api/researchControl';
import './ResearchHistory.css';
import {listResearchProjects, type ResearchProject} from '../api/research';
import {composerIdentity} from '../stores/composer';
import {useClientPlatform} from '../clientPlatform';
import {explain, localTime, modelAvailability, readResearch, researchWriter, type AccountView, type Autonomy,
  type Frequency, type Reminder, type ReminderView, type NativeAccess} from '../api/researchControl';
import {Usage, LimitsForm, ProjectPicker, amount, states, LimitFeedback} from './ResearchUsage';
import {boundedProjects, budgetRange, ceilings, frequencies, hasFeeLimit, moneyFields, overrides, preset, zeroLimit} from '../utils/researchBudget';
import './ResearchControls.css';

const modes = {silent:'静默研究', digest:'每日简报', smart:'智能提醒', involved:'深度参与'};
const zone = () => Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';

function ZoneSelect(props:{label:string;value:string;set:(zone:string)=>void}) {
  const supported=(Intl as typeof Intl & {supportedValuesOf?:(key:string)=>string[]}).supportedValuesOf;
  const local=zone();
  const zones=[...new Set([local,'UTC',props.value,...(supported?.('timeZone') || [])])];
  return <label>{props.label}<select value={props.value} onChange={e=>props.set(e.currentTarget.value)}>
    <For each={zones}>{key=><option value={key}>{key}{key===local?' · 本机':''}</option>}</For>
  </select></label>;
}

export default function ResearchSettings(props: {workspaceId?: string; desktop: boolean; onOpenTasks?:()=>void; onOpenResearch?:()=>void}) {
  return <Show keyed when={JSON.stringify([composerIdentity(),props.workspaceId])}>
    {_key => <Account ws={props.workspaceId} desktop={props.desktop} onOpenTasks={props.onOpenTasks} onOpenResearch={props.onOpenResearch}/>}
  </Show>;
}

function NotificationPermission(){
  const api=useClientPlatform().researchNotifications;
  const [status,show]=createSignal<NativeAccess>('system'), [checking,setChecking]=createSignal(false);
  const check=async(request=false)=>{
    if (!api?.permission || checking()) return;
    setChecking(true);
    try {show(await api.permission(request));}
    catch {show('unknown');}
    finally {setChecking(false);}
  };
  onMount(()=>void check());
  return <Show when={status()!=='system'}>
    <div class="rd-actions">
      <small role="status">{({
        allowed:'本机已允许通知。',denied:'本机未允许通知。可在系统设置的“通知”中开启，之后重新检查。',
        not_determined:'本机还未授权系统通知。未授权时仅保留应用内动态。',
        quiet:'本机已静默通知。可在系统设置的“通知”中调整提醒样式。',
        unknown:'暂时无法读取本机通知权限。',system:'',
      })[status()]}</small>
      <Show when={status()!=='allowed'}>
        <button type="button" disabled={checking()} onClick={()=>void check(status()==='not_determined')}>
          {checking()?'正在检查…':status()==='not_determined'?'请求本机通知权限':'重新检查权限'}
        </button>
      </Show>
    </div>
  </Show>;
}

function Account(props: {ws?: string; desktop: boolean; onOpenTasks?:()=>void; onOpenResearch?:()=>void}) {
  const id = composerIdentity();
  const write = researchWriter();
  const [view,setView] = createSignal<AccountView>();
  const [history,setHistory]=createSignal<HistoryGrant>();
  const [reminders,setReminders] = createSignal<ReminderView>();
  const [projects,setProjects] = createSignal<ResearchProject[]>([]);
  // With no open chat the server resolves the default workspace. Never infer it
  // from a previous session or pass an empty scope to a budget or grant.
  const workspace = () => props.ws?.trim() || projects()[0]?.workspace_id;
  const [draft,setDraft] = createSignal<Autonomy>();
  const [notice,setNotice] = createSignal<Reminder>();
  const [digestSelection,setDigestSelection] = createSignal<HistoryRecipient[]>([]);
  const [busy,setBusy] = createSignal(false), [error,setError] = createSignal(''), [message,setMessage] = createSignal('');
  const [confirm,setConfirm] = createSignal(''), [pause,setPause] = createSignal(0);
  const [stale,setStale] = createSignal(false);
  let manual:ReturnType<typeof overrides>={};
  const [projectError,setProjectError] = createSignal('');
  let disposed = false;
  onCleanup(()=>{ disposed = true; });
  const current = () => !disposed && composerIdentity() === id;
  const run = async (fn:()=>Promise<void>, ok='') => {
    if (busy() || !current()) return;
    setBusy(true); setError(''); setMessage(''); setConfirm('');
    try { await fn(); if (current()) setMessage(ok); }
    catch (err) {
      if (!current()) return;
      const status=(err as {status?:number})?.status;
      setError(status===404 ? '当前站点未提供科研设置，请检查服务版本。' : explain(err));
      if (status===409 && view() && reminders()) {
        try {
          const [next,prefs]=await readCurrent();
          if (!current()) return;
          if (next.revision!==view()!.revision || next.capabilities.revision!==caps().revision ||
              prefs.revision!==reminders()!.revision) {
            setConfirm(''); setStale(true); setError('');
          }
          setView(next); setReminders(prefs);
        } catch { /* Keep the draft, original error and revision on read failure. */ }
      }
    }
    finally { if (current()) setBusy(false); }
  };
  const a = () => draft()!, r = () => notice()!, caps = () => view()!.capabilities;
  const projectName = (ref:{workspace_id:string;research_id:string})=>
    projects().find(p=>ref.workspace_id===workspace() && ref.research_id===p.research_id)?.title
    || ref.workspace_id+' · 课题尾号 '+ref.research_id.slice(-6);
  const feishuIssue = () => {
    const bound=reminders()!.feishu;
    if (!bound.revision) return bound.hint || '请先在飞书接入中配置并绑定私聊。';
    if (r().projects.some(p=>p.workspace_id!==bound.workspace_id))
      return '飞书私聊只接收工作区 '+bound.workspace_id+' 的动态。请取消其他工作区的勾选，或只用系统弹窗。';
    return '';
  };
  const canSaveReminders = () => !(r().desktop || r().feishu) ||
    (reminders()!.capabilities.enabled && !!r().projects.length && !(r().feishu && feishuIssue()));
  const priceIssue = () => {
    const target=model();
    if (!target) return '';
    if (!target.tariff) {
      if (hasFeeLimit(a()))
        return '该模型价格未知，无法执行费用上限。请选择有价目的模型。';
      if (!a().allow_unpriced) return '请确认是否允许按用量限制研究。';
    } else if (!target.tariff.bounded) return '该模型不能锁定用量上限。';
    else if (target.tariff.currency!==a().currency) return '计价币种已变化，请重新选择模型并核对金额。';
    return '';
  };
  // Only mode changes may reset the expanded panels. Editing a time or a
  // limit must keep focus and leave the user's expansion state intact.
  const customLimits = createMemo(()=>draft()?.frequency==='custom');
  const digestTimes = createMemo(()=>notice()?.mode==='digest');
  const model = createMemo(()=>view()?.capabilities?.models.find(m=>m.model===draft()?.model));
  const range=createMemo(()=>draft() ? budgetRange(a(),model()?.tariff || null) : undefined);
  const update = (patch: Partial<Autonomy>) => {
    setConfirm('');setMessage('');
    if(patch.frequency==='never'||(patch.projects&&history()&&!patch.projects.some(p=>sameScope(p,history()!))))setHistory();
    setDraft({...a(),...patch});
  };
  const eligibleHistory=createMemo(()=>draft()?.projects.filter(p=>p.workspace_id===workspace() &&
      projects().some(row=>row.research_id===p.research_id) && !view()?.history?.some(g=>sameScope(g,p))) || []);
  const reviewEnable=()=>void run(async()=>{
    const change=history();
    if(change){
      const checked=await previewHistory(view()!,{...a(),projects:boundedProjects(a()),paused_until:0},change);
      if(!current()||history()!==change)return;
      setHistory(checked);
    }
    setConfirm('enable');
  });
  const revokeHistory=(change:HistoryGrant)=>void run(async()=>{
    const result=await write<AccountView>('/autonomy',{
      action:'revoke_history',history_changes:[pickScope(change)],
    },view()!.revision,'PATCH');
    if(current())setView(result);
  },'已关闭此课题的历史回顾，保留已跟踪的问题和用量。');
  const eligibleDigests = createMemo(() => {
    const prefs=notice();
    if (!prefs || !(prefs.daily_digest || prefs.mode==='digest') || !(prefs.desktop || prefs.feishu)) return [];
    return (view()?.history || []).filter(h=>h.grant_revision && prefs.projects.some(p=>sameScope(p,h)));
  });
  const inDigest = (h:HistoryGrant) => digestSelection().some(p=>
    sameScope(p,h) && p.grant_revision===h.grant_revision);
  const includedDigests = () => eligibleDigests().filter(inDigest).map(h=>({
    ...pickScope(h),grant_revision:h.grant_revision,
  }));
  const remind = (patch: Partial<Reminder>) => {
    setConfirm('');setMessage('');
    const next = {...r(),...patch};
    const target = (p:Reminder) => p.feishu && (!p.desktop || p.preferred==='feishu') ? 'feishu' : p.desktop ? 'desktop' : '';
    if (target(next)!==target(r()) || !(next.daily_digest || next.mode==='digest')) setDigestSelection([]);
    else if (patch.projects) setDigestSelection(prev=>prev.filter(h=>next.projects.some(p=>sameScope(p,h))));
    setNotice(next);
  };
  const readCurrent=()=>Promise.all([
    readResearch<AccountView>('/autonomy'),readResearch<ReminderView>('/notice-preferences'),
  ]);
  const load = async () => {
    const [account, prefs] = await readCurrent();
    if (!current()) return;
    setHistory();
    setView(account); setReminders(prefs); setStale(false);
    manual=overrides(account.preview);
    setDraft(account.revision ? account.preview : {...account.preview,timezone:zone()});
    setNotice(prefs.revision ? prefs.settings : {...prefs.settings,timezone:zone()});
    setDigestSelection(prefs.history_projects || []);
    setProjects([]); setProjectError('');
    if (account.capabilities.service ||
        (account.capabilities.manual_desktop && account.capabilities.mode==='suggest')) {
      try {
        const result = await listResearchProjects(props.ws,false);
        const active = result.projects.filter(p=>p.status==='active');
        const scope = props.ws?.trim() || active[0]?.workspace_id;
        if (active.some(p=>!scope || (p.workspace_id && p.workspace_id!==scope)))
          throw new Error('无法核对课题所属工作区，请重新载入。');
        if (current()) setProjects(active);
      } catch (err) { if (current()) setProjectError(explain(err)); }
    }
  };
  onMount(()=>void run(load));
  const refresh = () => void run(async()=>{
    const next = await readResearch<AccountView>('/autonomy');
    if (!current()) return;
    if (next.revision!==view()!.revision || next.capabilities.revision!==caps().revision) {
      throw Object.assign(new Error('另一窗口已修改设置。草稿已保留。'),{status:409});
    }
    setView(next);
  },'已更新用量。');
  const toggleSuggestions = () => void run(async()=>{
    await write('/suggestions',{settings:{enabled:caps().mode!=='suggest'}},caps().revision,'PATCH');
    await load();
  },'科研建议设置已保存。');
  const apply = (action:'preview'|'enable'|'disable'|'pause'|'resume') => void run(async()=>{
    const payload = action==='preview' || action==='enable' ?
      {settings:{...a(),projects:boundedProjects(a()),paused_until:0}, model_revision:model()?.revision || ''} :
      action==='pause' ? (pause()===0 ? {until_tomorrow:true} : {paused_until:Date.now()/1000 + pause()*3600}) : {};
    const extra=action==='enable' && history()?.confirmation ? {history_changes:[history()]} : {};
    const result = await write<AccountView>('/autonomy',{action,...payload,...extra,confirm:action==='enable'||action==='resume'},
      view()!.revision,'PATCH');
    if (!current()) return;
    setView(result);
    if(action==='enable'||action==='disable')setHistory();
    if (action==='enable' || action==='preview') setDraft(result.preview);
    if (action==='disable') {manual={}; setDraft(result.settings);}
  },{preview:'预览已保存，当前生效设置保持不变。', enable:'后台研究设置已生效。', disable:'已关闭后台研究，已受理请求仍会结算。',
     pause:'已暂停新请求。',resume:'已按原配置恢复。'}[action]);
  const saveReminders = () => void run(async()=>{
    const result = await write<ReminderView>('/notice-preferences',{
      settings:{...r(),feishu_revision:r().feishu ? reminders()!.feishu.revision : ''},
      history_projects:includedDigests(),
      confirm:r().desktop || r().feishu,
    },reminders()!.revision,'PATCH');
    if (current()) {setReminders(result);setNotice(result.settings);setDigestSelection(result.history_projects || []);}
  },'科研通知偏好已保存。');
  function feedback() {
    return <><Show when={stale()}><div class="rd-confirm" role="alert" tabIndex={-1} ref={el=>queueMicrotask(()=>el.isConnected && el.focus())}>
        <p>另一窗口已更新设置。已显示最新生效状态，你的草稿尚未提交。</p>
        <p>科研提醒 · {modes[reminders()!.settings.mode]}，系统弹窗{reminders()!.settings.desktop?'开启':'关闭'}，飞书{reminders()!.settings.feishu?'开启':'关闭'}。</p>
        <button type="button" disabled={busy()} onClick={()=>setStale(false)}>保留草稿并重新核对</button>
        <button type="button" disabled={busy()} onClick={()=>void run(load)}>使用最新设置</button>
      </div></Show>
      <Show when={error()}><p class="rd-error" role="alert">{error()}</p></Show>
      <Show when={message()}><p class="rd-result" role="status">{message()}</p></Show></>;
  }
  return <div class="settings-page rd" aria-busy={busy()}>
    <div class="rd-line"><h2>自主研究</h2>
      <button type="button" disabled={busy()} onClick={()=>void run(load)}>重新载入设置</button></div>
    {feedback()}
    <Show when={view() && reminders() && draft() && notice()} fallback={<p>{busy()?'正在核对账号设置…':'请确认已登录且当前站点开放科研设置。'}</p>}>
      <section class="rd-section">
        <div class="rd-line"><h3>科研建议</h3>
          <span>{caps().mode==='suggest'?'已开启':caps().mode==='shadow'?'仅策略对照':'已关闭'}</span></div>
        <p>{caps().manual_desktop ? '在本机跟踪问题，只使用你添加的材料，不自动收集聊天记录。' : '跟踪问题、检查材料和保存判断。'}开启后仍需单独授权后台调用和主动推送。</p>
        <Show when={caps().suggestions_permitted} fallback={<p class="rd-warn">
          {caps().service ? '管理员未开放科研建议。' : '本站点尚未启用研究服务，请先由管理员检查研究总开关。'}</p>}>
          <button type="button" disabled={busy()} onClick={()=>caps().mode==='suggest' ? setConfirm('off') : toggleSuggestions()}>
            {caps().mode==='suggest'?'关闭科研建议':'开启科研建议'}</button>
          <Show when={confirm()==='off'}><div class="rd-confirm">
            <p>关闭会同时撤销后台研究、执行、线索跟踪和主动推送授权，保留已受理记录。</p>
            <button type="button" disabled={busy()} onClick={toggleSuggestions}>确认关闭全部科研授权</button>
            <button type="button" onClick={()=>setConfirm('')}>取消</button></div></Show>
        </Show>
        <Show when={caps().mode==='suggest' && props.onOpenResearch && !projectError() && !projects().length && !busy()}>
          <div class="rd-actions">
            <small>还没有课题。用一个问题开始，之后再选择是否开启后台研究。</small>
            <button type="button" onClick={props.onOpenResearch}>前往研究中心</button>
          </div>
        </Show>
        <Show when={projectError()}><p role="alert" class="rd-error">课题列表不可用。{projectError()}</p></Show>
      </section>
      <Show when={caps().mode==='suggest' && caps().controlled_available}>
        <For each={projects()}>{project=>
          <ExecutionSettings name={project.title} project={project.research_id} ws={workspace()} disabled={busy()}/>
        }</For>
      </Show>
      <Show when={caps().mode==='suggest' || view()!.enabled || reminders()!.settings.desktop || reminders()!.settings.feishu || view()!.entries.length}>
        <section class="rd-section">
          <div class="rd-line"><h3>后台研究</h3><strong>{view()!.paused?'已暂停':view()!.active?'已启用':'未运行'}</strong></div>
          <Show when={view()!.blocked || caps().reason}><p class="rd-warn">{explain(view()!.blocked || caps().reason)}</p></Show>
          <Show when={view()!.enabled} fallback={<p>当前不发起后台模型请求。</p>}>
            <p>生效中 · {frequencies[view()!.settings.frequency]}，{view()!.settings.projects.length} 个课题共用额度，模型 {view()!.settings.model}。</p>
            <Show when={view()!.paused}><p>暂停至 {localTime(view()!.settings.paused_until,view()!.settings.timezone)}，到时自动恢复。</p></Show>
            <For each={view()!.project_usage}>{p=><>
              <p>{projectName(p)} · {view()!.blocked ? '等待核对' :
                modelAvailability(p.next_check,view()!.server_time,view()!.settings.timezone)}</p>
              <LimitFeedback item={p.last_limit} currency={view()!.settings.currency} zone={view()!.settings.timezone}/>
            </>}</For>
            <div class="rd-actions">
              <Show when={!view()!.paused} fallback={<button type="button" disabled={busy()||!caps().enabled} onClick={()=>apply('resume')}>按生效设置恢复研究</button>}>
                <select aria-label="暂停时长" onChange={e=>setPause(Number(e.currentTarget.value))} value={pause()}>
                  <option value="0">暂停至明天</option><option value="1">1 小时</option><option value="24">24 小时</option><option value="168">7 天</option></select>
                <button type="button" disabled={busy()} onClick={()=>apply('pause')}>暂停研究</button>
              </Show>
              <button type="button" disabled={busy()} onClick={()=>apply('disable')}>关闭后台研究</button>
            </div>
          </Show>
          <For each={view()!.history}>{change=><div class="rd-entry">
            <div class="rd-line"><h4>历史回顾 · {projectName(change)}</h4>
              <button type="button" disabled={busy()} onClick={()=>revokeHistory(change)}>关闭历史回顾</button>
            </div>
            <small>{sourceNames(change.sources)}。{change.model_sources.length?
              '允许模型核对'+sourceNames(change.model_sources)+'的脱敏片段。':'仅在本站核对。'}
              关闭后清除复盘内容，已跟踪的问题和用量会保留。</small>
          </div>}</For>
          <Show when={props.onOpenTasks}><details><summary>其他可能产生费用的任务</summary>
            <p>关闭后台研究不影响已启动的目标、旧续跑或定时任务。它们使用各自的授权和预算。</p>
            <button type="button" onClick={props.onOpenTasks}>管理定时任务</button>
          </details></Show>
        </section>
        <Show when={view()!.enabled || view()!.entries.length || view()!.usage.unknown_requests}>
          <Usage view={view()!} busy={busy()} refresh={refresh} title={projectName}/>
        </Show>
        <form class="rd-section" onInput={()=>setConfirm('')} onSubmit={e=>{e.preventDefault();if (!stale()) apply('preview');}}>
          <h3>频率与费用</h3>
          <p>普通分析默认只看新材料，跳过手动复查的问题。历史回顾需另外选择。两者都不会自动启动实验。</p>
          <fieldset disabled={busy() || stale()}>
            <label>研究频率<select value={a().frequency} onChange={e=>update(preset(e.currentTarget.value as Frequency,a(),manual))}>
              <For each={Object.entries(frequencies)}>{([key,label])=><option value={key}>{label}</option>}</For>
            </select></label>
            <Show when={a().frequency!=='never'} fallback={<Show when={view()!.enabled} fallback={<p>默认关闭。选择频率后可先预览费用和范围。</p>}>
              <p class="rd-warn">当前仍按生效设置研究。确认关闭后立即停止新请求，已受理请求仍会结算。</p>
              <button type="button" class="rd-primary" onClick={()=>apply('disable')}>改为从不并关闭研究</button>
            </Show>}>
              <p>各课题至少间隔 {a().min_minutes%60===0 ? (a().min_minutes/60)+' 小时' : a().min_minutes+' 分钟'}。本站点每日合计最多 {a().max_rounds} 轮、{a().max_requests} 次请求、{a().max_tokens} token。</p>
              <LimitsForm part="money" value={a()} currency={a().currency} update={patch=>update(patch as Partial<Autonomy>)}/>
              <small>不填金额上限仍受用量限制，填 0 会阻止新请求。本站点同一账号的课题和设备共享预算。</small>
              <details class="rd-options">
                <summary>单次与每日费用上限（可选）</summary>
                <LimitsForm part="short" value={a()} currency={a().currency} update={patch=>update(patch as Partial<Autonomy>)}/>
              </details>
              <details class="rd-options" open={customLimits()}>
                <summary>可用时段与用量限制 · {a().window_start===a().window_end ? '全天' : a().window_start+' – '+a().window_end}</summary>
              <div class="rd-fields">
                <ZoneSelect label="研究时区" value={a().timezone} set={timezone=>update({timezone})}/>
                <label>允许开始<input type="time" required value={a().window_start} onInput={e=>update({window_start:e.currentTarget.value})}/></label>
                <label>允许结束<input type="time" required value={a().window_end} onInput={e=>update({window_end:e.currentTarget.value})}/></label>
              </div>
              <small>起止相同表示全天。跨午夜时按所选时区计算。</small>
              <LimitsForm part="volume" value={a()} currency={a().currency} ceiling={ceilings(a().frequency)}
                update={patch=>{
                  const next={...a(),...patch} as Autonomy;
                  const fresh=overrides(next);
                  for (const key of Object.keys(patch) as (keyof typeof manual)[]) {
                    if (fresh[key]==null) delete manual[key]; else manual[key]=fresh[key];
                  }
                  update(next);
                }}/>
              <div class="rd-fields">
                <label>单次总 token<input type="number" min="1" max="1000000" required value={a().per_request_tokens}
                  onChange={e=>update({per_request_tokens:e.currentTarget.valueAsNumber})}/></label>
                <label>单次输出 token<input type="number" min="1" max={Math.min(8192,a().per_request_tokens-1)} required value={a().output_tokens}
                  onChange={e=>update({output_tokens:e.currentTarget.valueAsNumber})}/></label>
              </div>
              <small>预设档只能收紧额度，换档不会清零。</small>
              </details>
              <ProjectPicker ws={workspace()} active={projects()} selected={boundedProjects(a())} limits={a()} currency={a().currency}
                update={projects=>update({projects})}/>
              <label>后台模型<select value={a().model} onChange={e=>{
                const model = e.currentTarget.value;
                const currency = caps().models.find(m=>m.model===model)?.tariff?.currency || a().currency;
                update({model,currency,allow_unpriced:false});
              }}><option value="">选择已配置的模型</option>
                <For each={caps().models}>{item=><option value={item.model}>{item.model}</option>}</For>
              </select></label>
              <Show when={!caps().models.length}><p class="rd-warn">没有可用的后台模型，请核对站点模型配置。</p></Show>
              <Show when={model()}>{item=><>
                <p>接收端 {item().endpoint}</p>
                <Show when={item().tariff} fallback={<label class="rd-check"><input type="checkbox" checked={a().allow_unpriced}
                  onChange={e=>update({allow_unpriced:e.currentTarget.checked})}/>价格未知，允许仅按轮数、请求数和 token 限制，使用此选项须取消金额上限</label>}>
                  {tariff=><p>每百万 token 输入 {amount(tariff().input_micros_per_million,a().currency)}，输出 {amount(tariff().output_micros_per_million,a().currency)}。价目 {tariff().version}。
                    {!tariff().bounded && '无法锁定用量上限，禁止启用。'}</p>}</Show>
              </>}</Show>
              <Show when={range()}>{value=><p class="rd-estimate">
                单次最多 {value().single} {value().currency}，每日约 0 – {value().daily} {value().currency}。
                <small>按账号额度和价目估算。实际还受剩余额度与单课题限制。</small>
              </p>}</Show>
              <Show when={priceIssue()}><p class="rd-warn">{priceIssue()}</p></Show>
              <Show when={zeroLimit(a()) || (a().projects.length>0 && a().projects.every(zeroLimit))}>
                <p class="rd-warn">当前额度为零，启用后也不会发起新请求。</p>
              </Show>
              <label class="rd-check"><input type="checkbox" checked={a().include_existing} onChange={e=>update({include_existing:e.currentTarget.checked})}/>
                允许普通分析使用授权前已登记的材料</label>
              <Show when={caps().history?.available && eligibleHistory().length>0}>
                <div class="rd-entry">
                  <label class="rd-check">
                    <input type="checkbox" checked={!!history()} onChange={e=>{
                      setHistory(e.currentTarget.checked?historyDefaults(eligibleHistory()[0],view()!):undefined);
                      setConfirm('');
                    }}/>主动回顾历史，发现新问题
                  </label>
                  <Show when={history()}>{grant=><>
                    <Show when={eligibleHistory().length>1} fallback={<h4>仅限课题　{projectName(grant())}</h4>}>
                      <label>仅回顾此课题<select value={grant().research_id} onChange={e=>{
                        const id=e.currentTarget.value;
                        setHistory(historyDefaults(eligibleHistory().find(p=>p.research_id===id)!,view()!));setConfirm('');
                      }}>
                        <For each={eligibleHistory()}>{p=><option value={p.research_id}>{projectName(p)}</option>}</For>
                      </select></label>
                    </Show>
                    <ResearchHistoryScope value={grant()} view={view()!} model={model()}
                      update={change=>{setHistory(change);setConfirm('');}}/>
                  </>}</Show>
                </div>
              </Show>
            </Show>
            <div class="rd-actions">
              <button type="submit">仅保存预览</button>
              <Show when={a().frequency!=='never'}>
                <button type="button" class="rd-primary" disabled={!caps().enabled || !model() || !!priceIssue() || !a().projects.length}
                  onClick={e=>{if(e.currentTarget.form?.reportValidity())reviewEnable();}}>核对并启用</button>
              </Show>
            </div>
            <Show when={confirm()==='enable'}><div class="rd-confirm" role="group" aria-label="确认后台请求">
              <strong>将向 {model()?.endpoint} 发起真实模型请求，可能产生费用。</strong>
              <p>使用 {a().model} 分析已选 {a().projects.length} 个课题的问题、计划与脱敏观测摘要。
                {a().include_existing?'包含既有材料。':'仅分析授权后新增的观测。'}每日最多 {a().max_requests} 次请求，{a().max_tokens} token。
                {a().window_start===a().window_end ? '全天可用' : a().window_start+' – '+a().window_end}（{a().timezone}）。
                {moneyFields.filter(([key])=>a()[key]!=null).map(([key,label])=>label+' '+amount(a()[key],a().currency)+'。')}
                {!moneyFields.some(([key])=>a()[key]!=null) && '账号未设金额限制。'}
                {view()!.paused && '启用后会取消暂停。'}</p>
              <Show when={history()}>{g=><p>同时开启「{projectName(g())}」历史回顾，范围为{sourceNames(g().sources)}。
                {g().model_sources.length?'仅发送'+sourceNames(g().model_sources)+'的必要脱敏片段。':'历史资料只在本站核对。'}</p>}</Show>
              <button type="button" class="rd-primary" onClick={()=>apply('enable')}>确认启用后台研究</button>
              <button type="button" onClick={()=>setConfirm('')}>取消</button>
            </div></Show>
          </fieldset>
        </form>
        <form class="rd-section" onSubmit={e=>{
          e.preventDefault();
          if (stale() || !canSaveReminders()) return;
          if (r().desktop || r().feishu) setConfirm('alerts');
          else saveReminders();
        }}>
          <div class="rd-line"><h3>科研动态提醒</h3><span>已保存 · {modes[reminders()!.settings.mode]}</span></div>
          <Show when={reminders()!.blocked}><p class="rd-warn">{explain(reminders()!.blocked!)}</p></Show>
          <p>只改变提醒，不改变研究频率或审批结果。静默时仍可在铃铛中查看动态。</p>
          <fieldset disabled={busy() || stale()}>
            <div class="rd-fields">
              <label>通知方式<select value={r().mode} onChange={e=>{
                const mode = e.currentTarget.value as Reminder['mode'];
                remind(mode==='silent'?{mode,desktop:false,feishu:false,daily_digest:false}:{mode});
              }}><For each={Object.entries(modes)}>{([key,label])=><option value={key}>{label}</option>}</For></select></label>
              <Show when={r().mode!=='silent'}><ZoneSelect label="通知时区" value={r().timezone} set={timezone=>remind({timezone})}/></Show>
            </div>
            <Show when={r().mode!=='silent'}>
              <p>{r().mode==='digest'?'仅在有重要变化时汇总一次。':r().mode==='smart'?'有明确处理时限或真实阻塞时主动提醒。':'重要变化与复核也可主动提醒。同一问题会合并。'}</p>
              <ProjectPicker ws={workspace()} active={projects()} selected={r().projects} update={projects=>remind({projects})}/>
              <label class="rd-check"><input type="checkbox" checked={r().desktop} onChange={e=>remind({desktop:e.currentTarget.checked})}/>
                系统弹窗（需桌面端运行且系统允许通知）</label>
              <Show when={r().desktop && props.desktop}><NotificationPermission/></Show>
              <Show when={r().desktop && !props.desktop}><small>当前浏览器不会代替桌面端显示系统弹窗。</small></Show>
              <label class="rd-check"><input type="checkbox" checked={r().feishu} disabled={!!feishuIssue() && !r().feishu}
                onChange={e=>remind({feishu:e.currentTarget.checked})}/>飞书主动推送</label>
              <small classList={{'rd-warn':r().feishu && !!feishuIssue()}}>
                {feishuIssue() || '已绑定私聊，限工作区 ' + reminders()!.feishu.workspace_id}
              </small>
              <Show when={r().desktop && r().feishu}>
                <label>每次只发到<select value={r().preferred} onChange={e=>remind({preferred:e.currentTarget.value as Reminder['preferred']})}>
                  <option value="desktop">桌面端</option><option value="feishu">飞书私聊</option></select></label>
              </Show>
              <details class="rd-options" open={digestTimes()}>
              <summary>免打扰与简报 · {r().quiet_start===r().quiet_end?'未设免打扰':r().quiet_start+' – '+r().quiet_end+' 免打扰'}</summary>
              <Show when={r().mode!=='digest'}>
                <label class="rd-check"><input type="checkbox" checked={r().daily_digest} onChange={e=>remind({daily_digest:e.currentTarget.checked})}/>每天至多一份简报</label>
                <label class="rd-check"><input type="checkbox" checked={r().urgent_exception} onChange={e=>remind({urgent_exception:e.currentTarget.checked})}/>允许一小时内到期的紧急事项突破免打扰和冷却</label>
              </Show>
              <div class="rd-fields">
                <Show when={r().daily_digest || r().mode==='digest'}><label>简报时间<input required type="time" value={r().digest_time} onInput={e=>remind({digest_time:e.currentTarget.value})}/></label></Show>
                <Show when={r().mode!=='digest'}><label>每天非紧急提醒上限<input type="number" required min="0" max="3" value={r().daily_limit} onChange={e=>remind({daily_limit:e.currentTarget.valueAsNumber})}/></label></Show>

                <label>免打扰开始<input required type="time" value={r().quiet_start} onInput={e=>remind({quiet_start:e.currentTarget.value})}/></label>
                <label>免打扰结束<input required type="time" value={r().quiet_end} onInput={e=>remind({quiet_end:e.currentTarget.value})}/></label>
              </div>
              <small>起止相同表示不设免打扰。不勾选渠道时只保留应用内动态。</small>
              <For each={eligibleDigests().filter(h=>h.workspace_id===workspace())}>{h=>
                <label class="rd-check"><input type="checkbox" checked={inDigest(h)} onChange={e=>{
                  setConfirm('');setMessage('');
                  const rest=digestSelection().filter(p=>!sameScope(p,h));
                  setDigestSelection(e.currentTarget.checked?[...rest,h]:rest);
                }}/>
                  在简报中包含「{projectName(h)}」的历史回顾数量（无标题和原文）</label>
              }</For>
              </details>
            </Show>
            <button type="submit" disabled={!canSaveReminders()}>保存科研提醒</button>
            <Show when={confirm()==='alerts'}><div class="rd-confirm" role="group" aria-label="确认推送">
              <p>将为 {r().projects.length} 个课题启用真实推送，发送至{r().feishu && (!r().desktop || r().preferred==='feishu') ? '工作区 ' + reminders()!.feishu.workspace_id + ' 的已绑定飞书私聊' : '桌面系统通知'}。不会发送历史积压。</p>
              <Show when={includedDigests().length}>
                <p>其中 {includedDigests().length} 个课题只在简报中提示历史回顾数量，不会单独弹窗。</p>
              </Show>
              <button type="button" class="rd-primary" onClick={saveReminders}>确认开启推送</button>
              <button type="button" onClick={()=>setConfirm('')}>取消</button>
            </div></Show>
          </fieldset>
          <details><summary>近期投递回执（{reminders()!.entries.length}）</summary>
            <For each={reminders()!.entries}>{row=><p>{localTime(row.updated,reminders()!.settings.timezone)} {row.channel==='feishu'?'飞书':'系统弹窗'} {row.purpose==='digest'?'简报':'提醒'} · {states[row.state]||row.state}</p>}</For>
          </details>
        </form>
      </Show>
    </Show>
  </div>;
}
