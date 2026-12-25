import { For, Show } from 'solid-js';
import { StudioGlyph } from '../components/StudioGlyph';
import { TaskBoardButton } from '../components/StudioShell';
import type { StudioShellProps } from '../components/studioControls';
import type { StudioPage } from '../utils/studioLayout';
import { manage, where, type Workbench } from './workbench';
import './Workspaces.css';

export function remoteNavigation(h: Workbench): NonNullable<StudioShellProps['remotePages']> {
  function unavailable(page: StudioPage) {
    if (!h.view()) return '请先打开本站会话';
    if (h.navigating()) return '正在打开会话';
    if (h.reconnecting()) return '正在恢复连接';
    const pages = h.frameFor(h.selected()?.site)?.pages;
    return pages?.includes(page) ? '' : '此站点或账号未开放此功能';
  }
  return {
    current: h.current, unavailable,
    skills() { if (!unavailable('console')) h.command('skills'); },
    open(page) { if (!unavailable(page)) h.command('navigate', page); },
  };
}

export function SiteViews(props: { hub: Workbench; onCreate: () => void; onTaskBoard: () => void }) {
  const h = props.hub;
  const firstProject = () => {
    const group = h.selected();
    return group?.site.status === 'online' && !group.locked && !group.error && !h.reconnecting()
      && group.data?.projects.length === 0;
  };
  return <div class="wb-views" hidden={!h.active()} aria-label="远端工作区">
    <For each={h.frames()}>{frame => {
      const active = () => !h.selected()?.locked && (h.view()?.site.binding === frame.site.binding ||
        (h.active() === frame.site.id && h.empty() === frame.site.binding));
      return <iframe class="wb-site" title={where(frame.site) + ' · Web 工作台'}
        src={frame.url + '/'} ref={el => queueMicrotask(() => { frame.window = el.contentWindow || undefined; })}
        onLoad={e => { frame.window = e.currentTarget.contentWindow || undefined; }}
        hidden={!active()} inert={!active() || !!h.navigating()}
        referrerpolicy="no-referrer" sandbox="allow-same-origin allow-scripts allow-forms allow-downloads"/>;
    }}</For>
    <Show when={h.active() && ((!h.view() && !h.empty()) || h.selected()?.locked)}>
      <div class="studio-tools wb-welcome-actions"><TaskBoardButton onOpen={props.onTaskBoard}/></div>
      <div class="wb-welcome">
        <StudioGlyph name="cloud" size={25}/>
        <h2>{h.selected()?.site && where(h.selected()!.site)}</h2>
        <Show when={firstProject()} fallback={<>
          <p>{h.reconnecting() ? '正在恢复连接…' : h.selected()?.error ||
            (h.selected()?.loading ? '正在读取会话…' : '请在左侧打开或新建会话')}</p>
          <Show when={h.selected()?.error || h.selected()?.locked}>
            <button type="button" class="wb-link" onClick={manage}>管理连接</button>
          </Show>
        </>}>
          <p>在本站新建第一个项目，开始会话</p>
          <button type="button" class="wb-link" disabled={!!h.navigating()} onClick={props.onCreate}>
            <StudioGlyph name="new" size={15}/>新建项目
          </button>
        </Show>
      </div>
    </Show>
    <Show when={h.view() && !h.selected()?.locked && !h.reconnecting() && (h.active() === h.noteSite() && h.note() || h.navigating())}>
      <div class="wb-feedback" role="status">
        {h.note() || '正在打开会话…'}
        <Show when={h.note()}>
          <button type="button" aria-label="关闭提示" onClick={() => h.setNote('')}><StudioGlyph name="close" size={14}/></button>
        </Show>
      </div>
    </Show>
  </div>;
}
