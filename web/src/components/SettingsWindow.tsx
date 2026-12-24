import { createSignal, lazy, onCleanup, onMount, Show, Suspense, type Accessor } from 'solid-js';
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
  onMount(() => window.addEventListener('tcode:open-rsi', openRsi));
  onCleanup(() => window.removeEventListener('tcode:open-rsi', openRsi));
  function SettingsDialog(props: { workspaceId?: string }) {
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
    return <dialog class="tcode-settings-window" aria-label="设置" ref={dialog}
      onKeyDown={event => event.stopPropagation()}
      onCancel={event => { event.preventDefault(); close(); }}>
      <header><b>设置</b><button aria-label="关闭设置窗口" onClick={close}>×</button></header>
      <div><PanelBoundary><Suspense fallback={<LazyPanelFallback/>}><SettingsWorkspace initialSection={section()} workspaceId={props.workspaceId}
        account={account()} onPasswordSaved={onPasswordSaved}/></Suspense></PanelBoundary></div>
    </dialog>;
  }
  function SettingsWindow(props: { workspaceId?: string }) {
    return <Show when={opened()}><SettingsDialog workspaceId={props.workspaceId}/></Show>;
  }
  return { openSettings, SettingsWindow };
}
