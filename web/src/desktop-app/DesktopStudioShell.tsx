import { createSignal, createEffect, on, onCleanup, onMount } from 'solid-js';
import { createWorkbench } from './workbench';
import { Locations, RemoteBody, RemoteRail, RemoteTitle, RemoteTree } from './Workspaces';
import StudioShell from '../components/StudioShell';
import type { StudioShellProps } from '../components/studioControls';
import { openDesktopBrowser } from './browserTabs';
import ComputerUsePanel from './ComputerUsePanel';
import { StudioGlyph } from '../components/StudioGlyph';
import { desktop } from './bridge';

export default function DesktopStudioShell(props: StudioShellProps) {
  const hub = createWorkbench();
  const [searching, setSearch] = createSignal(false);
  const [adding, add] = createSignal(false);
  const [openRequest, ask] = createSignal(0);
  const [closeRequest, hide] = createSignal(0);
  const close = () => setSearch(false);
  const search = () => {
    if (!searching()) ask(n => n + 1);
    setSearch(value => !value);
  };
  const project = () => { close(); add(true); ask(n => n + 1); };
  const start = () => {
    const v = hub.view();
    if (v) { close(); void hub.create(hub.active(), v.project); }
    else project();
  };
  createEffect(on([hub.active, hub.collapsed], () => { close(); add(false); }));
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
  return <StudioShell {...props} remoteActive={!!hub.active()}
    sidebarCloseRequest={(props.sidebarCloseRequest || 0) + hub.collapsed() + closeRequest()}
    onInspectorVisibility={v => props.onInspectorVisibility?.(!hub.active() && v)}
    remote={{
      get locations() { return <Locations hub={hub} search={search} searching={searching()}/>; },
      get tree() { return <RemoteTree hub={hub} shell={props} adding={adding()} add={add} searching={searching()} close={close}/>; },
      get title() { return <RemoteTitle hub={hub} localStatus={props.status}/>; },
      get rail() { return <RemoteRail hub={hub} close={() => hide(n => n + 1)}/>; },
      get body() { return <RemoteBody hub={hub} shell={props} add={project}/>; },
      get searching() { return searching(); }, get reveal() { return openRequest(); },
      get canCreate() { return !!hub.selected()?.data && !hub.navigating(); },
      start, search
    }}
    onOpenBrowser={openDesktopBrowser} nativeTools={<ComputerUsePanel/>}
    onThemeChange={theme => void desktop?.setTheme?.(theme).catch(() => console.warn('未能同步窗口主题'))}
    commandTrigger={<button type="button" class="studio-command-trigger" onClick={props.onCommandPalette}
      aria-label="搜索" data-hint="打开全局命令面板 (⌘K)"><StudioGlyph name="search"/></button>}/>;
}
