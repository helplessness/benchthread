import { Show } from 'solid-js';
import App from '../App';
import { ClientPlatformContext } from '../clientPlatform';
import { desktopPlatform } from './desktopPlatform';
import { createAccountSession } from '../stores/accountSession';
import { AppLoading } from '../components/WorkspaceLoading';
import { createSettingsWindow } from '../components/SettingsWindow';
import DesktopStudioShell from './DesktopStudioShell';
import DesktopAccountActions from './DesktopAccountActions';

export default function DesktopApp() {
  const session = createAccountSession('desktop');
  const { openSettings, SettingsWindow } = createSettingsWindow(() => session.user() || undefined, session.passwordSaved);

  return <ClientPlatformContext.Provider value={desktopPlatform}><Show when={!session.checking()} fallback={<AppLoading label="正在打开本机工作区…"/>}>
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
