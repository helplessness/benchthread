import { For, Show, createMemo, createSignal, on, createEffect, onMount, onCleanup } from 'solid-js';
import { StudioGlyph } from '../components/StudioGlyph';
import type { StudioShellProps } from '../components/studioControls';
import type { StudioPage } from '../utils/studioLayout';
import type { WorkbenchSubmission } from '../api/compute';
import { StationJobs } from '../components/ComputeWorkspace';
import SiteFiles from '../components/SiteFiles';
import { desktop } from './bridge';
import RemoteConversation from './RemoteConversation';
import { host, manage, request, target, title, where, type View, type Workbench } from './workbench';
import './Workspaces.css';

type Props = { hub: Workbench };
const status = { online: '', offline: '离线', reauth: '待登录', review: '待核对', authorizing: '授权中', checking: '连接中' };
const label = (v: View) => [where(v.site), host(v.site), v.site.subject.email, v.site.subject.tenant, v.project.name].join(' · ');

export function Locations(props: Props & { search: () => void; searching: boolean }) {
  const h = props.hub;
  const connected = () => h.groups().length > 0;
  return <div class="wb-locations" aria-label="工作区位置">
    <div class="wb-location-head">
      <button type="button" aria-pressed={!h.active()} class="wb-place" onClick={h.local}>
        <StudioGlyph name="computer" size={15}/>这台电脑
      </button>
      <Show when={connected() && !h.active()}>
        <button type="button" class="wb-icon" title="搜索所有工作区的会话" aria-label="查找会话" aria-pressed={props.searching}
          onClick={props.search}><StudioGlyph name="search" size={15}/></button>
      </Show>
      <button class="wb-icon" title="添加或管理服务器" aria-label="管理服务器" onClick={manage}>
        <Show when={connected()} fallback={<><StudioGlyph name="new" size={14}/>连接服务器</>}>
          <StudioGlyph name="more" size={15}/>
        </Show>
      </button>
    </div>
    <div class="wb-stations tcode-scrollbar">
      <For each={h.groups()}>{g => {
        const s = g.site;
        const count = () => g.data?.projects.flatMap(p => p.sessions).filter(i => i.running).length;
        return <button type="button" class="wb-place" aria-pressed={h.active() === s.id}
            title={[s.origin, s.subject?.email, s.subject?.tenant, g.error].filter(Boolean).join(' · ')}
            onClick={() => void h.open(s.id)}>
          <StudioGlyph name="cloud" size={15}/>
          <span class="wb-label">
            <span><Show when={!s.official}>自建 · </Show><bdi>{where(s)}</bdi></span>
            <small><bdi>{host(s)}</bdi></small>
          </span>
          <small>{h.navigating() === s.id ? '打开中' : status[s.status] || (g.error ? '重试' : count() ? count() + ' 运行' : '')}</small>
        </button>;
      }}</For>
    </div>
    <Show when={h.note() && !h.active()}><p class="wb-warning" role="alert">{h.note()}</p></Show>
  </div>;
}

export function RemoteTitle(props: Props & { localStatus: string }) {
  const h = props.hub;
  const waiting = () => ['待确认', '等待回答'].includes(props.localStatus);
  const activity = () => waiting() ? '待确认' : ['运行中', '异步运行'].includes(props.localStatus) ? '运行中' : '';
  return <div class="wb-title">
    <Show when={h.selected()}>{g => <>
      <button type="button" class="wb-destination" onClick={manage} title={h.view() ? label(h.view()!) : g().site.origin}>
        <StudioGlyph name="cloud" size={16}/>
        <span><Show when={!g().site.official}>自建 · </Show><bdi>{where(g().site)}</bdi></span>

      </button>
      <Show when={h.view()}>{v => <>
        <span class="wb-crumb"><bdi>{v().project.name}</bdi> / <bdi>{title(v().detail)}</bdi></span>
        <span class="wb-fill"/>
        <Show when={h.panel() !== 'chat'}>
          <button type="button" class="wb-link" aria-label="返回本站会话" onClick={() => h.setPanel('chat')}>
            <StudioGlyph name="chat" size={15}/>返回会话
          </button>
        </Show>
      </>}</Show>
    </>}</Show>
    <button type="button" class="wb-link" aria-label="返回本机" aria-describedby="wb-local-status"
      data-waiting={waiting() || undefined} onClick={h.local}>
      <StudioGlyph name="computer" size={15}/>本机<span id="wb-local-status" role="status">{activity()}</span>
    </button>
  </div>;
}

type Panel = ReturnType<Workbench['panel']>;
const pages: Record<Panel, StudioPage> = {
  chat: 'console', files: 'assets', jobs: 'jobs', mcp: 'mcp', research: 'research',
  library: 'library', 'evidence-library': 'evidence-library', wiki: 'wiki',
};

export function remoteNavigation(h: Workbench, close: () => void): NonNullable<StudioShellProps['remotePages']> {
  function unavailable(page: StudioPage) {
    if (!h.view()) return '请先打开本站会话';
    if (h.navigating()) return '正在切换会话';
    if (page === 'assets' && !h.selected()?.data?.files) return '本站未提供文件服务或暂无权限';
    if ((page === 'jobs' || page === 'mcp') && !h.selected()?.data?.compute) return '本站未提供计算服务或暂无权限';
    return Object.values(pages).includes(page) ? '' : '当前远程会话暂不支持此功能';
  }
  return {
    current: () => pages[h.panel()],
    unavailable,
    open(page) {
      if (unavailable(page)) return;
      const panel = (Object.keys(pages) as Panel[]).find(p => pages[p] === page);
      if (panel) { h.setPanel(panel); close(); }
    },
  };
}

function Search(props: Props & { shell: StudioShellProps; close: () => void }) {
  const h = props.hub;
  const [query, setQuery] = createSignal('');
  let input!: HTMLInputElement;
  onMount(() => queueMicrotask(() => input?.focus()));
  const matches = (value: string) => value.toLocaleLowerCase().includes(query().trim().toLocaleLowerCase());
  return <div class="wb-tree" role="search" onKeyDown={e => { if (e.key === 'Escape') props.close(); }}>
    <div class="wb-row">
      <input ref={input} type="search" aria-label="会话标题" placeholder="在已连接的会话中查找" maxlength={160}
        value={query()} onInput={e => setQuery(e.currentTarget.value)}/>
      <button class="wb-icon" type="button" aria-label="关闭查找" onClick={props.close}><StudioGlyph name="close" size={14}/></button>
    </div>
    <div class="wb-tree-list tcode-scrollbar">
      <h3>这台电脑</h3>
      <For each={props.shell.localSessions?.filter(s => matches(s.workspace + ' ' + s.title))} fallback={<small>没有匹配的会话</small>}>{s =>
        <button class="wb-session" onClick={() => { props.close(); h.local(); props.shell.onOpenLocalSession?.(s.id); }}>
          <bdi>{s.workspace} / {s.title}</bdi>
        </button>
      }</For>
      <For each={h.groups().filter(g => g.data)}>{g => <>
        <h3><bdi>{where(g.site)} · {host(g.site)}</bdi></h3>
        <For each={g.data!.projects.flatMap(p => p.sessions.map(s => ({ s, name: p.name })))
          .filter(item => matches(item.name + ' ' + title(item.s)))} fallback={<small>没有匹配的会话</small>}>
          {item => <button class="wb-session" onClick={() => { props.close(); void h.open(g.site.id, item.s); }}>
            <bdi>{item.name} / {title(item.s)}</bdi>
          </button>}
        </For>
      </>}</For>
    </div>
  </div>;
}

export function RemoteTree(props: Props & {
  shell: StudioShellProps; searching: boolean; close: () => void; adding: boolean; add: (open: boolean) => void;
}) {
  const h = props.hub;
  const [name, setName] = createSignal('');
  const data = () => h.selected()?.data;
  createEffect(on(h.active, () => setName('')));
  return <Show when={!props.searching} fallback={<Search {...props}/>}>
    <Show when={data()}>
      <div class="wb-tree">
        <div class="wb-row">
          <h3>本站项目</h3><span class="wb-fill"/>
          <button type="button" class="wb-icon" aria-label="刷新本站会话" title="刷新" disabled={h.selected()?.loading}
            onClick={() => void h.refresh(h.active())}><StudioGlyph name="refresh" size={14}/></button>
          <button type="button" class="wb-icon" aria-label="新建本站项目" title="新建项目" disabled={!!h.navigating()} onClick={() => props.add(!props.adding)}>
            <StudioGlyph name="new" size={16}/>
          </button>
        </div>
        <Show when={props.adding || data()?.projects.length === 0}>
          <form class="wb-row" onSubmit={e => {
            e.preventDefault();
            if (name().trim()) void h.create(h.active(), undefined, name()).then(() => {
              if (!h.note()) { props.add(false); setName(''); }
            });
          }}>
            <input placeholder="新项目名称" aria-label="新项目名称" maxlength={80} value={name()} required onInput={e => setName(e.currentTarget.value)}/>
            <button class="wb-link" type="submit" disabled={!name().trim() || !!h.navigating()}>新建</button>
          </form>
        </Show>
        <div class="wb-tree-list tcode-scrollbar">
          <For each={data()?.projects}>{p => <>
            <div class="wb-row">
              <bdi title={p.name}>{p.name}</bdi>
              <button type="button" class="wb-icon" aria-label={'在' + p.name + '新建会话'} disabled={!!h.navigating()}
                onClick={() => void h.create(h.active(), p)}><StudioGlyph name="compose" size={14}/></button>
            </div>
            <For each={p.sessions} fallback={<small>暂无会话</small>}>{s =>
              <button type="button" class="wb-session" title={title(s)}
                aria-current={h.view()?.detail.session_id === s.session_id ? 'page' : undefined}
                onClick={() => void h.open(h.active(), s)}>
                <bdi>{title(s)}</bdi><Show when={s.running}><small>回复中</small></Show>
              </button>
            }</For>
          </>}</For>
        </div>
      </div>
    </Show>
  </Show>;
}

function Tools(props: { hub: Workbench; workspace: string; name: string; view: View }) {
  const h = props.hub;
  const v = props.view;
  const submit: WorkbenchSubmission = task => {
    if (!h.isView(v)) throw new Error('项目已变化，请重新选择');
    return request(v.site, { action: 'submit', ...target(v.detail), task });
  };
  return <section class="compute-workspace">
    <Show when={h.panel() === 'files'} fallback={
      <StationJobs site={v.station} desktop active workspace={props.workspace} session={v.detail.session_id} submitRemote={submit}/>
    }>
      <div class="wb-transfer">本机收发目录 · <bdi>{props.name || '尚未选择项目'}</bdi></div>
      <SiteFiles desktop returnToChat sites={[v.station]} workspace={props.workspace} leave={() => h.setPanel('chat')}/>
    </Show>
  </section>;
}

const collections = { subjects: '研究课题', decisions: '研究经验', evidence: '证据记录', pages: '个人知识库' };
type Collection = keyof typeof collections;

function RecentLibrary(props: Props & { browser: () => void }) {
  const v = props.hub.view()!;
  const sections = (): Collection[] => {
    switch (props.hub.panel()) {
      case 'evidence-library': return ['evidence'];
      case 'wiki': return ['pages'];
      case 'research': return ['subjects', 'decisions'];
      default: return Object.keys(collections) as Collection[];
    }
  };
  const [all, set] = createSignal<Record<Collection, string[]>>();
  const [error, problem] = createSignal(false);
  const [busy, pending] = createSignal(false);
  let closed = false;
  async function update() {
    if (busy()) return;
    pending(true);
    try {
      const rows = await request<Record<Collection, string[]>>(v.site, { action: 'library', ...target(v.detail) });
      if (!closed && props.hub.isView(v)) { set(rows); problem(false); }
    } catch {
      if (!closed) { set(); problem(true); }
    } finally { pending(false); }
  }
  onMount(() => {
    void update();
    window.addEventListener('focus', update);
    onCleanup(() => { closed = true; window.removeEventListener('focus', update); });
  });
  return <div class="wb-library tcode-scrollbar">
    <div class="wb-row">
      <h2>{sections().length === 1 ? collections[sections()[0]] : props.hub.panel() === 'research' ? '研究中心' : '资料库'}</h2>
      <button type="button" class="wb-icon" aria-label="刷新研究库" disabled={busy()} onClick={() => void update()}><StudioGlyph name="refresh" size={15}/></button>
      <span class="wb-fill"/><button type="button" class="wb-link" onClick={props.browser}>浏览器中管理</button>
    </div>
    <p>仅显示本项目每类最近 12 条标题。核对原文、查看记忆和本体请在本站浏览器中登录。</p>
    <Show when={all()} fallback={<p role="status">{error() ? '暂时无法核对资料，请刷新或重新连接。' : '正在读取…'}</p>}>{rows =>
      <For each={sections()}>{key => <section>
        <h3>{collections[key]}<Show when={key === 'evidence'}><small>仅为索引，未核验原件</small></Show></h3>
        <ul><For each={rows()[key]} fallback={<li class="wb-library-empty">暂无记录</li>}>{item => <li dir="auto">{item || '未命名'}</li>}</For></ul>
      </section>}</For>
    }</Show>
  </div>;
}

function StationTools(props: Props) {
  const v = props.hub.view()!;
  const [items, setItems] = createSignal<string[]>();
  const [error, setError] = createSignal(false);
  let closed = false;
  onCleanup(() => { closed = true; });
  onMount(async () => {
    try {
      const response = await request<{ tools: string[] }>(v.site, { action: 'tools', ...target(v.detail) });
      if (!closed && props.hub.isView(v)) setItems(response.tools);
    } catch { if (!closed) setError(true); }
  });
  return <section class="wb-library tcode-scrollbar">
    <div class="wb-row"><h2>MCP 服务</h2><span class="wb-fill"/>
      <button class="wb-link" onClick={() => props.hub.setPanel('chat')}>返回会话</button>
    </div>
    <p>当前会话可用的站点计算工具 · <bdi>{where(v.site)}</bdi></p>
    <Show when={items()} fallback={<p role="status">{error() ? '暂时无法读取本站工具。' : '正在读取…'}</p>}>{list =>
      <ul><For each={list()} fallback={<li>此账号暂无获准的站点计算工具</li>}>
        {item => <li><bdi>{item}</bdi></li>}
      </For></ul>
    }</Show>
  </section>;
}

export function RemoteBody(props: Props & { shell: StudioShellProps; add: () => void }) {
  const h = props.hub;
  const key = createMemo(() => {
    const v = h.view();
    return v && JSON.stringify([v.site.binding, target(v.detail)]);
  });
  async function browser() {
    const id = h.active();
    const result = await desktop?.siteAccount?.({ action: 'browser', id });
    if (h.active() === id && result?.error) h.setNote(result.error);
  }
  return <div class="wb-body">
    <Show when={h.note()}><div role="alert" class="wb-feedback">{h.note()}
      <button type="button" onClick={() => h.setNote('')}>知道了</button></div></Show>
    <Show keyed when={key()} fallback={
      <div class="wb-welcome">
        <StudioGlyph name="cloud" size={28}/>
        <h2>{h.selected()?.error || (h.selected()?.data ? '开始本站会话' : '站点暂不可用')}</h2>
        <Show when={h.selected()?.data} fallback={<div class="wb-row">
          <button type="button" class="wb-link" disabled={!!h.navigating()} onClick={() => void h.open(h.active())}>重新连接</button>
          <button type="button" class="wb-link" onClick={manage}>管理连接</button>
          <Show when={h.selected()?.site.status === 'online' && !h.selected()?.unavailable}>
            <button type="button" class="wb-link" onClick={() => void browser()}>在浏览器中打开</button>
          </Show>
        </div>}>
          <p>这里的项目与本机分开保存。</p>
          <button type="button" class="wb-link" onClick={props.add}>新建项目</button>
        </Show>
      </div>
    }>{_key => <>
      <Show when={h.panel() === 'chat'}><RemoteConversation hub={h} workspace={props.shell.workspace}/></Show>
      <Show when={h.panel() === 'files' || h.panel() === 'jobs'}>
        <Show keyed when={JSON.stringify([h.panel(), props.shell.workspace])}>{_id =>
          <Tools hub={h} view={h.view()!} workspace={props.shell.workspace} name={props.shell.workspaceLabel || props.shell.workspace}/>
        }</Show>
      </Show>
      <Show when={h.panel() === 'mcp'}><StationTools hub={h}/></Show>
      <Show when={['research', 'library', 'wiki', 'evidence-library'].includes(h.panel())}>
        <RecentLibrary hub={h} browser={() => void browser()}/>
      </Show>
    </>}</Show>
  </div>;
}
