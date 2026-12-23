import { afterEach, expect, it, vi } from 'vitest';

async function page(installed = false) {
  vi.resetModules();
  vi.useFakeTimers();
  const post = vi.fn();
  const reload = vi.fn();
  const response = vi.fn(async (path: string) => {
    if (path === '/api/auth/context') return Response.json({
      site: true, instance_id: 'lab', csrf_token: 'csrf', user: { instance_id: 'lab', context_version: 'before' },
    });
    if (path === '/api/auth/me') return Response.json({}, { status: 401 });
    return Response.json({ ok: true });
  });
  vi.stubGlobal('document', {
    querySelector: (name: string) => ({ getAttribute: () => installed && name.includes('tcode-studio') ? 'http://127.0.0.1:30101' : '1' }), addEventListener: vi.fn(),
    documentElement: { style: {}, dataset: {} }, body: { inert: false },
  });
  vi.stubGlobal('window', { parent: installed ? {postMessage:post} : undefined, addEventListener: vi.fn(), setInterval, setTimeout, clearTimeout, fetch: response });
  vi.stubGlobal('location', { origin: 'https://lab.test', href: 'https://lab.test/', reload });
  vi.stubGlobal('sessionStorage', { setItem: vi.fn() });
  vi.stubGlobal('BroadcastChannel', class { postMessage = post; close = vi.fn(); });
  const session = await import('./siteSession');
  await session.startSite();
  return { ...session, reload, post, response };
}

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it('keeps the same desktop editor active during an outage and never queues a write', async () => {
  const { post, response, reload } = await page(true);
  response.mockRejectedValue(new TypeError('offline'));
  await vi.advanceTimersByTimeAsync(65000);
  expect(post.mock.calls).toEqual([[{ kind: 'unreachable' }, 'http://127.0.0.1:30101']]);
  expect(document.body.inert).toBe(false);
  expect(document.documentElement.style.visibility).not.toBe('hidden');
  await expect(window.fetch('/api/v1/workbench', {method: 'POST'})).rejects.toThrow(/连接正在恢复/);
  response.mockImplementation(async () => Response.json({ user: { context_version: 'before' } }));
  await vi.advanceTimersByTimeAsync(3000);
  expect(response.mock.calls.some(args => args[0] === '/api/v1/workbench')).toBe(false);
  expect(document.body.inert).toBe(false);
  expect(reload).not.toHaveBeenCalled();
  expect((await window.fetch('/api/v1/workbench',{method:'POST'})).ok).toBe(true);
  response.mockImplementation(async () => Response.json({}, {status:401}));
  await vi.advanceTimersByTimeAsync(26000);
  expect(post).toHaveBeenLastCalledWith({kind:'retired'},'http://127.0.0.1:30101');
  expect(document.documentElement.style.visibility).toBe('hidden');
  expect(reload).not.toHaveBeenCalled();
});
it('shields an expired page without cancelling the switch response or replaying writes', async () => {
  const { changeSiteSession, reload, post, response } = await page();
  let finish!: () => void;
  const gate = new Promise<void>(resolve => { finish = resolve; });
  const action = changeSiteSession(async () => {
    await window.fetch('/api/tenants/lab/switch', { method: 'POST' });
    await gate;
  });
  await expect(window.fetch('/api/tasks', { method: 'POST' })).rejects.toThrow();
  await expect(changeSiteSession(async () => undefined)).rejects.toThrow();
  expect((await window.fetch('/api/auth/me')).status).toBe(401);
  expect(document.body.inert).toBe(true);
  expect(reload).not.toHaveBeenCalled();
  await expect(window.fetch('/api/tasks')).rejects.toThrow();
  finish();
  await action;
  expect(response.mock.calls.map(([path]) => path)).toEqual(['/api/auth/context', '/api/tenants/lab/switch', '/api/auth/me']);
  expect(reload).toHaveBeenCalledTimes(1);
  expect(post).toHaveBeenCalledWith('changed');
});

it('rechecks without broadcasting success when the switch itself expires', async () => {
  const { changeSiteSession, reload, post, leavePage } = await page();
  await expect(changeSiteSession(async () => {
    leavePage(false);
    throw Error('expired');
  })).rejects.toThrow('expired');
  expect(reload).toHaveBeenCalledTimes(1);
  expect(post).not.toHaveBeenCalled();
});

it('ends a stalled transition and does not revive it on a late reply', async () => {
  const { changeSiteSession, reload, post, leavingSite } = await page();
  let finish!: () => void;
  const action = changeSiteSession(() => new Promise<void>(resolve => { finish = resolve; }));
  vi.advanceTimersByTime(30000);
  expect(leavingSite()).toBe(true);
  finish();
  await action;
  expect(reload).toHaveBeenCalledTimes(1);
  expect(post).not.toHaveBeenCalled();
});

it('does not delay revocation on an ordinary tab or after a rejected form', async () => {
  const { changeSiteSession, reload, post } = await page();
  await expect(changeSiteSession(async () => { throw Error('invalid'); })).rejects.toThrow('invalid');
  expect(reload).not.toHaveBeenCalled();
  await window.fetch('/api/auth/me');
  expect(reload).toHaveBeenCalledTimes(1);
  expect(post).not.toHaveBeenCalled();
});
