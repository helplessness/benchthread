import { For, Show, createMemo, createSignal, onMount, onCleanup } from 'solid-js';
import RunDirectory from '../components/RunDirectory';
import { stationTurns } from './StationTranscript';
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
const label = (v: View) => [where(v.site), host(v.site), v.site.subject.email, v.site.subject.tenant, v.project.name].join(' · ');

export function RemoteTitle(props: Props & { localStatus: string }) {
  const h = props.hub;
  const runs = createMemo(() => stationTurns(h.view()?.detail.messages || [], !!h.view()?.detail.running));
  const jump = (id?: string) => {
    const original = h.view();
    if (!original || !h.isView(original)) return;
    h.setPanel('chat');
    requestAnimationFrame(() => {
      if (!h.isView(original)) return;
      const history = document.querySelector<HTMLElement>('.wb-remote .wb-history');
      if (!history) return;
      if (!id) { history.scrollTop = history.scrollHeight; return; }
      history.querySelector<HTMLElement>('[data-message-id="' + CSS.escape(id) + '"]')?.scrollIntoView({block:'center'});
    });
  };
  return <div class="studio-chat-header wb-title">
    <Show when={h.selected()}>{g => <>
      <button type="button" class="wb-destination" onClick={manage} title={h.view() ? label(h.view()!) : g().site.origin}>
        <StudioGlyph name="cloud" size={16}/>
        <span><Show when={!g().site.official}>自建 · </Show><bdi>{where(g().site)}</bdi></span>

      </button>
      <Show when={h.view()}>{v => <>
        <span class="wb-crumb"><bdi>{v().project.name}</bdi> / <bdi>{title(v().detail)}</bdi></span>
        <span class="wb-fill"/>
        <RunDirectory turns={runs()} disabled={!runs().length} onNavigate={jump}/>
        <Show when={v().detail.running}><span class="studio-chat-status">运行中</span></Show>
        <button type="button" class="side-chat-trigger" aria-label="打开侧边聊天" data-hint="侧边聊天"
          onClick={() => h.inspect('sides')}><StudioGlyph name="chat" size={16}/></button>
        <button type="button" class="side-chat-trigger" aria-label="会话信息与操作" data-hint="会话信息与操作"
          onClick={() => h.inspect('info')}><StudioGlyph name="more" size={16}/></button>
        <Show when={h.panel() !== 'chat'}>
          <button type="button" class="wb-link" aria-label="返回本站会话" onClick={() => h.setPanel('chat')}>
            <StudioGlyph name="chat" size={15}/>返回会话
          </button>
        </Show>
      </>}</Show>
    </>}</Show>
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
    if (h.reconnecting()) return '正在恢复连接';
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
    <h2>MCP 服务</h2>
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
    <Show when={h.reconnecting()}>
      <div class="wb-feedback wb-reconnecting" role="status">
        <StudioGlyph name="cloud" size={15}/>正在重连，已暂停发送
        <button type="button" onClick={() => void h.reconnect(h.active())}>立即重试</button>
      </div>
    </Show>
    <Show when={h.note()}><div role="alert" class="wb-feedback">{h.note()}
      <button type="button" onClick={() => h.setNote('')}>知道了</button></div></Show>
    <Show keyed when={key()} fallback={
      <div class="wb-welcome">
        <StudioGlyph name="cloud" size={28}/>
        <h2>{h.selected()?.error || (h.selected()?.data ? '开始本站会话' : '站点暂不可用')}</h2>
        <Show when={h.selected()?.data} fallback={<div class="wb-row">
          <button type="button" class="wb-link" disabled={!!h.navigating()} onClick={() => void h.reconnect(h.active())}>
            {h.navigating() ? '正在连接…' : '重新连接'}
          </button>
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
