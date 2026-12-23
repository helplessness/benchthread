import { createRoot } from 'solid-js';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { createWorkbench } from './workbench';

const station = vi.hoisted(() => vi.fn());
vi.mock('./bridge', () => ({ desktop: { siteAccount: station } }));

const site = { id: 'home', alias: 'campus', origin: 'https://campus.test', binding: 'a', instance: 'i',
  subject: { email: 'a@test', tenant: 't' }, status: 'online', validUntil: Date.now() + 300000 };
const item = { session_id: 'one', workspace_id: 'work', generation: 1, title: 'one', running: true };
const index = { projects: [{ ...item, sessions: [item] }] };
const detail = { ...item, draft: { text: '', revision: 0, draft_id: 'd' }, chat_version: 'v', page: 'h', models: [],
  messages: [{ id: 'm', role: 'user', text: 'message' }], before: null, model: '' };
const reply = (workspace?: unknown) => ({ sites: [site], workspace });

async function opened() {
  const hub = createRoot(() => createWorkbench());
  await hub.sync();
  await hub.open(site.id, item);
  expect(hub.view()?.detail.session_id).toBe('one');
  hub.replace(hub.view()!, { text: 'unsent', dirty: true });
  return hub;
}
const timeout = { error: 'timeout', retryable: true };

describe('workspace connection recovery', () => {
  beforeEach(() => {
    station.mockReset().mockImplementation(async ({ action, command }) =>
      reply(action === 'workspace' ? command ? { ...detail } : index : undefined));
  });

  it('keeps an already opened session on timeout and coalesces retries into owner reads', async () => {
    const h = await opened();
    station.mockResolvedValueOnce(timeout);
    await h.read(h.view()!);
    expect(h.reconnecting()).toBe(true);
    expect(h.view()?.detail.messages[0].text).toBe('message');
    expect(h.editor()?.text).toBe('unsent');
    station.mockClear();
    await h.create(site.id, item);
    station.mockResolvedValueOnce(reply(index)).mockResolvedValueOnce(reply({ ...detail, unchanged: true, messages: [] }));
    await Promise.all([h.reconnect(site.id), h.reconnect(site.id)]);
    expect(h.view()?.detail.messages[0].text).toBe('message');
    expect(h.editor()?.text).toBe('unsent');
    expect(h.reconnecting()).toBe(false);
    expect(station.mock.calls.map(([arg]) => arg.command?.action || arg.action)).toEqual(['workspace', 'read']);
  });

  it('recovers the selected session after an offline account check, never after a binding change', async () => {
    const h = await opened();
    station.mockResolvedValueOnce({ sites: [{ ...site, status: 'offline', retryable: true }] });
    await h.sync();
    expect(h.reconnecting()).toBe(true);
    expect(h.editor()?.text).toBe('unsent');
    await h.reconnect(site.id);
    expect(h.reconnecting()).toBe(false);
    const old = h.view()!;
    station.mockResolvedValueOnce({ sites: [{ ...site, binding: 'b' }] });
    await h.sync();
    expect(h.editOf(old)).toBeUndefined();
    expect(h.view()).toBeUndefined();
  });

  it.each([401, 403, 404, 409, undefined])('does not keep the view on denial or unverified identity %s', async status => {
    const h = await opened();
    station.mockResolvedValueOnce({ error: 'denied', status });
    await h.read(h.view()!);
    expect(h.view()).toBeUndefined();
    expect(h.reconnecting()).toBe(false);
  });

  it('never reopens a session after the user has returned to local', async () => {
    const h = await opened();
    station.mockResolvedValueOnce(timeout);
    await h.read(h.view()!);
    const started = h.reconnect(site.id);
    h.local();
    await started;
    expect(h.active()).toBe('');
    expect(h.view()).toBeUndefined();
  });
});
