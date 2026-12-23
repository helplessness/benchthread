import { createMemo, createSignal, For, onCleanup, onMount, Show } from 'solid-js';
import { StudioGlyph } from '../components/StudioGlyph';
import { fileSession, type Entry } from '../api/space';
import StationTranscript, { stationTurns } from './StationTranscript';
import { request, target, title, where, type SiteMessage, type Workbench } from './workbench';

type Props = { hub: Workbench; workspace: string };
type Side = { id: string; title: string; running: boolean };
const sections = [
  ['info', '会话', 'chat'], ['sides', '侧边聊天', 'subagents'], ['files', '文件', 'assets'],
] as const;

function SideChats(props: Props) {
  const h = props.hub, v = h.view()!;
  const [rows, setRows] = createSignal<Side[]>();
  const [messages, setMessages] = createSignal<SiteMessage[]>();
  const [chosen, choose] = createSignal('');
  const [error, setError] = createSignal('');
  let read = 0;
  onCleanup(() => { ++read; });
  async function open(id?: string) {
    const seq = ++read;
    setError(''); setMessages(); choose(id || '');
    if (h.reconnecting() || !h.isView(v)) return;
    try {
      if (!id) {
        const data = await request<{ sides: Side[] }>(v.site, { action: 'sides', ...target(v.detail) });
        if (read === seq && h.isView(v)) setRows(data.sides);
      } else {
        const data = await request<{ messages: SiteMessage[] }>(v.site,
          { action: 'side', ...target(v.detail), side_id: id });
        if (read === seq && h.isView(v)) setMessages(data.messages);
      }
    } catch (e) {
      if (read !== seq || !h.isView(v)) return;
      if ([401,403].includes((e as {status?: number}).status || 0)) h.fail(v.site, e);
      else setError('暂时无法读取侧聊');
    }
  }
  onMount(() => { void open(); });
  const turns = createMemo(() => stationTurns(messages() || [], false));
  return <>
    <div class="wb-row">
      <Show when={chosen()} fallback={<b>侧边聊天</b>}>
        <button type="button" class="wb-link" onClick={() => void open()}>返回列表</button>
      </Show>
      <span class="wb-fill"/>
      <button type="button" class="wb-icon" aria-label="刷新侧聊" onClick={() => void open(chosen())}>
        <StudioGlyph name="refresh" size={15}/>
      </button>
      <button type="button" class="wb-icon" aria-disabled="true" aria-label="新建侧聊"
        data-hint="本站只开放已有侧聊的查看权限" aria-description="本站只开放已有侧聊的查看权限"><StudioGlyph name="new" size={16}/></button>
    </div>
    <Show when={!error()} fallback={<p role="alert">{error()}</p>}>
      <Show when={!chosen()} fallback={
        <Show when={messages()} fallback={<p>正在读取…</p>}>
          <StationTranscript hub={h} turns={turns()} messages={messages() || []} side/>
        </Show>
      }>
        <Show when={rows()} fallback={<p>正在读取…</p>}>
          <For each={rows()} fallback={<p>当前会话还没有侧聊。本站仅开放查看。</p>}>{s =>
            <button type="button" class="wb-session" onClick={() => void open(s.id)}>
              <StudioGlyph name="chat" size={15}/><bdi>{s.title}</bdi>{s.running && '运行中'}
            </button>
          }</For>
        </Show>
      </Show>
    </Show>
  </>;
}

function FileList(props: Props) {
  const h = props.hub, v = h.view()!;
  const [files, setFiles] = createSignal<Entry[]>();
  const [error, setError] = createSignal(false);
  const client = fileSession(props.workspace, v.station, true);
  onCleanup(() => client.close());
  onMount(async () => {
    try {
      await client.open();
      const page = await client.list();
      if (!client.signal.aborted && h.isView(v)) setFiles(page.entries);
    } catch { if (!client.signal.aborted) setError(true); }
  });
  return <>
    <div class="wb-row"><b>本站文件</b><span class="wb-fill"/>
      <button type="button" class="wb-link" onClick={() => h.setPanel('files')}>查看全部</button>
    </div>
    <Show when={files()} fallback={<p>{error() ? '暂时无法读取本站文件' : '正在读取…'}</p>}>
      <For each={files()} fallback={<p>暂无文件</p>}>{f =>
        <div class="wb-session" title={f.name}><StudioGlyph name="file" size={15}/><bdi>{f.name}</bdi>
          <small>{f.size < 1024 ? f.size + ' B' : Math.ceil(f.size / 1024) + ' KB'}</small>
        </div>
      }</For>
    </Show>
  </>;
}

export default function StationInspector(props: Props) {
  const h = props.hub;
  const view = () => h.view()!;
  const tab = h.inspector;
  return <Show when={h.view() && !h.reconnecting()} fallback={<p class="wb-panel-empty">
    {h.reconnecting() ? '正在恢复连接…' : '打开会话后查看'}
  </p>}>
    <div class="companion-tabs">
      <nav class="companion-tab-list" aria-label="侧边标签">
        <For each={sections}>{([key, name, icon]) =>
          <div class="companion-tab" data-active={tab() === key}>
            <button type="button" aria-pressed={tab() === key} disabled={key === 'files' && !h.selected()?.data?.files}
              onClick={() => h.setInspector(key)}><StudioGlyph name={icon} size={15}/>{name}</button>
          </div>
        }</For>
      </nav>
    </div>
    <div class="wb-panel-content tcode-scrollbar">
      <Show keyed when={JSON.stringify([view().site.binding, target(view().detail)])}>{_key => <>
        <Show when={tab() === 'info'}>
          <h3><bdi>{title(view().detail)}</bdi></h3>
          <dl>
            <dt>位置</dt><dd><bdi>{where(view().site)}</bdi></dd>
            <dt>项目</dt><dd><bdi>{view().project.name}</bdi></dd>
            <dt>模型</dt><dd><bdi>{view().detail.models.find(m => m.id === h.editor()?.model)?.name || '未选择'}</bdi></dd>
            <dt>状态</dt><dd>{view().detail.running ? '运行中' : '空闲'}</dd>
          </dl>
          <Show when={h.selected()?.data?.compute}>
            <button class="wb-session" type="button" onClick={() => h.setPanel('jobs')}>
              <StudioGlyph name="jobs" size={16}/><bdi>远程计算</bdi><StudioGlyph name="next" size={14}/>
            </button>
            <button class="wb-session" type="button" onClick={() => h.setPanel('mcp')}>
              <StudioGlyph name="mcp" size={16}/><bdi>MCP 服务</bdi><StudioGlyph name="next" size={14}/>
            </button>
          </Show>
        </Show>
        <Show when={tab() === 'sides'}><SideChats {...props}/></Show>
        <Show when={tab() === 'files' && h.selected()?.data?.files}><FileList {...props}/></Show>
      </>}</Show>
    </div>
  </Show>;
}
