import { createEffect, createMemo, createSignal, For, Match, on, onCleanup, onMount, Show, Switch } from 'solid-js';
import { render } from 'solid-js/web';
import { BenchThreadMark, StudioGlyph } from '../components/StudioGlyph';
import { hideTargetId } from '../utils/asyncResultSummary';
import { jobName, jobSummary, status } from './jobPresentation';
import { MobileTabs, type MobileTab } from './MobileTabs';
import { PhoneConversation } from './PhoneConversation';
import { PhoneComposer, ReceiptNotice } from './PhoneComposer';
import { createPhoneEditor } from './phoneEditor';
import { phoneMemory, type PhoneMemory } from './continuity';
import { createBrowserLayout } from './browserLayout';
import { phoneGrant, grantLabel } from './access';
import { Approval, ControlInfo, Library, Models, modelName, permission, Screen, Sheet, toolTitle } from './PhonePanels';
import { PhoneApp } from './PhoneApp';
import { PhoneFiles } from './PhoneFiles';
import { android } from './android';
import { Pairing, ForgetPhone, LocatePhone } from './Pairing';
import { complete, createInbox, type PhoneRecord } from './inbox';
import { createPhoneConnection, issue, requestId, takeInvitation, type PhoneFile, type PhoneJob, type PhoneModels, type PhoneView, type PhoneLink } from './connection';
import './phone.css';

const titles = { chat: '会话', tasks: '任务', notices: '通知', me: '我的' };
// Display hint before pairing only. The computer checks the exact issued origin.
const quickAddress = location.hostname.endsWith('.trycloudflare.com');
const reconnectHint = (link:PhoneLink) => link.appInfo()?.origin.endsWith('.trycloudflare.com')
  ? '请确认电脑已唤醒，桌面端正在运行。重启后临时网址可能需要几分钟才能生效。'
  : '正在寻找上次配对的电脑。请确认电脑已唤醒，桌面端正在运行。';
const when = (stamp?: number) => stamp ? new Date(stamp * 1000).toLocaleString('zh-CN',
  {month:'numeric', day:'numeric', hour:'2-digit', minute:'2-digit'}) : '时间待确认';

function ResultFiles(props:{task:string; source:string; open:(file:PhoneFile)=>void; link:PhoneLink}) {
  const [list,setList]=createSignal<PhoneFile[]>([]);
  const [status,setStatus]=createSignal('');
  const [loading,setLoading]=createSignal(false);
  async function load() {
    if (loading()) return;
    setLoading(true); setStatus('');
    try {
      const res=await props.link.resource<{items:PhoneFile[];missing:number}>('references',
        {task:props.task,source:props.source});
      setList(res.items);
      if (res.missing) setStatus('部分文件已移走或不可访问');
    } catch (e) { setStatus(issue(e,'请稍后重新查看文件')); }
    finally { setLoading(false); }
  }
  return <section class="pm-result-files">
    <Show when={list().length} fallback={<button class="pm-option" disabled={loading()} onClick={load}>
      <StudioGlyph name="assets" size={21}/>{loading()?'正在查找…':'查看结果来源文件'}
    </button>}>
      <h3>这次计算回传的文件</h3>
      <For each={list()}>{f=><button class="pm-option" onClick={()=>props.open(f)}>
        <StudioGlyph name="file" size={19}/><span>{f.name}</span><StudioGlyph name="next" size={18}/>
      </button>}</For>
    </Show>
    <Show when={status()}><small role="status">{status()}</small></Show>
  </section>;
}

function Phone() {
  const memory:SessionMemory=phoneMemory();
  const link = createPhoneConnection(takeInvitation(location, history),memory.load);
  createEffect(() => { if (!link.view()) { memory.reset(); memory.target=undefined; } });
  onMount(()=>{
    const save=()=>{ if (document.hidden) void memory.flush(); };
    document.addEventListener('visibilitychange',save);
    onCleanup(()=>document.removeEventListener('visibilitychange',save));
  });
  return <Show when={link.view()} fallback={
    <main class="pm-connect">
      <div class="pm-brand"><BenchThreadMark size={26}/>BenchThread</div>
      <section>
        <Show when={link.phase()!=='scan'}><div class="pm-join-mark"><StudioGlyph name="computer" size={36}/><i/><i/><i/><StudioGlyph name="phone" size={32}/></div></Show>
        <Switch>
          <Match when={link.phase() === 'scan'}><Pairing link={link}/></Match>
          <Match when={link.phase() === 'checking'}><h1>正在连接电脑…</h1></Match>
          <Match when={link.phase() === 'invite'}>
            <h1>连接这台电脑</h1>
            <p>{quickAddress || link.appInfo()?.origin.endsWith('.trycloudflare.com') ? '连接经 Cloudflare 转发。请在电脑上确认本次访问。'
              : '在电脑上确认后，按授权访问原会话和任务。'}</p>
            <div class="pm-origin">{link.appInfo()?.origin.replace('https://','') || location.host}</div>
            <Show when={/MicroMessenger|Weibo|DingTalk|FBAN|Instagram/i.test(navigator.userAgent)}>
              <p>建议用手机系统相机重新扫码，在常用浏览器中保持连接。</p>
            </Show>
            <button class="pm-primary" disabled={link.busy()} onClick={link.pair}>
              {link.busy() ? '正在请求…' : '请求连接'}</button>
            <Show when={android}><button class="pm-other" disabled={link.busy()} onClick={link.forget}>重新扫码</button></Show>
          </Match>
          <Match when={link.phase() === 'waiting'}>
            <h1>请在电脑上确认</h1><p>核对两端的六位数字和权限，一致后在电脑上允许连接。</p>
            <div class="pm-check" aria-label={'核对码 ' + link.code()}>{link.code()}</div>
            <small>{phoneGrant(link.grant())} · {grantLabel(link.options())}</small>
            <Show when={android}><button class="pm-other" onClick={link.forget}>取消连接</button></Show>
          </Match>
          <Match when={link.phase() === 'offline'}>
            <h1>正在重新连接</h1><p>{link.message() || (android ? reconnectHint(link)
              : quickAddress ? '请检查手机网络，确认电脑仍在运行。若重新开启了远程访问，请扫描新二维码。'
              : '请确认电脑已唤醒，手机和电脑在同一网络。')}</p>
            <button class="pm-primary" onClick={link.reconnect}>立即重试</button>
            <Show when={android}><LocatePhone link={link}/><ForgetPhone link={link}/></Show>
          </Match>
          <Match when={link.phase() === 'denied' || link.phase() === 'closed'}>
            <h1>连接电脑</h1><p role="status">{link.message()}</p>
            <Show when={android && !link.busy()}>
              <Show when={link.appInfo()?.known} fallback={<button class="pm-primary" onClick={link.forget}>重新扫码</button>}>
                <ForgetPhone link={link}/>
              </Show>
            </Show>
            <Show when={link.phase() === 'closed' && !link.busy()}>
              <button class="pm-primary" onClick={link.reconnect}>在这里重新连接</button>
            </Show>
          </Match>
        </Switch>
      </section>
      <small>只连接你认识并信任的电脑</small>
    </main>
  }>{view => <Show when={view().focus || view().device} keyed>
    {(_focus: string) => <PhoneWorkspace view={view()} link={link} memory={memory}/>}
  </Show>}</Show>;
}

interface SessionMemory extends PhoneMemory {
  target?: { focus: string; tab: MobileTab; job?: string; approval?: boolean };
}
type Panel = '' | 'drawer' | 'models' | 'files' | 'approval' | 'screen' | 'control' | 'cancel' | 'remove' | 'app';
function PhoneWorkspace(props: { view:PhoneView; link:PhoneLink; memory:SessionMemory }) {
  const link = props.link;
  const here = () => props.view.focus || props.view.session;
  const quick = () => props.view.channel === 'quick';
  const workspace = () => props.view.workspace_name || props.view.workspace;
  const target = props.memory.target?.focus === here() ? props.memory.target : undefined;
  const [tab, setTab] = createSignal<MobileTab>(target?.tab || 'chat');
  const [detail, setDetail] = createSignal(target?.job || '');
  props.memory.target = undefined;
  const [panel, setPanel] = createSignal<Panel>(target?.approval && props.view.approval ? 'approval' : '');
  const [filter, setFilter] = createSignal('全部');
  const [copied, setCopied] = createSignal('');
  const [busy, setBusy] = createSignal(false);
  const [notice, setNotice] = createSignal('');
  const [models, setModels] = createSignal<PhoneModels>();
  const [modelError, setModelError] = createSignal('');
  const [file, setFile] = createSignal<PhoneFile>();
  const online = () => link.phase() === 'connected';
  const agent = () => props.view.access === 'agent';
  const needsModel = () => !props.view.official && agent() && !!models() && !models()!.items.some(row=>row.selected);
  const writable = () => agent() || props.view.access === 'chat' || props.view.access === 'continue';
  const layout = createBrowserLayout(true);
  const chat = () => online() && tab() === 'chat' && !detail();
  const editor = createPhoneEditor(link, () => props.view, () => navigate('chat'), props.memory.drafts,props.memory.change);
  const inbox = createInbox(link, () => props.view, props.memory.seen,()=>void props.memory.flush());
  const [search,setSearch] = createSignal('');
  createEffect(on([props.memory.alerts,inbox.count],([allowed,count],previous)=>{
    if (android && allowed && previous && previous[1]!==count) void android.alert({count}).catch(()=>{});
  }));
  const jobs = createMemo(() => {
    if (tab() === 'notices') return inbox.notices();
    const needle=search().trim().toLowerCase();
    return inbox.records().filter(r => r.job && (filter() === '全部' ||
      (filter() === '已结束' ? complete(r.job) : !complete(r.job))) &&
      (!needle || [jobName(r.job),r.job.identifier,r.job.server,r.job.tool,r.workspace,r.session,r.job.summary,status(r.job)].join(' ').toLowerCase().includes(needle)));
  });
  const selected = () => props.view.tasks.find(t => t.identifier === detail());
  const currentProject = () => inbox.groups().find(g => g.sessions.some(s => s.key === here()));
  const activity = () => props.view.steps || [];
  const activeJob = () => props.view.tasks.find(j => !complete(j) && !j.sync_pending);
  const taskLabel = () => {
    const step = props.view.step;
    if (!step) return '智能体正在处理';
    return toolTitle(step);
  };
  const [actionAlert, setAlert] = createSignal('');
  let closed = false;
  async function readModels() {
    if (!agent() || !online() || !props.view.session || props.view.official) return;
    try {
      const value = await link.resource<PhoneModels>('models');
      if (!closed) { setModels(value); setModelError(''); }
    } catch (e) { if (!closed) setModelError(issue(e, '未能读取电脑的模型')); }
  }
  createEffect(on([online, () => props.view.official?.choice], ([ready, choice]) => {
    if (choice) { setModels(undefined); setModelError(''); }
    else if (ready) void readModels();
  }));
  createEffect(on(() => props.view.approval, request => { if (!request && panel() === 'approval') back(); }));
  function show(next: Panel) {
    if (!panel()) history.pushState({phonePanel:true}, '', '/');
    setPanel(next); setNotice(''); setAlert('');
    if (next === 'drawer') void inbox.refresh();
    if (next === 'models') void readModels();
  }
  function back() {
    if (panel()) {
      if (history.state?.phonePanel) history.back(); else setPanel('');
    } else if (detail()) {
      if (history.state?.phoneJob) history.back(); else setDetail('');
    }
  }
  function navigate(next: MobileTab) {
    if (panel() || detail()) {
      setPanel(''); setDetail('');
      history.replaceState(next === 'chat' ? null : {phoneTab:true}, '', '/');
    } else if (next !== 'chat' && !history.state?.phoneTab) history.pushState({phoneTab:true}, '', '/');
    else if (next === 'chat' && history.state?.phoneTab) history.back();
    setTab(next); setCopied(''); setNotice(''); setAlert('');
    if (next === 'tasks' || next === 'notices') void inbox.refresh();
    if (next === 'me') void readModels();
  }
  onMount(() => {
    const pop = () => {
      if (panel()) setPanel('');
      else if (detail()) setDetail('');
      else if (!history.state?.phoneTab) setTab('chat');
    };
    window.addEventListener('popstate', pop);
    const notices=()=>navigate('notices');
    window.addEventListener('btNotices',notices);
    onCleanup(()=>window.removeEventListener('btNotices',notices));
    onCleanup(() => { closed = true; window.removeEventListener('popstate', pop); });
  });
  async function change(target: {key:string}|{project:string;request:string}, row?: PhoneRecord) {
    if (busy()) return;
    if ('key' in target && (!target.key || target.key === here())) { navigate('chat'); return; }
    setBusy(true); setNotice('');
    props.memory.target = row ? {focus:row.focus, tab:tab(), job:row.job?.identifier, approval:row.approval} : undefined;
    try {
      if (row) history.pushState(row.approval ? {phonePanel:true} : {phoneJob:true}, '', '/');
      else history.replaceState(null, '', '/');
      await link.select(target);
      if (row) inbox.read([row]);
    } catch (e) {
      if (!closed) {
        if (row) history.back();
        props.memory.target = undefined;
        setNotice(issue(e, '连接中断，请在会话列表核对'));
      }
    } finally { if (!closed) setBusy(false); }
  }
  function files(item?: PhoneFile) { setFile(item); show('files'); }
  function openTask(id: string) {
    inbox.read(inbox.notices().filter(row => row.focus === here() && row.job?.identifier === id));
    if (!detail()) history.pushState({phoneJob:true}, '', '/');
    setDetail(id); setNotice(''); setAlert('');
  }
  function visit(row: PhoneRecord) {
    if (row.focus !== here()) void change({key:row.focus}, row);
    else if (row.approval) show('approval');
    else if (row.job) openTask(row.job.identifier);
  }
  async function pause() {
    if (busy() || !props.view.reply) return;
    setBusy(true); setNotice('');
    try { await link.resource(props.view.paused ? 'resume' : 'pause', { reply:props.view.reply }); }
    catch (e) { editor.say(issue(e)); }
    finally { setBusy(false); }
  }
  async function cancelJob(job: PhoneJob) {
    if (!job.cancel || busy()) return;
    setBusy(true);
    try {
      const receipt = await link.resource<{status:string}>('cancel', {task:job.identifier,version:job.cancel});
      setAlert(receipt.status === 'cancelled' ? '已取消计算' : '已请求取消，等待电脑核实');
      back();
    } catch (e) { setAlert(issue(e, '请刷新核对原任务，不会重复取消')); back(); }
    finally { setBusy(false); }
  }
  async function copy() {
    try { await navigator.clipboard.writeText(location.origin + '/'); setCopied('已复制复访地址'); }
    catch { setCopied('请长按上方地址复制'); }
  }
  const markRead = () => inbox.read(inbox.notices());
  return <main class="pm-shell">
    <div class="pm-active" classList={{'pm-covered': !online()}}>
      <header class="pm-header">
        <Show when={detail()} fallback={<button class="pm-icon" aria-label="会话列表" onClick={() => show('drawer')}>
          <StudioGlyph name="menu" size={23}/></button>}>
          <button class="pm-icon" aria-label="返回列表" onClick={back}><StudioGlyph name="back" size={22}/></button>
        </Show>
        <button class="pm-title" onClick={() => navigate('me')}>
          <b>{detail() ? '任务详情' : tab() === 'chat' ? props.view.title : titles[tab()]}</b>
          <small><i classList={{'pm-locked':props.view.locked}}/>{props.view.locked ? '电脑已锁屏' : '我的电脑'} · {quick() ? '远程 · ' : ''}{workspace()}</small>
        </button>
        <Show when={!detail()}>
          <Switch>
            <Match when={tab() === 'notices' && inbox.notices().some(r=>!r.approval && inbox.unread(r))}>
              <button class="pm-action" onClick={markRead}>全部已读</button>
            </Match>
            <Match when={!writable()}><span class="pm-read">只读</span></Match>
            <Match when={tab() === 'chat' && currentProject()}>{group =>
              <button class="pm-icon" aria-label="新建会话" disabled={busy()} onClick={() => void change({project:group().key, request:requestId()})}>
                <StudioGlyph name="compose" size={21}/></button>}
            </Match>
          </Switch>
        </Show>
      </header>
      <Show when={!panel() && notice()}><div class="pm-inline-error" role="alert">{notice()}</div></Show>
      <Show when={props.view.session} fallback={
        <Show when={chat()}><section class="pm-scroller pm-no-session">
          <StudioGlyph name="chat" size={32}/><h2>还没有打开会话</h2>
          <button class="pm-primary" onClick={() => show('drawer')}>选择或新建会话</button>
        </section></Show>}>
        <PhoneConversation view={props.view} visible={chat()} history={link.history} openTask={openTask}
          link={link} openFile={files} sent={editor.sent()}/>
      </Show>
      <Show when={chat() && agent()}>
        <Switch>
          <Match when={props.view.approval}>
            <button class="pm-prompt" onClick={() => show('approval')}>
              <StudioGlyph name="review" size={21}/><span>{props.view.approval?.desktop ? '需要在电脑上确认' : '有一项操作等你确认'}</span>
              <StudioGlyph name="next" size={18}/>
            </button>
          </Match>
          <Match when={props.view.reply && props.view.steps && (props.view.paused || props.view.control || activity().length)}>
            <div class="pm-progress">
              <button onClick={() => show('screen')}>
                <StudioGlyph name={props.view.control ? 'computer' : 'layers'} size={18}/>
                <span>{props.view.waitingWindow ? '需要在电脑上批准窗口' :
                  (props.view.paused ? '已暂停' : props.view.control ? '电脑操作' : taskLabel()) +
                  (activity().length ? ' · ' + activity().length + ' 步' : '')}</span>
                <StudioGlyph name="next" size={15}/>
              </button>
              <button class="pm-action" disabled={busy()} onClick={pause}>{props.view.paused ? '继续' : '暂停'}</button>
            </div>
          </Match>
          <Match when={activeJob()}>{job =>
            <button class="pm-prompt pm-tracking" onClick={() => openTask(job().identifier)}>
              <StudioGlyph name="jobs" size={19}/><span>{jobName(job())}</span>{status(job())}<StudioGlyph name="next" size={16}/>
            </button>}
          </Match>
        </Switch>
      </Show>
      <Show when={writable() && props.view.session}>
        <PhoneComposer editor={editor} view={props.view} visible={chat()} keyboard={layout.keyboard()} fileMenu={files}
          models={() => show('models')} model={modelName(models())} mode={models() ? permission(models()?.mode) : ''}
          missingModel={needsModel()}/>
      </Show>
      <Show when={detail()}>
        <section class="pm-scroller pm-info">
          <Show when={selected()} fallback={<p class="pm-empty">这条任务当前不可用。</p>}>{task => <>
            <h2>{jobName(task(),props.view.title)}</h2><span class="pm-status" data-state={task().status}>{status(task())}</span>
            <dl><dt>任务编号</dt><dd>{task().identifier}</dd>
              <dt>更新于</dt><dd>{when(task().updated_at)}</dd>
              <Show when={jobName(task(),props.view.title) !== props.view.title}
                fallback={<><dt>计算工具</dt><dd>{jobName(task())}</dd></>}>
                <dt>所属会话</dt><dd>{props.view.title}</dd>
              </Show>
              <Show when={task().server && !/^plugin-[0-9a-f]{32}$/i.test(task().server!)}><dt>工具服务</dt><dd>{hideTargetId(task().server!)}</dd></Show></dl>
            <Show when={writable()}><ReceiptNotice editor={editor} task={task().identifier}/></Show>
            <Show when={task().summary}>{summary => <div class="pm-task-summary">
              <h3>计算结果</h3>{jobSummary(summary())}
              <Show when={summary() !== jobSummary(summary())}>
                <details class="pm-raw"><summary>查看原始摘要</summary><pre class="pm-arguments">{hideTargetId(summary())}</pre></details>
              </Show>
            </div>}</Show>
            <Show when={task().source} keyed>{source =>
              <ResultFiles task={task().identifier} source={source} open={files} link={link}/>
            }</Show>
            <Show when={task().app}><button type="button" class="pm-option" onClick={() => show('app')}>
              <StudioGlyph name="mcp" size={21}/><span><b>打开交互结果</b><small>仅查看这次计算</small></span>
              <StudioGlyph name="next" size={18}/>
            </button></Show>
            <Switch>
              <Match when={task().continuation_status === 'continued'}>
                <p>已在原会话中继续处理。</p>
                <button type="button" class="pm-action" onClick={() => navigate('chat')}>查看会话</button>
              </Match>
              <Match when={task().version && needsModel() && !props.view.active}>
                <p>{models()?.items.length ? '选择电脑上的模型，即可继续处理。'
                  : '在电脑的「设置 → 订阅与模型」选择对话模型后，即可继续处理。'}</p>
                <button type="button" class="pm-action" onClick={() => show('models')}>
                  {models()?.items.length ? '选择模型' : '重新检查模型'}</button>
              </Match>
              <Match when={(props.view.access === 'continue' || agent()) && task().version}>
                <p>{props.view.active ? '正在回复，结束后可以继续处理。' : '回到原会话，让智能体接着分析这次结果。'}</p>
                <Show when={task().version} keyed>{version =>
                  <button type="button" class="pm-primary" disabled={editor.blocked() || props.view.active}
                    onClick={() => void editor.send('continue', version, task().identifier)}>继续处理</button>}
                </Show>
              </Match>
              <Match when={task().sync_pending || task().status === 'unknown'}><p>结果还在核实，暂时不能继续处理。</p></Match>
              <Match when={!complete(task())}>
                <p>离开本页或停止文字回复，不会中断已提交的计算。</p>
                <Show when={task().cancel}>
                  <button type="button" disabled={busy() || !!actionAlert()} class="pm-action pm-remove" onClick={() => show('cancel')}>取消计算</button>
                </Show>
              </Match>
              <Match when={task().status === 'failed' || task().status === 'blocked'}>
                <p>这次计算没有完成。请回到原会话核对原因，再决定是否重试。</p>
                <button type="button" class="pm-action" onClick={() => navigate('chat')}>查看会话</button>
              </Match>
              <Match when={task().status === 'cancelled'}><p>计算已停止。原会话和其他任务不受影响。</p></Match>
              <Match when={!task().summary}><p>请在电脑上查看原任务和完整结果。</p></Match>
            </Switch>
            <Show when={actionAlert()}><p role="status">{actionAlert()}</p></Show>
          </>}</Show>
        </section>
      </Show>
      <Show when={!detail() && (tab() === 'tasks' || tab() === 'notices')}>
        <section class="pm-scroller">
          <Show when={tab() === 'tasks'}>
            <Show when={inbox.records().length || search()}>
              <label class="pm-search pm-job-search"><StudioGlyph name="search" size={18}/>
                <input type="search" aria-label="搜索任务" placeholder="搜索任务、编号或项目" value={search()}
                  onInput={e=>setSearch(e.currentTarget.value)}/></label>
            </Show>
            <div class="pm-filter" aria-label="筛选任务">
              <For each={['全部', '进行中', '已结束']}>{name =>
                <button aria-pressed={filter() === name} onClick={() => setFilter(name)}>{name}</button>}
              </For>
            </div>
          </Show>
          <Show when={inbox.incomplete() || inbox.error()}><p class="pm-muted">部分状态还在核实，请稍后再看。</p></Show>
          <For each={jobs()} fallback={<p class="pm-empty">{inbox.loading() ? '正在查看电脑上的任务…' :
            tab() === 'notices' ? '暂时没有新通知' : '暂无符合条件的任务'}</p>}>{row =>
            <button class="pm-job" disabled={busy()} onClick={() => visit(row)}>
              <span><b><Show when={tab() === 'notices' && inbox.unread(row)}><i class="pm-dot"/></Show>
                {row.approval ? '需要你的确认' : jobName(row.job!,row.session)}</b>
                <Show when={row.job?.summary}>{summary => <small class="pm-job-result">{jobSummary(summary())}</small>}</Show>
                <small>{when(row.time)}{inbox.multi() ? ' · ' + row.workspace + ' · ' +
                  (row.job && jobName(row.job,row.session) === row.session ? jobName(row.job) : row.session) : ''}</small></span>
              <span class="pm-status" data-state={row.approval ? 'approval' : row.job?.status}>
                {row.approval ? '待审批' : status(row.job!)}</span>
              <StudioGlyph name="next" size={17}/>
            </button>}
          </For>
        </section>
      </Show>
      <Show when={!detail() && tab() === 'me'}>
        <section class="pm-scroller pm-info">
          <div class="pm-source"><StudioGlyph name="computer" size={23}/><h2>我的电脑</h2>
            <span>{props.view.locked ? '电脑已锁屏' : quick() ? '远程已连接' : '局域网在线'}</span></div>
          <dl><dt>当前项目</dt><dd>{workspace()}</dd>
            <dt>会话</dt><dd>{props.view.title}</dd>
            <dt>访问范围</dt><dd>{grantLabel(props.view.options)}</dd>
            <dt>操作权限</dt><dd>{phoneGrant(props.view.access)}</dd>
            <Show when={agent()}>
              <dt>当前模型</dt><dd><Show when={props.view.official} fallback={
                <button class="pm-action" onClick={() => show('models')}>{modelName(models())}</button>
              }>{item => item().name}</Show></dd>
              <dt>工具权限</dt><dd>{models() ? permission(models()?.mode) : '沿用电脑设置'}</dd>
            </Show>
            <dt>进行中任务</dt><dd>{inbox.records().filter(r => r.job && !complete(r.job)).length}</dd>
            <dt>防止自动休眠</dt><dd>{props.view.keepAwake ? '已开启' : '可在电脑端开启'}</dd>
            <dt>配对有效期</dt><dd>{quick() && !props.view.remembered ? '通道关闭前，最晚至 ' : '至 '}{new Date(props.view.expires * 1000).toLocaleDateString('zh-CN')}</dd></dl>
          <Show when={!android} fallback={
            <p>{!props.view.remembered ? '本次为临时授权，退出 App 后需重新扫码。'
              : link.appInfo()?.directory || !link.appInfo()?.origin.endsWith('.trycloudflare.com')
                ? '已记住电脑。再次打开 App 将自动连接并恢复上次会话。'
                : '已记住电脑。临时网址变更后，请在同一 Wi-Fi 下自动发现电脑。'}</p>}>
          <p>{quickAddress ? '当前通过 Cloudflare 连接。保留本浏览器会话，可用下面的地址回来。电脑休眠时暂停连接，重开通道后请重新扫码。'
            : '用这台手机的同一浏览器打开收藏地址即可回来。电脑休眠时暂停连接。'}</p>
          <div class="pm-save">
            <span>{location.origin}/</span>
            <button class="pm-action" onClick={copy}>复制地址</button>
          </div>
          <Show when={copied()}><small role="status">{copied()}</small></Show>
          </Show>
          <Show when={!android || props.view.remembered}>
            <label class="pm-option pm-setting">在手机上保留草稿和已读状态
              <input type="checkbox" checked={props.memory.enabled()} onChange={e=>void props.memory.enable(e.currentTarget.checked)}/></label>
            <small>加密保存草稿和附件引用，保留 7 天。不会自动发送。</small>
          </Show>
          <Show when={android && props.memory.enabled()}>
            <label class="pm-option pm-setting">任务和审批通知<input type="checkbox" checked={props.memory.alerts()}
              onChange={e=>void props.memory.notify(e.currentTarget.checked)}/></label>
            <small>仅在 App 连接时提醒，不显示会话内容。</small>
          </Show>
          <Show when={props.memory.error()}><p role="status" class="pm-warning">{props.memory.error()}</p></Show>
          <button class="pm-action pm-remove" onClick={() => show('remove')}>断开并移除这台手机</button>
        </section>
      </Show>
      <Show when={!layout.keyboard()}><MobileTabs current={tab()} select={navigate} notices={inbox.count()}/></Show>
      <Switch>
        <Match when={panel() === 'drawer'}>
          <Library inbox={inbox} view={props.view} busy={busy()} error={notice()} close={back} link={link}
            deleted={key => { props.memory.drop(props.view.device,key); }}
            open={key => void change({key})} create={(project,request) => void change({project,request})}/>
        </Match>
        <Match when={panel() === 'models'}>
          <Models link={link} view={props.view} models={models()} update={setModels} error={modelError()} close={back}/>
        </Match>
        <Match when={panel() === 'approval' && props.view.approval ?
            (props.view.approval.desktop ? 'desktop' : props.view.approval.key) : ''} keyed>
          {(_key:string) => <Approval link={link} request={props.view.approval!} close={back}/>}
        </Match>
        <Match when={panel() === 'files'}>
          <PhoneFiles link={link} editor={editor} initial={file()} active={props.view.active} close={back}
            computer={props.view.options?.computer} showComputer={() => show(props.view.control ? 'screen' : 'control')}/>
        </Match>
        <Match when={panel() === 'screen' && online()}>
          <Screen link={link} view={props.view} close={back} pause={pause}
            stop={() => { if (props.view.reply) void editor.send('stop', props.view.reply); back(); }}/>
        </Match>
        <Match when={panel() === 'control'}>
          <ControlInfo link={link} view={props.view} close={back}/>
        </Match>
        <Match when={panel() === 'app' && online() && selected()?.app} keyed>{(app:string) =>
          <PhoneApp link={link} task={detail()} app={app} close={back}/>}
        </Match>
        <Match when={panel() === 'remove'}>
          <Sheet title="移除这台手机？" close={back}>
            <div class="pm-sheet-body">
              <p>下次连接需要在电脑上重新扫码。已提交的任务仍在电脑上运行。</p>
              <div class="pm-confirm-row">
                <button class="pm-action" onClick={back}>取消</button>
                <button class="pm-primary pm-danger" onClick={link.logout}>确认移除</button>
              </div>
            </div>
          </Sheet>
        </Match>
        <Match when={panel() === 'cancel'}>
          <Sheet title="取消这次计算？" close={back}>
            <div class="pm-sheet-body">
              <Show when={selected()?.cancel} fallback={<p>任务状态已变化，请返回查看。</p>}>
                <p>{jobName(selected()!)} · {detail()}</p><p class="pm-muted">将请求计算服务停止这项任务。聊天和其他任务不受影响。</p>
                <div class="pm-confirm-row">
                  <button class="pm-action" onClick={back}>保留任务</button>
                  <button class="pm-primary pm-danger" disabled={busy()} onClick={() => void cancelJob(selected()!)}>确认取消计算</button>
                </div>
              </Show>
            </div>
          </Sheet>
        </Match>
      </Switch>
    </div>
    <Show when={!online()}>
      <div class="pm-offline" role="status"><StudioGlyph name="refresh" size={28}/>
        <h2>正在重新连接</h2><p>{link.message() || (android ? reconnectHint(link) : quick() ? '网络恢复后会回到原位置。如果电脑已重开远程访问，请扫描新二维码。'
          : '电脑可能正在休眠。连接恢复后会回到原位置。')}</p>
        <p>{android ? '草稿和附件还在，恢复后不会自动发送。' : '此页保留着草稿和已选附件，请不要刷新。'}</p>
        <button class="pm-primary" onClick={link.reconnect}>立即重试</button>
        <Show when={android}><LocatePhone link={link}/><ForgetPhone link={link}/></Show>
      </div>
    </Show>
  </main>;
}

render(Phone, document.getElementById('root')!);
