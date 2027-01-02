import { createSignal, lazy, onCleanup, onMount, Show, Suspense, type Accessor } from 'solid-js';
import { mobileBack } from '../mobile/browserLayout';
import type { AuthUser } from '../api/auth';
import type { SettingsSection } from '../utils/settingsSections';
import { LazyPanelFallback, PanelBoundary } from './WorkspaceLoading';

const SettingsWorkspace = lazy(() => import('./SettingsWorkspace'));

export function createSettingsWindow(account: Accessor<AuthUser | undefined>, onPasswordSaved: () => void) {
  const [section, setSection] = createSignal<SettingsSection>('general');
  const [opened, setOpened] = createSignal(false);
  function openSettings(next?: SettingsSection) {
    if (next) setSection(next);
    setOpened(true);
  }
  const openRsi = () => openSettings('rsi');
  const openResearch = () => openSettings('research');
  onMount(() => window.addEventListener('tcode:open-research-settings', openResearch));
  onCleanup(() => window.removeEventListener('tcode:open-research-settings', openResearch));
  onMount(() => window.addEventListener('tcode:open-rsi', openRsi));
  onCleanup(() => window.removeEventListener('tcode:open-rsi', openRsi));
  function SettingsDialog(props: { workspaceId?: string; onOpenTasks?:()=>void }) {
    let dialog!: HTMLDialogElement;
    onMount(() => {
      dialog.showModal();
      document.body.classList.add('settings-dialog-open');
    });
    onCleanup(() => {
      dialog.close();
      document.body.classList.remove('settings-dialog-open');
    });
    const close = () => setOpened(false);
    mobileBack(() => true, close);
    return <dialog class="tcode-settings-window" aria-label="设置" ref={dialog}
      onKeyDown={event => event.stopPropagation()}
      onCancel={event => { event.preventDefault(); close(); }}>
      <header><button type="button" aria-label="关闭设置窗口" onClick={close}>
        <svg width="17" height="17" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" fill="none" aria-hidden="true"><path d="M5 5l14 14M19 5 5 19"/></svg>
      </button></header>
      <div><PanelBoundary><Suspense fallback={<LazyPanelFallback/>}><SettingsWorkspace initialSection={section()} workspaceId={props.workspaceId}
        onOpenTasks={props.onOpenTasks && (()=>{close();props.onOpenTasks?.();})}
        onOpenResearch={()=>{close();window.dispatchEvent(new Event('tcode-open-research-center'));}}
        account={account()} onPasswordSaved={onPasswordSaved}/></Suspense></PanelBoundary></div>
    </dialog>;
  }
  function SettingsWindow(props: { workspaceId?: string; onOpenTasks?:()=>void }) {
    return <Show when={opened()}><SettingsDialog workspaceId={props.workspaceId} onOpenTasks={props.onOpenTasks}/></Show>;
  }
  return { openSettings, SettingsWindow };
}
