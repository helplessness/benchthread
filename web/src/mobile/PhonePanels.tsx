import { createMemo, createSignal, For, Match, onCleanup, onMount, Show, Switch, type JSX } from 'solid-js';
import { BenchThreadMark, StudioGlyph } from '../components/StudioGlyph';
import { toolDisplayLabel } from '../utils/userFacingLabels';
import { hideTargetId } from '../utils/asyncResultSummary';
import { issue, requestId, type PhoneApproval, type PhoneLink, type PhoneModels, type PhoneView } from './connection';
import type { Inbox } from './inbox';

export function Sheet(props: { title: string; back?: () => void; close: () => void; children: JSX.Element; wide?: boolean }) {
  let panel!: HTMLElement;
  onMount(() => {
    if (document.activeElement instanceof HTMLElement) document.activeElement.blur();
    panel.focus({preventScroll: true});
  });
  return <div class="pm-drawer pm-sheet" classList={{'pm-max':props.wide}}>
    <button class="pm-scrim" aria-label="收起" tabIndex={-1} onClick={props.close}/>
    <section role="dialog" aria-modal="true" aria-label={props.title} ref={panel} tabindex="-1"
      onKeyDown={e => { if (e.key === 'Escape') props.close(); }}>
      <div class="pm-bar">
        <Show when={props.back}><button class="pm-icon" aria-label="返回" onClick={() => props.back?.()}><StudioGlyph name="back"/></button></Show>
        <b>{props.title}</b><button class="pm-icon" aria-label="关闭" onClick={props.close}><StudioGlyph name="close"/></button>
      </div>
      {props.children}
    </section>
  </div>;
}

type DeleteReview = {confirmation:string; project:string; title:string; children:number; disconnect:boolean};
export function Library(props: { inbox: Inbox; view: PhoneView; busy: boolean; error: string; close: () => void;
  link: PhoneLink; deleted: (key:string) => void;
  open: (key:string) => void; create: (project:string, request:string) => void }) {
  const [query, setQuery] = createSignal('');
  const [folded, setFolded] = createSignal<Set<string>>(new Set());
  const [target, setTarget] = createSignal<{key:string; title:string}>();
  const [review, setReview] = createSignal<DeleteReview>();
  const [error, setError] = createSignal('');
  const [working, setWorking] = createSignal(false);
  const dismiss = () => { if (!working()) { setTarget(); setReview(); setError(''); } };
  async function remove() {
    const row = target(), request = review();
    if (!row || working()) return;
    setWorking(true); setError('');
    try {
      if (!request) setReview(await props.link.resource<DeleteReview>('review-delete', {key:row.key}));
      else {
        await props.link.deleteSession(row.key, request.confirmation);
        props.deleted(row.key);
        setReview(); setTarget();
        void props.inbox.refresh();
      }
    } catch (err) {
      setReview();
      setError(issue(err, '未能核实，请刷新列表查看，操作不会自动重试。'));
      void props.inbox.refresh();
    } finally { setWorking(false); }
  }
  const more = (key:string, title:string) =>
    <button class="pm-icon pm-session-more" disabled={props.busy} aria-label={title + '的更多操作'}
      onClick={() => setTarget({key,title})}><StudioGlyph name="more" size={19}/></button>;
  const needle = () => query().trim().toLowerCase();
  const rows = createMemo(() => props.inbox.groups().map(group => ({
    ...group, sessions: group.title.toLowerCase().includes(needle()) ? group.sessions :
      group.sessions.filter(item => item.title.toLowerCase().includes(needle())),
  })).filter(g => g.sessions.length || !needle()));
  function toggle(key: string) {
    const next = new Set(folded());
    if (next.has(key)) next.delete(key); else next.add(key);
    setFolded(next);
  }
  // Actions replace the list inside the drawer. Keep its filter and scroll
  // position without putting a second full-screen layer over the chat.
  const back = () => target() ? dismiss() : props.close();
  return <div class="pm-drawer" onKeyDown={event => { if (event.key === 'Escape') back(); }}>
    <button class="pm-scrim" aria-label={target() ? '收起会话操作' : '收起会话列表'} onClick={back}/>
    <aside aria-label="已授权会话" hidden={!!target()}>
      <div class="pm-source"><BenchThreadMark size={24}/>BenchThread
        <button class="pm-icon" aria-label="关闭" onClick={props.close}><StudioGlyph name="close"/></button></div>
      <Show when={props.inbox.multi()} fallback={<>
        <h3>{props.view.workspace_name || props.view.workspace}</h3>
        <div class="pm-session-line"><button class="pm-session" onClick={() => props.open('')}><StudioGlyph name="chat"/><span>{props.view.title}</span></button>
          {more(props.view.focus || '', props.view.title)}</div>
        <small>电脑仅授权了这个会话</small>
      </>}>
        <label class="pm-search"><StudioGlyph name="search" size={18}/>
          <input type="search" placeholder="搜索项目和会话" aria-label="搜索项目和会话" value={query()}
            onInput={e => setQuery(e.currentTarget.value)}/></label>
        <For each={rows()} fallback={<p class="pm-muted">{props.inbox.loading() ? '正在读取项目…' : '没有找到匹配的会话'}</p>}>{group =>
          <section class="pm-group">
            <div>
              <button type="button" onClick={() => toggle(group.key)} aria-expanded={!folded().has(group.key)}>
                <StudioGlyph name={folded().has(group.key) ? 'next' : 'down'} size={16}/>
                <span>{group.title}</span></button>
              <Show when={props.view.access !== 'view'}>
                <button class="pm-icon" aria-label={'在' + group.title + '中新建会话'} disabled={props.busy}
                  onClick={() => props.create(group.key, requestId())}><StudioGlyph name="compose" size={19}/></button>
              </Show>
            </div>
            <Show when={!folded().has(group.key) || needle()}>
              <For each={group.sessions} fallback={<small>还没有会话</small>}>{item =>
                <div class="pm-session-line"><button type="button" class="pm-session" disabled={props.busy} aria-current={item.key === props.view.focus ? 'page' : undefined}
                  onClick={() => props.open(item.key)}>
                  <span>{item.key === props.view.focus ? props.view.title : item.title}</span>
                  <Show when={item.approval || item.running}><b>{item.approval ? '待确认' : '进行中'}</b></Show>
                </button>{more(item.key, item.title)}</div>}
              </For>
            </Show>
          </section>}
        </For>
        <Show when={props.error || props.inbox.error()}><p class="pm-warning">{props.error || props.inbox.error()}</p></Show>
        <button class="pm-action pm-reload" disabled={props.inbox.loading()} onClick={props.inbox.refresh}>
          <StudioGlyph name="refresh" size={16}/>刷新列表</button>
      </Show>
    </aside>
    <Show when={target()}>{row =>
      <aside class="pm-delete" aria-label="会话操作">
        <button type="button" class="pm-action" onClick={dismiss} disabled={working()}>
          <StudioGlyph name="back" size={18}/>返回会话列表
        </button>
        <h3 aria-live="polite">{review() ? '删除这条会话？' : '会话操作'}</h3>
        <strong>{review()?.title || row().title}</strong>
        <Show when={review()} fallback={<>
          <button class="pm-line-action" disabled={working()} onClick={() => props.open(row().key)}>打开会话</button>
          <Show when={props.view.options?.delete_sessions} fallback={
            <p class="pm-muted">如需删除，请在电脑配对时勾选「允许删除会话」。</p>}>
            <button class="pm-line-action pm-destructive" disabled={working()} onClick={remove}>
              {working() ? '正在核对任务…' : '删除会话'}</button>
          </Show>
        </>}>{check => <>
          <p class="pm-muted">将同步删除电脑「{check().project}」中的这条会话{check().children ? '及 ' + check().children + ' 条子会话' : ''}，无法恢复。项目文件会保留。
            {check().disconnect ? '删除后本次配对也会结束。' : ''}</p>
          <div class="pm-confirm-row">
            <button class="pm-action" disabled={working()} onClick={dismiss}>取消</button>
            <button class="pm-primary pm-danger" disabled={working()} onClick={remove}>{working() ? '删除中…' : '确认删除'}</button>
          </div>
        </>}</Show>
        <Show when={error()}><p role="alert" class="pm-warning">{error()}</p></Show>
      </aside>}
    </Show>
  </div>;
}

export const modelName = (models?: PhoneModels) => {
  const current = models?.items.find(m => m.selected);
  if (!models) return '读取模型中…';
  if (current?.service && models.items.filter(m => m.service === current.service).length === 1) return current.service;
  return current?.title || (!models.items.length ? '电脑未配置模型' : '选择模型');
};
export const permission = (mode?:string) => mode === 'full' ? '完全访问' : mode === 'review' ? '自动审核' : '请求批准';

export function Models(props: { link:PhoneLink; view:PhoneView; models?:PhoneModels; update:(v:PhoneModels)=>void;
  error:string; close:()=>void }) {
  const [busy, setBusy] = createSignal(false);
  const [error, setError] = createSignal('');
  async function choose(key:string) {
    if (busy()) return;
    setBusy(true);
    try {
      const next = await props.link.resource<PhoneModels>('models', {key, revision:String(props.view.revision)});
      props.update(next); props.close();
    } catch (e) { setError(issue(e)); }
    finally { setBusy(false); }
  }
  return <Sheet title="当前会话的模型" close={props.close}>
    <div class="pm-sheet-body">
      <For each={props.models?.items} fallback={<p class="pm-muted">{props.error || (props.models ?
        '请先在电脑设置中添加对话模型' : '正在读取电脑的模型…')}</p>}>{item =>
        <button class="pm-option" type="button" disabled={busy() || props.view.active} aria-pressed={item.selected}
          onClick={() => item.selected ? props.close() : void choose(item.key)}>
          <StudioGlyph name="layers" size={20}/><span><b>{item.service || item.title}</b>
            <Show when={item.service && item.service !== item.title}><small>{item.title}</small></Show></span>
          <Show when={item.selected}><StudioGlyph name="check" size={20}/></Show>
        </button>}
      </For>
      <Show when={props.view.active}><p class="pm-muted">回复结束后即可切换模型。</p></Show>
      <Show when={error()}><p class="pm-warning" role="status">{error()}</p></Show>
    </div>
  </Sheet>;
}

export function toolTitle(name: string) {
  if (name === 'computer_observe') return '观察获准窗口';
  if (name === 'computer_discover') return '查找应用窗口';
  if (name === 'glob') return '查找文件';
  if (name === 'grep') return '查找文件内容';
  if (name === 'list' || name === 'ls') return '查看目录';
  const label = toolDisplayLabel(name);
  return label !== '执行任务' ? label : hideTargetId(name).replace(/^mcp_/, '').replace(/_/g, ' ');
}

function approvalFile(detail: string) {
  try {
    const args = JSON.parse(detail);
    const file = args.filePath ?? args.file_path ?? args.path;
    if (typeof file === 'string') return file;
  } catch { /* The original request remains available below. */ }
}

export function Approval(props: { request: PhoneApproval; link: PhoneLink; close: () => void }) {
  const [busy, setBusy] = createSignal(false);
  const [error, setError] = createSignal('');
  const request = () => props.request.desktop ? undefined : props.request;
  async function answer(choice:string) {
    const current = request();
    if (busy() || !current) return;
    setBusy(true);
    try { await props.link.resource('approve', {key:current.key, answer:choice}); props.close(); }
    catch (e) { setError(issue(e, '未收到审批回执，请检查当前操作')); }
    finally { setBusy(false); }
  }
  return <Sheet title="需要你的确认" close={props.close}>
    <div class="pm-sheet-body">
      <Show when={request()} fallback={<p>这项操作需要在电脑上确认。未获批准前不会执行。</p>}>{ticket =>
        <>
          <h3 class="pm-approval-title">{toolTitle(ticket().tool)}</h3>
          <Show when={approvalFile(ticket().detail)}>{name =>
            <div class="pm-approval-file"><StudioGlyph name="file" size={20}/><bdi>{name()}</bdi></div>}
          </Show>
          <details class="pm-raw" open={!approvalFile(ticket().detail)}>
            <summary>查看操作详情</summary>
            <small>{ticket().tool}</small><pre class="pm-arguments">{ticket().detail}</pre>
          </details>
          <Show when={error()}><p class="pm-warning" role="status">{error()}</p></Show>
          <div class="pm-confirm-row">
            <button class="pm-action" disabled={busy()} onClick={() => void answer('reject')}>拒绝</button>
            <button class="pm-primary" disabled={busy()} onClick={() => void answer('once')}>允许一次</button>
          </div>
          <Show when={ticket().task}>
            <button class="pm-action pm-task-grant" disabled={busy()} onClick={() => void answer('task')}>
              本轮允许此工具</button>
            <p class="pm-muted pm-grant-hint">只对当前回复生效。之后使用此工具会重新询问。</p>
          </Show>
        </>}
      </Show>
    </div>
  </Sheet>;
}

const controlNotes: Record<string, string> = {
  ready: '已开启。用消息描述操作，例如「请查看电脑上已打开的计算器」。首次操作需要在电脑上核对窗口。',
  disabled: '电脑控制已关闭。请在电脑右上角开启「电脑控制」，再从这里发消息。',
  locked: '电脑已锁屏。解锁后再操作，文字对话仍可继续。',
  permission: '请在电脑端按提示检查系统辅助功能权限。',
  mode: '当前会话不支持电脑操作。请在构建模式的会话中使用。',
  unavailable: '当前无法使用电脑操作，请在电脑上检查「电脑控制」。',
};

export function ControlInfo(props: { view: PhoneView; link: PhoneLink; close: () => void }) {
  const [note, setNote] = createSignal('');
  const [checking, setChecking] = createSignal(false);
  async function check() {
    setChecking(true);
    try {
      const {state} = await props.link.resource<{state:string}>('computer');
      setNote(controlNotes[state] || controlNotes.unavailable);
    } catch (e) { setNote(issue(e,'暂时无法读取电脑状态')); }
    finally { setChecking(false); }
  }
  onMount(() => { void check(); });
  return <Sheet title="让智能体操作电脑" close={props.close}>
    <div class="pm-sheet-body">
      <p role="status">{props.view.locked ? controlNotes.locked : checking() ? '正在检查电脑状态…' : note()}</p>
      <p class="pm-muted">{props.view.options?.screen ? '执行时可查看获准的窗口画面。' : '此设备不共享窗口画面。'}你可以随时暂停或停止。</p>
      <div class="pm-confirm-row">
        <button class="pm-action" onClick={check} disabled={checking()}>重新检查</button>
        <button class="pm-primary" onClick={props.close}>回到对话</button>
      </div>
    </div>
  </Sheet>;
}

export function Screen(props: {view:PhoneView; link:PhoneLink; close:()=>void; pause:()=>void; stop:()=>void}) {
  const [url, setUrl] = createSignal('');
  const [warning, setWarning] = createSignal('');
  let closed = false, timer = 0;
  function clear() { if (url()) URL.revokeObjectURL(url()); setUrl(''); }
  async function update() {
    if (closed) return;
    const reply = props.view.reply;
    try {
      if (document.hidden || !reply || !props.view.hasFrame || props.view.locked) { clear(); return; }
      const blob = await props.link.resource<Blob>('frame', {reply});
      if (closed || document.hidden || props.view.locked || reply !== props.view.reply || !props.view.hasFrame) return;
      clear(); setUrl(URL.createObjectURL(blob)); setWarning('');
    } catch (e) { clear(); setWarning(issue(e, '等待更新画面')); }
    finally { if (!closed) timer = window.setTimeout(update, 2400); }
  }
  onMount(() => { void update(); });
  onCleanup(() => { closed = true; clearTimeout(timer); clear(); });
  return <Sheet title={props.view.control ? '电脑操作' : '执行进度'} close={props.close} wide={!!(props.view.control && props.view.hasFrame && !props.view.locked && !props.view.waitingWindow)}>
    <div class="pm-sheet-body pm-frame">
      <Switch>
        <Match when={!props.view.reply}>本轮已结束。</Match>
        <Match when={!props.view.control}>
          <ol class="pm-tool-log">
            <For each={props.view.steps}>{(name,i) =>
              <li><span>{i()+1}</span><bdi>{toolTitle(name)}</bdi>
                <Show when={i() === (props.view.steps?.length || 0) - 1 && props.view.step}><small>{props.view.paused ? '已暂停' : '进行中'}</small></Show>
              </li>}
            </For>
          </ol>
        </Match>
        <Match when={props.view.locked}>电脑已锁屏，无法操作或查看画面。</Match>
        <Match when={props.view.waitingWindow}>请在电脑上核对申请的窗口。批准后才能继续，你也可以停止本轮。</Match>
        <Match when={!props.view.options?.screen}>本次授权不共享画面，可在会话中查看执行进度。</Match>
        <Match when={url() && props.view.hasFrame}><img src={url()} alt="智能体最近观察的已授权窗口"/></Match>
        <Match when={true}>{warning() || '等待电脑批准窗口及下一次观察'}</Match>
      </Switch>
      <Show when={props.view.reply}>
        <small>{props.view.control ? '只显示获准的窗口。' : '停止回复不会取消已提交的计算。'}暂停会在下一步操作前生效。</small>
        <div class="pm-confirm-row">
          <button class="pm-action pm-remove" onClick={props.stop}>停止本轮</button>
          <button class="pm-primary" onClick={props.pause}>{props.view.paused ? '继续操作' : '暂停'}</button>
        </div>
      </Show>
    </div>
  </Sheet>;
}
