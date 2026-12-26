import { createSignal, createEffect, lazy, on, onCleanup, onMount, Show, Suspense } from 'solid-js';
import { createTaskOverview } from './taskOverview';
import { registerReminders, removeReminder, type TaskReminder } from './notifications';
import { createWorkbench, usable, where } from './workbench';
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
import { composerDrafts } from '../stores/composer';
import { confirmAction } from '../components/FeedbackDialog';

const TaskBoard = lazy(() => import('../components/SymphonyWorkspace'));

export default function DesktopStudioShell(props: StudioShellProps) {
  const hub = createWorkbench((): void => tasks.display());
  const tasks = createTaskOverview(hub, () => props.identity, id => props.onOpenLocalSession?.(id));
  const [expanded, expand] = createSignal(true);
  const [reminders, setReminders] = createSignal<TaskReminder[]>([]);
  onCleanup(registerReminders((id, reminder) => setReminders(previous => {
    const next = previous.filter(item => item.id !== id);
    if (reminder) next.push(reminder);
    return next;
  })));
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
    const check = (event: Event) => {
      if (composerDrafts.volatileInput() || hub.frames().some(frame => frame.unsent)) event.preventDefault();
    };
    const confirm = (event: Event) => {
      const prompts = (event as CustomEvent<Promise<boolean>[]>).detail;
      const prior = document.activeElement;
      const frame = prior instanceof HTMLIFrameElement && hub.frames().find(f => f.window === prior.contentWindow);
      prompts.push(confirmAction('退出会丢失尚未保存的输入和附件选择。已提交的站点任务会继续运行。', {
        title: '还有内容未发送，确定退出吗？', confirmLabel: '放弃并退出',
      }).then(quit => {
        if (!quit && (document.activeElement === document.body || document.activeElement === prior)) {
          if (frame && frame.ready && hub.frameFor(hub.selected()?.site) === frame && !hub.selected()?.locked)
            frame.window?.postMessage({ kind: 'restore-input' }, frame.url);
          else if (prior instanceof HTMLTextAreaElement && prior.isConnected) prior.focus({ preventScroll: true });
        }
        return quit;
      }));
    };
    window.addEventListener('tcode-check-input', check);
    window.addEventListener('tcode-confirm-quit', confirm);
    window.addEventListener('keydown', keys, true);
    onCleanup(() => {
      window.removeEventListener('tcode-check-input', check);
      window.removeEventListener('tcode-confirm-quit', confirm);
      window.removeEventListener('keydown', keys, true);
    });
  });
  // A fallback notification must not intercept a file tab in the site frame.
  const Reminder = () => <Show when={!hub.opening() && !hub.failedTask() && !tasks.visible() && reminders()[0]}>{notice => {
    const title = () => `${notice().count} 项${notice().remote ? '站点' : '本机'}任务已结束，点击查看`;
    return <div class="wb-reminder" role="status">
      <button type="button" aria-label={title()} data-hint={title()} onClick={() => {
        const task = notice(); removeReminder(task.id); task.open();
      }}>
        <StudioGlyph name="bell" size={15}/><span>{notice().count > 9 ? '9+' : notice().count}</span>
      </button>
      <button type="button" aria-label="关闭任务提醒" data-hint="" onClick={() => removeReminder(notice().id)}>
        <StudioGlyph name="close" size={13}/>
      </button>
    </div>;
  }}</Show>;
  const Feedback = () => <>
    <Show when={!tasks.visible() && hub.failedTask()}>{target => {
      const group = () => hub.section(target().site.id);
      const available = () => {
        const g = group();
        return g && !g.locked && !g.recovery && usable(g.site) && g.site.binding === target().site.binding;
      };
      return <div class="wb-feedback wb-opening" role="status">
        暂时无法打开{where(target().site)}的任务
        <button type="button" disabled={!available()} onClick={() => void hub.retryOpen()}>重试打开</button>
        <button type="button" aria-label="关闭提示" onClick={() => hub.setNote('')}><StudioGlyph name="close" size={14}/></button>
      </div>;
    }}</Show>
    <Show when={hub.opening()}>{id =>
      <div class="wb-feedback wb-opening" role="status">
        正在打开{hub.section(id())?.site && where(hub.section(id())!.site)}…
        <button type="button" onClick={() => hub.cancelOpen(id())}>取消打开</button>
      </div>
    }</Show>
  </>;
  return <><StudioShell {...props} remoteActive={!!hub.active()}
    onOpenTaskBoard={tasks.display} taskReminder={<Reminder/>}
    actions={<SessionSources.Provider value={sources}>{props.actions}</SessionSources.Provider>}
    sidebar={<SessionSources.Provider value={sources}>{props.sidebar}</SessionSources.Provider>}
    remotePages={remoteNavigation(hub)}
    sidebarCloseRequest={(props.sidebarCloseRequest || 0) + hub.collapsed()}
    onInspectorVisibility={v => props.onInspectorVisibility?.(!hub.active() && v)}
    remote={{
      get body() { return <>
        <SiteViews hub={hub} onCreate={project} onTaskBoard={tasks.display}/>
        <Feedback/>
      </>; },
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
