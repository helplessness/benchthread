import { createSignal, createEffect, lazy, on, onCleanup, onMount, Show, Suspense } from 'solid-js';
import { createTaskOverview } from './taskOverview';
import { createWorkbench, where } from './workbench';
import { SiteViews, remoteNavigation } from './Workspaces';
import { SessionSources } from '../components/sessionSources';
import type { RenderStation } from '../components/sessionSources';
import { LocalHeading, SiteGroups } from './SessionGroups';
import StudioShell from '../components/StudioShell';
import type { StudioShellProps } from '../components/studioControls';
import { openDesktopBrowser } from './browserTabs';
import ComputerUsePanel from './ComputerUsePanel';
import { StudioGlyph } from '../components/StudioGlyph';
import { desktop } from './bridge';

const TaskBoard = lazy(() => import('../components/SymphonyWorkspace'));

export default function DesktopStudioShell(props: StudioShellProps) {
  const hub = createWorkbench((): void => tasks.display());
  const tasks = createTaskOverview(hub, () => props.identity, id => props.onOpenLocalSession?.(id));
  const [expanded, expand] = createSignal(true);
  const [adding, add] = createSignal('');
  const [openRequest, ask] = createSignal(0);
  const [searchRequest, find] = createSignal(0);
  const search = () => { ask(n => n + 1); find(n => n + 1); };
  const project = () => { add(hub.selected()?.site.binding || ''); ask(n => n + 1); };
  const sources = {
    combined: () => hub.groups().length > 0,
    currentLocal: () => !hub.active(),
    currentSite: () => hub.selected()?.site ? where(hub.selected()!.site) : '',
    onLocal: () => { if (hub.active() || hub.navigating()) hub.local(); },
    localOpen: expanded, searchRequest, homeAction: () => hub.command('navigate', 'console'),
    historyAction: () => hub.command('history'),
    get home() {
      return <LocalHeading hub={hub} expanded={expanded()} toggle={() => expand(!expanded())}
        status={props.status} create={props.onNewSession}/>;
    },
    stations: (query: () => string, filter: () => string, render: RenderStation, grouped: () => boolean) =>
      <SiteGroups hub={hub} query={query()} render={render} grouped={grouped()}
      filter={filter()} adding={adding()} add={add}/>,
  };
  const start = () => {
    const v = hub.view();
    if (v) void hub.create(hub.active(), v.project);
    else project();
  };
  createEffect(on([hub.active, hub.collapsed], () => add('')));
  createEffect(on(() => props.identity, () => hub.reset(), { defer: true }));
  createEffect(on(() => props.page, page => { if (page === 'settings') hub.local(); }));
  onMount(() => {
    const keys = (event: KeyboardEvent) => {
      if (!hub.active() || event.isComposing || document.querySelector('dialog[open]')) return;
      // A shortcut in the remote editor must not open a hidden local control.
      if (event.ctrlKey && event.altKey && !event.metaKey && event.key.toLowerCase() === 'c') {
        event.preventDefault();
        event.stopImmediatePropagation();
        return;
      }
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
        event.preventDefault();
        event.stopImmediatePropagation();
        search();
      }
    };
    window.addEventListener('keydown', keys, true);
    onCleanup(() => window.removeEventListener('keydown', keys, true));
  });
  return <><StudioShell {...props} remoteActive={!!hub.active()}
    onOpenTaskBoard={tasks.display}
    actions={<SessionSources.Provider value={sources}>{props.actions}</SessionSources.Provider>}
    sidebar={<SessionSources.Provider value={sources}>{props.sidebar}</SessionSources.Provider>}
    remotePages={remoteNavigation(hub)}
    sidebarCloseRequest={(props.sidebarCloseRequest || 0) + hub.collapsed()}
    onInspectorVisibility={v => props.onInspectorVisibility?.(!hub.active() && v)}
    remote={{
      get body() { return <SiteViews hub={hub} onCreate={project} onTaskBoard={tasks.display}/>; },
      get reveal() { return openRequest(); },
      get canCreate() { return !!hub.selected()?.data && !hub.navigating() && !hub.reconnecting(); },
      start, search
    }}
    onOpenBrowser={openDesktopBrowser} nativeTools={<ComputerUsePanel/>}
    onThemeChange={theme => {
      hub.theme(theme === 'dark');
      void desktop?.setTheme?.(theme).catch(() => console.warn('未能同步窗口主题'));
    }}
    commandTrigger={<button type="button" class="studio-command-trigger" onClick={props.onCommandPalette}
      aria-label="搜索" data-hint="打开全局命令面板 (⌘K)"><StudioGlyph name="search"/></button>}/>
    <Show when={tasks.visible()}>
      <Suspense><TaskBoard jobsOnly overview={tasks.board}/></Suspense>
    </Show>
  </>;
}
