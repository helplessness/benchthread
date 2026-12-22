import { afterEach, expect, it, vi } from 'vitest';
import { createAccountSession } from './accountSession';
import { sessionStore } from './session';

afterEach(() => vi.unstubAllGlobals());

it('keeps the current session on reload and clears it on explicit login even if another tab bound the same scope', () => {
  const scope = 'member:lab';
  vi.stubGlobal('localStorage', { getItem: () => scope, setItem: () => {} });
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
  account.leave();
  expect(account.user()).toBeNull();
  expect(sessionStore.currentSessionId()).toBeNull();
});

it('binds only an active desktop owner to the local surface and never to browser login', () => {
  vi.stubGlobal('localStorage', {getItem: () => null, setItem: () => {}});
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
  desktop.leave();
});
