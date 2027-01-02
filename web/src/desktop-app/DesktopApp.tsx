import { createSignal, onCleanup, Show } from 'solid-js';
import App from '../App';
import { ClientPlatformContext } from '../clientPlatform';
import { desktopPlatform } from './desktopPlatform';
import { createAccountSession } from '../stores/accountSession';
import { AppLoading } from '../components/WorkspaceLoading';
import { createSettingsWindow } from '../components/SettingsWindow';
import DesktopStudioShell from './DesktopStudioShell';
import DesktopAccountActions from './DesktopAccountActions';
import { desktop } from './bridge';
import { restoreTaskReceipts } from './taskHistory';

export default function DesktopApp() {
  const session = createAccountSession('desktop');
  const [ready, setReady] = createSignal(false);
  const receipts = restoreTaskReceipts(desktop).catch(() => undefined);
  void receipts.then(() => setReady(true));
  onCleanup(() => { void receipts.then(dispose => dispose?.()); });
  const { openSettings, SettingsWindow } = createSettingsWindow(() => session.user() || undefined, session.passwordSaved);

  // A preview deep link only opens the page. It conveys no account, choice or authorization.
  if (typeof window !== 'undefined' && window.location.search === '?settings=models') {
    openSettings('models');
    window.history.replaceState(window.history.state, '', window.location.pathname);
  }

  return <ClientPlatformContext.Provider value={desktopPlatform}><Show when={!session.checking() && ready()} fallback={<AppLoading label="正在打开本机工作区…"/>}>
    <Show when={session.user()?.desktop_default && session.scope()} keyed fallback={
      <div role="alert" class="settings-page">
        <h2>暂时无法打开本机工作区</h2>
        <p>请检查本机服务和运行目录。重新连接会保留现有资料。</p>
        <button class="settings-save" onClick={() => window.location.reload()}>重新连接</button>
      </div>}>
      {_scope => <App Shell={DesktopStudioShell} user={session.user()!}
        accountMenu={<DesktopAccountActions onOpenSettings={() => openSettings('account')}/>}
        openSettings={openSettings} SettingsWindow={SettingsWindow}/>}
    </Show>
  </Show></ClientPlatformContext.Provider>;
}
