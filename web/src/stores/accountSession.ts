import { namedSite, siteUser, siteScope } from '../siteSession';
import { batch, createMemo, createSignal, onMount } from 'solid-js';
import { getCurrentUser, type AuthUser } from '../api/auth';
import { resetSessionRequestCache } from '../api/sessions';
import { bindDesktopEditor } from './desktopDraft';
import { sessionStore } from './session';

export function createAccountSession(surface: 'desktop' | 'web' = 'web') {
  const [user, setUser] = createSignal<AuthUser | null>(null);
  const [checking, setChecking] = createSignal(true);
  const [failed, setFailed] = createSignal(false);
  const scope = createMemo(() => {
    const current = user();
    return current ? siteScope() || `${current.user_id}:${current.tenant_id}` : '';
  });

  function bindUser(next: AuthUser, freshLogin: boolean) {
    if (surface === 'desktop') {
      if (next.desktop_default !== true || next.tenant_id !== 'local' || next.tenant_status !== 'active'
          || next.role !== 'owner' || !/^local-[a-f0-9]{32}$/.test(next.user_id)) {
        throw Error('无法确认本机身份');
      }
    } else if (next.desktop_default) {
      throw Error('请从桌面工作台打开本机工作区');
    }
    batch(() => {
      bindDesktopEditor(next.desktop_default ? 'desktop/' + next.user_id + ':' + next.tenant_id : '');
      if (sessionStore.bindIdentityScope(siteScope() || `${next.user_id}:${next.tenant_id}`, freshLogin)) {
        resetSessionRequestCache();
      }
      setUser(next);
    });
  }

  function leave() {
    batch(() => {
      bindDesktopEditor('');
      setUser(null);
      resetSessionRequestCache();
      sessionStore.setSessions([]);
      sessionStore.clearCurrentSession();
    });
  }

  onMount(async () => {
    try {
      const current = namedSite ? siteUser() : await getCurrentUser();
      if (current) bindUser(current, false);
    } catch (error) {
      setFailed(true);
      console.error('Failed to initialize auth state:', error);
    } finally {
      setChecking(false);
    }
  });

  return {
    user, scope, checking, failed, leave,
    enter: (next: AuthUser) => bindUser(next, true),
    passwordSaved: () => setUser(current => current && { ...current, password_mode: 'change' }),
  };
}
