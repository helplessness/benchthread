import { installedOwner, siteName, siteOrigin, siteUser, pageAvailable, tellShell } from '../siteSession';
import { createEffect, For, Show, on } from 'solid-js';
import { StudioGlyph } from './StudioGlyph';
import WorkbenchHint from './WorkbenchHint';
import { createStudioControls, type StudioShellProps } from './studioControls';
import { CompanionTabList, CompanionActions } from './CompanionTabs';
import { defaultStudioLayout, studioNavigationPages } from '../utils/studioLayout';
import '../studio.css';
import '../studioTheme.css';
import '../interface.css';
import './StudioShell.css';
import './Workbench.css';
import './WorkbenchSidebars.css';
import DesktopServices from './DesktopServices';
import { useClientPlatform } from '../clientPlatform';
import type { JSX } from 'solid-js';
import { createBrowserLayout, mobileBack, PhoneLayoutContext } from '../mobile/browserLayout';
import { MobileTabs, type MobileTab } from '../mobile/MobileTabs';
import '../mobile/browser.css';

function NavigationDivider(props: {value: number; onChange: (value: number) => void; onSave: () => void}) {
  let drag: {start: number; share: number; before: number; height: number; pointerId: number} | undefined;
  // Short groups fit their contents until the first manual resize.
  const visibleShare = (handle: HTMLElement) => (handle.previousElementSibling?.clientHeight || 0) /
    Math.max(1, handle.parentElement!.clientHeight);
  const adjust = (share: number) => props.onChange(Math.max(.10, Math.min(.55, share)));
  const reset = () => { adjust(defaultStudioLayout().navigationShare); props.onSave(); };

  return <div class="studio-sidebar-split" role="separator" tabindex="0" aria-label="调整功能导航与会话列表高度"
    aria-orientation="horizontal" aria-valuemin={10} aria-valuemax={55} aria-valuenow={Math.round(props.value * 100)}
    title="上下拖动；方向键调整；双击恢复"
    onPointerDown={event => {
      if (event.button !== 0) return;
      event.preventDefault();
      const handle = event.currentTarget;
      handle.focus();
      drag = {start: event.clientY, share: visibleShare(handle), before: props.value, height: handle.parentElement!.clientHeight, pointerId: event.pointerId};
      handle.setPointerCapture(event.pointerId);
    }}
    onPointerMove={event => {
      if (drag?.pointerId === event.pointerId) adjust(drag.share + (event.clientY - drag.start) / drag.height);
    }}
    onPointerUp={event => {
      if (drag?.pointerId !== event.pointerId) return;
      if (event.clientY !== drag.start) adjust(drag.share + (event.clientY - drag.start) / drag.height);
      else adjust(drag.before);
      drag = undefined;
      if (event.currentTarget.hasPointerCapture(event.pointerId)) event.currentTarget.releasePointerCapture(event.pointerId);
      props.onSave();
    }}
    onPointerCancel={() => { if (drag) adjust(drag.before); drag = undefined; }}
    onLostPointerCapture={() => { drag = undefined; }}
    onDblClick={reset}
    onKeyDown={event => {
      const current = visibleShare(event.currentTarget);
      const steps: Record<string, number> = {ArrowUp: current - .02, ArrowDown: current + .02, Home: .10, End: .55};
      if (!(event.key in steps)) return;
      event.preventDefault();
      adjust(steps[event.key]);
      props.onSave();
    }}/>
}

export function TaskBoardButton(props: { onOpen?: () => void }) {
  return <button type="button" class="studio-all-tasks" aria-haspopup="dialog" aria-label="全部任务" data-hint="全部任务"
    onClick={() => installedOwner ? tellShell({kind: 'all-tasks'}) : props.onOpen?.()}>
    <StudioGlyph name="kanban"/>
  </button>;
}

export default function StudioShell(props: StudioShellProps & {
  remote?: { body: JSX.Element; canCreate: boolean; start: () => void; search: () => void; reveal: number };
  taskReminder?: JSX.Element;
  nativeTools?: JSX.Element; commandTrigger?: JSX.Element; onOpenBrowser?: () => void;
  onThemeChange?: (theme: 'light' | 'dark') => void;
}) {
  const desktop = useClientPlatform().surface === 'desktop';
  const mobile = createBrowserLayout(!desktop && !installedOwner);
  const pages = studioNavigationPages.filter(page => pageAvailable(page.id));
  const groups = [...new Set(pages.map(page => page.group))].filter(group => group !== '设置');
  const ui = createStudioControls(props, {
    browserLayout: mobile,
    storagePrefix: desktop ? 'tcode-desktop-layout-v1' : 'tcode-studio-layout-v1',
    treeShare: .16,
    railWidth: installedOwner ? 0 : 64,
    mainMinimum: width => width >= 1100 ? 560 : 360,
    treeReserve: (width, visible) => visible ? 280 : width,
    shrinkInspectorOnTreeResize: true,
  }, pages);
  createEffect(() => props.onThemeChange?.(ui.dark() ? 'dark' : 'light'));
  createEffect(on(() => props.remote?.reveal, signal => {
    if (signal && ui.hidden('tree')) ui.toggle('tree');
  }));
  const compactNav = () => ui.hidden('tree') || ui.narrow();
  const childOpen = () => !ui.hidden('tree') || !ui.hidden('inspector');
  function returnToChat() {
    mobile.close();
    if (!ui.hidden('tree')) ui.toggle('tree');
    if (!ui.hidden('inspector')) ui.toggle('inspector');
  }
  function select(tab: MobileTab) {
    if (tab === 'tasks') { props.onPhoneTasks?.(); return; }
    if (tab === 'chat') { returnToChat(); return; }
    if (childOpen()) returnToChat();
    mobile.setPanel(tab);
  }
  createEffect(on(childOpen, open => { if (open && mobile.phone()) mobile.close(); }, {defer:true}));
  createEffect(on(() => [props.identity, props.workspace, props.page, props.sidebarCloseRequest, props.inspectorRequest],
    mobile.close, {defer:true}));
  mobileBack(() => mobile.phone() && (childOpen() || mobile.panel() !== 'chat'), returnToChat);
  const phoneTitle = () => mobile.panel() === 'me' ? '我的' : mobile.panel() === 'notices' ? '通知'
    : mobile.panel() === 'more' ? '会话工具' : !ui.hidden('tree') ? '会话列表'
      : !ui.hidden('inspector') ? props.inspectorTitle || '详情' : props.workspace ? props.sessionTitle : '新会话';
  return <PhoneLayoutContext.Provider value={mobile}><ui.Frame>
    <Show when={mobile.phone() && !ui.settingsMode()}>
      <div class="mobile-head">
        <Show when={childOpen() || mobile.panel() !== 'chat'} fallback={
          <button aria-label="会话列表" onClick={() => ui.toggle('tree')}><StudioGlyph name="menu" size={23}/></button>}>
          <button aria-label="返回会话" onClick={returnToChat}><StudioGlyph name="back" size={22}/></button>
        </Show>
        <button class="mobile-heading" aria-label={phoneTitle() + '，查看连接来源'} onClick={() => select('me')}>
          <strong>{phoneTitle()}</strong>
          <small role="status"><Show when={mobile.offline()}>网络已断开 · </Show>
            {[siteName() || location.host, props.workspaceLabel || props.workspace].filter(Boolean).join(' · ')}</small>
        </button>
        <Show when={mobile.panel() === 'chat' && !childOpen()} fallback={<div/>}>
          <button aria-label="会话工具" onClick={() => mobile.setPanel('more')}><StudioGlyph name="more" size={23}/></button>
        </Show>
      </div>
    </Show>
    <header class="studio-topbar" hidden={ui.settingsMode()}>
      <Show when={mobile.phone() && mobile.panel() === 'me'}>
        <div class="mobile-origin"><StudioGlyph name="server" size={22}/>
          <div><b>{siteName() || '当前站点'}</b><small>{siteOrigin()}</small></div>
        </div>
      </Show>
      <div class="studio-identity">
        <ui.Brand/>
        <Show when={!compactNav()}>{props.taskReminder}</Show>
        <button type="button" class="studio-nav-toggle"
          aria-label={ui.hidden('tree') ? '工具与会话' : '收起资源与会话'} aria-expanded={!ui.hidden('tree')}
          data-hint={ui.hidden('tree') ? '展开工具与会话' : '收起工具与会话'}
          aria-controls="studio-tree" onClick={() => ui.toggle('tree')}>
          <StudioGlyph name="left"/>
        </button>
      </div>
      <Show when={installedOwner}>
        <span class="studio-site-name" title={[siteOrigin(), siteUser()?.email, siteUser()?.tenant_name].filter(Boolean).join(' · ')}>
          <StudioGlyph name="cloud" size={16}/><bdi>{siteName()}</bdi>
        </span>
      </Show>
      <Show when={!props.remoteActive}>{props.chatHeader}</Show>
      <div class="studio-tools" hidden={props.remoteActive} data-testid="app-topbar-actions">
        <ui.Notices/>
        {props.nativeTools}
        <Show when={!installedOwner}><DesktopServices onOpenSettings={props.onOpenServiceSettings} phone={mobile.phone()}/></Show>
        <Show when={!mobile.phone()}><ui.FocusButton/></Show><ui.OpenedTabs/>
        <Show when={!props.remoteActive && (props.onOpenTaskBoard || installedOwner)}>
          <TaskBoardButton onOpen={props.onOpenTaskBoard}/>
        </Show>
        <button class="studio-right-toggle" type="button" aria-controls="studio-inspector" aria-expanded={!ui.hidden('inspector')}
          aria-label={ui.hidden('inspector') ? '展开右侧面板' : '收起右侧面板'}
          data-hint="" onClick={() => ui.toggle('inspector')}>
          <StudioGlyph name="right"/><Show when={mobile.phone()}>查看详情面板</Show>
        </button>
      </div>
      <div class="studio-profile" hidden={!!installedOwner}>
        {props.actions}
        <button type="button" onClick={ui.toggleTheme} aria-pressed={ui.dark()} aria-label="深色模式" data-hint={ui.dark() ? '切换到浅色模式' : '切换到深色模式'}>
          <StudioGlyph name={ui.dark() ? 'sun' : 'moon'}/><Show when={mobile.phone()}>{ui.dark() ? '切换到浅色模式' : '切换到深色模式'}</Show>
        </button>
        <button type="button" aria-label="设置" data-hint="" onClick={() => props.remoteActive ? props.remotePages?.open('settings') : props.onNavigate('settings')}><StudioGlyph name="设置"/><Show when={mobile.phone()}>设置</Show></button>
      </div>
    </header>
    <nav class="studio-rail" aria-label="活动导航" hidden={ui.hidden('rail')}>
      <Show when={ui.hidden('tree')}>
        <button type="button" class="studio-rail-new" aria-label="新建任务" data-hint="" onClick={props.remoteActive ? props.remote?.start : props.onNewSession} disabled={props.remoteActive && !props.remote?.canCreate}><StudioGlyph name="new" size={20}/></button>
      </Show>
      <For each={groups}>{group => <>
        <ui.GroupButton group={group}/>
        <Show when={group === '扩展' && props.onOpenBrowser}><button aria-label="浏览器" aria-disabled={props.remoteActive || undefined} aria-description={props.remoteActive ? '仅本机会话可操作本机浏览器' : undefined}
          data-hint={props.remoteActive ? '仅本机会话可操作本机浏览器' : '打开浏览器 · Bing 搜索'} onClick={() => { if (!props.remoteActive) props.onOpenBrowser?.(); }}><StudioGlyph name="浏览器" size={19}/><span class="studio-group-label">浏览器</span></button></Show>
      </>}</For>
      <Show when={compactNav()}>{props.taskReminder}</Show>
    </nav>
    <aside id="studio-tree" class="studio-explorer" hidden={ui.hidden('tree')} aria-label="资源与会话"
      data-fit-nav={ui.layout().navigationShare === defaultStudioLayout().navigationShare}
      style={{'--studio-navigation-share': `${ui.layout().navigationShare * 100}%`}}>
      <header>
        <Show when={!props.remoteActive} fallback={<>
          <button type="button" class="studio-new-task" disabled={!props.remote?.canCreate} onClick={() => props.remote?.start()}><StudioGlyph name="new" size={18}/>新建任务</button>
          <button type="button" aria-label="搜索所有工作区的会话" onClick={() => props.remote?.search()}><StudioGlyph name="search"/></button>
        </>}>
        <button type="button" class="studio-new-task" title="新建会话，选择工作区" onClick={props.onNewSession}><StudioGlyph name="new" size={18}/>新建任务</button>
        {props.commandTrigger}
        </Show>
      </header>
      <ui.FeatureList/>
      <NavigationDivider value={ui.layout().navigationShare}
        onChange={navigationShare => ui.setLayout(previous => ({...previous, navigationShare}))} onSave={ui.save}/>
      <div class="studio-sessions">{props.sidebar}</div>
    </aside>
    {props.remote?.body}
    <section class="studio-work" hidden={props.remoteActive || ui.narrow() && childOpen() || mobile.panel() !== 'chat'}>
      <ui.WorkTabs/>
      <main id="studio-main" tabindex="-1" aria-label={ui.activeTitle()}>{props.children}</main>
    </section>
    <aside id="studio-inspector" class="studio-context" data-browser={!!props.browserActive} data-collaboration={!props.browserActive && (props.inspectorTitle === '协作' || props.inspectorTitle === '伴随查看')} hidden={props.remoteActive || ui.hidden('inspector')} aria-label={props.inspectorTitle || '会话上下文'}>
      <header><b>{props.inspectorTitle || '会话上下文'}</b><button aria-label="收起右侧面板" data-hint="" onClick={()=>ui.toggle('inspector')}><StudioGlyph name="right"/></button></header>
      <div><Show when={props.inspectorScope} keyed>{_scope => <>
        <div class="companion-tabs"><CompanionTabList {...props.companionBar}/><CompanionActions {...props.companionBar} onExpand={ui.narrow() ? undefined : ui.expandInspector} extraAction={props.onOpenBrowser ? {label: '打开浏览器', run: props.onOpenBrowser} : undefined}/></div>
        <Show when={props.onOpenBrowser}><div id="studio-browser-host" hidden={!props.companionBar.active.startsWith('browser:')}/></Show>
        {props.inspector}
      </>}</Show></div>
    </aside>
    <WorkbenchHint/>
    {ui.divider('tree')}{ui.divider('inspector')}
    <Show when={mobile.phone() && !mobile.keyboard() && !ui.settingsMode() && !childOpen()}>
      <MobileTabs current={mobile.panel() === 'me' ? 'me' : mobile.panel() === 'notices' ? 'notices' : 'chat'}
        select={select} canShow={tab => tab !== 'tasks' || !!props.onPhoneTasks} notices={mobile.notifications()}/>
    </Show>
    <footer class="studio-status sr-only" hidden={ui.focused() || ui.settingsMode()}><span>{props.sessionTitle}</span><span>{props.status}</span><span>{desktop ? '本机工作区' : '当前账号工作区'}</span></footer>
  </ui.Frame></PhoneLayoutContext.Provider>;
}
