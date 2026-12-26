import { afterEach, expect, it, vi } from 'vitest';
import { createAccountSession } from './accountSession';
import { sessionStore } from './session';

afterEach(() => vi.unstubAllGlobals());

function installStorage(scope?: string) {
  const values = new Map<string, string>();
  if (scope) values.set('tcode_agent_identity_scope', scope);
  vi.stubGlobal('localStorage', {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => values.set(key, value),
    removeItem: (key: string) => values.delete(key),
  });
}

it('keeps the current session on reload and clears it on explicit login even if another tab bound the same scope', () => {
  const scope = 'member:lab';
  installStorage(scope);
  sessionStore.setCurrentSessionId('prior-session');
  expect(sessionStore.bindIdentityScope(scope)).toBe(false);
  expect(sessionStore.currentSessionId()).toBe('prior-session');

  const account = createAccountSession();
  account.enter({user_id: 'member', tenant_id: 'lab', email: 'member@example.test'});
  expect(account.user()?.tenant_id).toBe('lab');
  expect(sessionStore.currentSessionId()).toBeNull();

  sessionStore.setCurrentSessionId('current-session');
  account.passwordSaved();
  expect(account.user()?.password_mode).toBe('change');
  expect(sessionStore.currentSessionId()).toBe('current-session');
  localStorage.setItem('tcode_agent_current_session', 'current-session');
  account.leave();
  expect(localStorage.getItem('tcode_agent_current_session')).toBeNull();
  expect(account.user()).toBeNull();
  expect(sessionStore.currentSessionId()).toBeNull();
});

it('binds only an active desktop owner to the local surface and never to browser login', () => {
  installStorage();
  const user = {user_id: 'local-' + 'a'.repeat(32), email: '', role: 'owner', tenant_id: 'local',
    tenant_status: 'active' as const, desktop_default: true};
  const desktop = createAccountSession('desktop');
  expect(() => createAccountSession().enter(user)).toThrow();
  for (const other of [
    {desktop_default: false}, {tenant_id: 'other'}, {user_id: 'other'},
    {tenant_status: 'inactive' as const}, {role: 'member'},
  ]) expect(() => desktop.enter({...user, ...other})).toThrow();
  expect(desktop.user()).toBeNull();
  desktop.enter(user);
  expect(desktop.user()).toEqual(user);
  localStorage.setItem('tcode_agent_current_session', 'local-session');
  desktop.leave();
  expect(localStorage.getItem('tcode_agent_current_session')).toBeNull();
});
