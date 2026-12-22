import { ClientPlatformContext, webPlatform } from '../clientPlatform';
import { createSignal, lazy, Show, Suspense } from 'solid-js';
import { changeSiteSession, contextChanged, namedSite, siteUser } from '../siteSession';
import SiteAccess, { approving } from './SiteAccess';
import SiteManagement from './SiteManagement';
import App from '../App';
import { login, logout } from '../api/auth';
import { createAccountSession } from '../stores/accountSession';
import AccountMenu from '../components/AccountMenu';
import LoginForm from '../components/LoginForm';
import { AppLoading, LazyPanelFallback } from '../components/WorkspaceLoading';
import { createSettingsWindow } from '../components/SettingsWindow';
import StudioShell from '../components/StudioShell';

const TenantManagementPanel = lazy(() => import('../components/TenantManagementPanel'));

export default function WebApp() {
  const [changed, setChanged] = createSignal(namedSite && contextChanged());
  if (namedSite && (approving() || !siteUser()?.tenant_id)) return <><Show when={changed()}><p role="status" class="site-notice">此页面的登录状态已变化，请重新核对账号和空间。<button onClick={() => setChanged(false)}>知道了</button></p></Show><SiteAccess /></>;
  const session = createAccountSession();
  const [email, setEmail] = createSignal('admin@example.com');
  const [manageTenants, setManageTenants] = createSignal(false);
  const inactive = () => session.user()?.tenant_status === 'inactive';

  async function signOut() {
    if (namedSite) return changeSiteSession(logout);
    await logout();
    setEmail(session.user()?.email || email());
    setManageTenants(false);
    session.leave();
  }
  const { openSettings, SettingsWindow } = createSettingsWindow(
    () => session.user()?.password_mode ? session.user()! : undefined, session.passwordSaved,
  );
  return <ClientPlatformContext.Provider value={webPlatform}>
    <Show when={changed()}><p role="status" class="site-notice">此页面的账号或空间已变化，请核对后再继续。<button onClick={() => setChanged(false)}>知道了</button></p></Show>
    <Show when={!session.checking()} fallback={<AppLoading label="正在确认登录状态…"/>}>
    <Show when={session.scope()} keyed fallback={<LoginForm initialEmail={email()} onSubmit={async (address, password) => session.enter(await login(address, password))}/>}>
      {_scope => <>
        <Show when={!inactive()}>
          <App Shell={StudioShell} user={session.user()!}
            accountMenu={<AccountMenu identity={session.user()!.email || session.user()!.user_id} managementLabel={namedSite ? "账号与空间" : "账号与租户"}
              onManage={() => setManageTenants(true)} onLogout={signOut}/>}
            openSettings={openSettings} SettingsWindow={SettingsWindow}/>
        </Show>
        <Show when={namedSite && manageTenants()}>
          <SiteManagement close={() => setManageTenants(false)} />
        </Show>
        <Show when={!namedSite && (inactive() || manageTenants())}>
          <Suspense fallback={<LazyPanelFallback/>}><TenantManagementPanel currentUser={session.user()!}
            onClose={() => setManageTenants(false)} onTenantSwitched={user => {
              setManageTenants(false);
              session.enter(user);
            }}/></Suspense>
        </Show>
      </>}
    </Show>
  </Show></ClientPlatformContext.Provider>;
}
