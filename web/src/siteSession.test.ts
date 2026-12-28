import { afterEach, expect, it, vi } from 'vitest';

async function page(installed = false, anonymous = false) {
  vi.resetModules();
  vi.useFakeTimers();
  const post = vi.fn();
  const reload = vi.fn();
  const response = vi.fn(async (path: string, _init?: RequestInit) => {
    if (path === '/api/auth/context') return Response.json({
      site: true, instance_id: 'lab', csrf_token: 'csrf', user: anonymous ? undefined : { instance_id: 'lab', context_version: 'before' },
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

it('waits for a single identity check when two readers resume after a missed heartbeat', async () => {
  const { resumeInstalledPage, response } = await page(true);
  response.mockRejectedValueOnce(new TypeError('offline'));
  await vi.advanceTimersByTimeAsync(25_000);
  let finish!: (r: Response) => void;
  response.mockImplementationOnce(() => new Promise<Response>(resolve => { finish = resolve; }));
  const results: boolean[] = [];
  const first = resumeInstalledPage().then(ok => results.push(ok));
  const second = resumeInstalledPage().then(ok => results.push(ok));
  await vi.advanceTimersByTimeAsync(10);
  expect(results).toEqual([]);
  finish(Response.json({user:{context_version:'before'}}));
  await Promise.all([first, second]);
  expect(results).toEqual([true,true]);
  expect(response.mock.calls.map(([url])=>url)).toEqual(['/api/auth/context','/api/auth/me','/api/auth/me']);
});

it.each([false, true])('a read-only manifest resumes only under the same installed identity (rotated=%s)', async changed => {
  const { response, post, reload } = await page(true);
  const { fileSession } = await import('./api/space');
  vi.stubGlobal('fetch', window.fetch);
  const client = fileSession('project',{site:'',binding:'',label:'lab',account:'a',tenant:'t',origin:'https://lab.test'}, false);
  response.mockResolvedValueOnce(Response.json({binding:'B'}));
  await client.open();
  response.mockRejectedValueOnce(new TypeError('offline'));
  await vi.advanceTimersByTimeAsync(25_000);
  expect(post).toHaveBeenCalledWith({kind:'unreachable'},'http://127.0.0.1:30101');
  await expect(client.remove({version:'v'})).rejects.toMatchObject({name:'NetworkError'});
  response.mockResolvedValueOnce(Response.json({user:{context_version:changed?'other':'before'}}));
  const ref = {bundle_id:'bundle',version:'v'};
  response.mockResolvedValueOnce(Response.json({ref}));
  const lookup = client.info(ref);
  if (changed) {
    await expect(lookup).rejects.toBeDefined();
    expect(post).toHaveBeenLastCalledWith({kind:'retired'},'http://127.0.0.1:30101');
  } else {
    await expect(lookup).resolves.toEqual({ref});
    const last = response.mock.calls[response.mock.calls.length-1][1]!;
    expect(JSON.parse(String(last.body))).toEqual({ref,binding:'B'});
  }
  expect(response.mock.calls.map(([p])=>p)).toEqual(['/api/auth/context','/api/v1/space/open',
    '/api/auth/me','/api/auth/me',...(changed?[]:['/api/v1/space/stat'])]);
  expect(reload).not.toHaveBeenCalled();
  client.close();
});

it('renews an old anonymous form before a single login attempt without reloading on rejection', async () => {
  const { changeSiteSession, response, reload } = await page(false, true);
  response.mockResolvedValueOnce(Response.json({site: true, instance_id: 'lab', csrf_token: 'new'}));
  await expect(changeSiteSession(async () => {
    await window.fetch('/api/auth/login', { method: 'POST' });
    throw Error('incorrect');
  })).rejects.toThrow('incorrect');
  expect(response.mock.calls.map(row => row[0])).toEqual(['/api/auth/context','/api/auth/context','/api/auth/login']);
  const request = response.mock.calls[2] as unknown as [string, RequestInit];
  expect(new Headers(request[1].headers).get('X-TCode-CSRF')).toBe('new');
  expect(reload).not.toHaveBeenCalled();
});

it.each([{ instance_id: 'new' }, { instance_id: 'lab', user: { user_id: 'another' } }])(
  'does not send credentials after the signed-out page changes origin identity or account', async state => {
    const { changeSiteSession, response, reload } = await page(false, true);
    response.mockResolvedValueOnce(Response.json({site:true, ...state, csrf_token:'new'}));
    const login = vi.fn();
    await expect(changeSiteSession(login)).rejects.toThrow('登录状态已变化');
    expect(login).not.toHaveBeenCalled();
    expect(reload).toHaveBeenCalledTimes(1);
  });

it('allows a slow desktop identity read to finish before the next heartbeat and still retires a revoked session', async () => {
  const { post, response, reload } = await page(true);
  const timeout = vi.spyOn(AbortSignal, 'timeout').mockImplementation(ms => {
    const ctrl = new AbortController();
    setTimeout(() => ctrl.abort(), ms);
    return ctrl.signal;
  });
  try {
    response.mockImplementationOnce((path, init) => new Promise<Response>((resolve, reject) => {
      expect(path).toBe('/api/auth/me');
      init?.signal?.addEventListener('abort', () => reject(new Error('timeout')), { once: true });
      setTimeout(() => resolve(Response.json({ user: { context_version: 'before' } })), 19000);
    }));
    await vi.advanceTimersByTimeAsync(25000 + 19500);
    expect(post).not.toHaveBeenCalled();
    expect(response.mock.calls.map(([path]) => path)).toEqual(['/api/auth/context', '/api/auth/me']);
    await vi.advanceTimersByTimeAsync(5500);
    expect(post).toHaveBeenCalledExactlyOnceWith({kind: 'retired'}, 'http://127.0.0.1:30101');
    expect(reload).not.toHaveBeenCalled();
  } finally {
    timeout.mockRestore();
  }
});

it.each([true, false])('bounds file and App discovery reads without shortening the desktop transport (%s)', async installed => {
  await page(installed);
  const { readSite } = await import('./api/space');
  const { discoverJobApp } = await import('./api/jobApp');
  const timeout = vi.spyOn(AbortSignal, 'timeout');
  try {
    const signal = new AbortController().signal;
    await readSite(signal, async () => 'ok');
    const probe = vi.fn().mockResolvedValue(Response.json({}));
    vi.stubGlobal('fetch', probe);
    await discoverJobApp('current', 'test', signal);
    expect(timeout.mock.calls.flat()).toEqual(installed ? [24000, 24000] : [9000, 10000]);
    expect(probe).toHaveBeenCalledTimes(1);
  } finally {
    timeout.mockRestore();
  }
});

it('reserves installed connection slots for the selected session and task and drops aborted work', async () => {
  const { response } = await page(true);
  let release!: () => void;
  const slow = new Promise<void>(resolve => { release = resolve; });
  response.mockClear();
  response.mockImplementation(async url => {
    if (url.startsWith('/api/skills')) await slow;
    return Response.json({});
  });
  const requests = [1,2,3].map(n => window.fetch('/api/skills?i=' + n));
  const cancel = new AbortController();
  const old = window.fetch('/api/sessions/old', { signal: cancel.signal });
  const later = window.fetch('/api/models');
  await window.fetch('/api/sessions/new', { priority: 'high' });
  await window.fetch('/api/symphony/local-issues?q=active', { priority: 'high' });
  await window.fetch('/api/chat/guidance/session', {method:'POST'});
  expect(response.mock.calls.map(call => call[0])).toEqual([
    '/api/skills?i=1','/api/skills?i=2','/api/skills?i=3',
    '/api/sessions/new','/api/symphony/local-issues?q=active','/api/chat/guidance/session',
  ]);
  cancel.abort();
  await expect(old).rejects.toMatchObject({name:'AbortError'});
  release();
  await Promise.all([...requests,later]);
  expect(response.mock.calls.map(call => call[0]).slice(6)).toEqual(['/api/models']);
});

it('queues only result discovery and drops it on navigation, leaving the real viewer call interactive', async () => {
  const { response } = await page(true);
  let release!: () => void;
  const slow = new Promise<void>(resolve => { release = resolve; });
  const endpoint = '/api/mcp-apps/v1/job-result';
  response.mockClear();
  response.mockImplementation(async url => {
    if (url.startsWith('/api/skills')) await slow;
    return Response.json({});
  });
  const busy = [1, 2, 3].map(n => window.fetch('/api/skills?i=' + n));
  const request = new AbortController();
  const lookup = (signal?: AbortSignal) => window.fetch(endpoint, {
    method: 'POST', body: '{"probe":true}', priority: 'low', signal,
  });
  const stale = lookup(request.signal);
  const next = lookup();
  await window.fetch(endpoint, { method: 'POST', body: '{"call":{}}' });
  expect(response.mock.calls.slice(3).map(c => c[1]?.body)).toEqual(['{"call":{}}']);
  request.abort();
  await expect(stale).rejects.toMatchObject({name: 'AbortError'});
  release();
  await Promise.all([...busy, next]);
  expect(response.mock.calls.slice(3).map(c => c[1]?.body)).toEqual(['{"call":{}}', '{"probe":true}']);
});

it.each(['same', 'changed', 'revoked'])('rechecks a blocked Web tab promptly after a temporary outage (%s)', async outcome => {
  const { response, reload, post } = await page();
  response.mockRejectedValueOnce(new TypeError('offline'));
  await vi.advanceTimersByTimeAsync(12_000);
  expect(document.body.inert).toBe(true);
  response.mockResolvedValueOnce(outcome === 'revoked'
    ? Response.json({}, { status: 401 })
    : Response.json({ user: { context_version: outcome === 'changed' ? 'other' : 'before' } }));
  await vi.advanceTimersByTimeAsync(3_000);
  expect(response.mock.calls.map(([path]) => path)).toEqual(['/api/auth/context', '/api/auth/me', '/api/auth/me']);
  expect(document.body.inert).toBe(outcome !== 'same');
  expect(reload).toHaveBeenCalledTimes(outcome === 'same' ? 0 : 1);
  expect(post).not.toHaveBeenCalled();
  await vi.advanceTimersByTimeAsync(8_000);
  expect(response).toHaveBeenCalledTimes(3);
});

it('keeps a single retry clock during an outage and clears it when leaving', async () => {
  const { response, leavePage } = await page();
  response.mockRejectedValue(new TypeError('offline'));
  await vi.advanceTimersByTimeAsync(24_500);
  // First heartbeat at 12s, then five retries. No extra heartbeat at 24s.
  expect(response.mock.calls.map(([path]) => path)).toEqual(['/api/auth/context', ...Array(6).fill('/api/auth/me')]);
  leavePage(false);
  await vi.advanceTimersByTimeAsync(26_000);
  expect(response).toHaveBeenCalledTimes(7);
});

it('cancels the pending Web retry on early recovery and skips hidden tabs', async () => {
  const { response, reload } = await page();
  const online = vi.mocked(window.addEventListener).mock.calls.find(([name]) => name === 'online')![1] as () => void;
  response.mockResolvedValueOnce(Response.json({}, { status: 503 }));
  await vi.advanceTimersByTimeAsync(12_000);
  expect(document.body.inert).toBe(true);
  response.mockImplementation(async () => Response.json({ user: { context_version: 'before' } }));
  online();
  online();
  await vi.advanceTimersByTimeAsync(3_000);
  expect(document.body.inert).toBe(false);
  expect(response).toHaveBeenCalledTimes(3);
  response.mockRejectedValueOnce(new TypeError('offline'));
  await vi.advanceTimersByTimeAsync(9_000);
  Object.defineProperty(document, 'hidden', { value: true, configurable: true });
  await vi.advanceTimersByTimeAsync(4_000);
  expect(document.body.inert).toBe(true);
  expect(response).toHaveBeenCalledTimes(4);
  Object.defineProperty(document, 'hidden', { value: false });
  online();
  await vi.advanceTimersByTimeAsync(1);
  expect(document.body.inert).toBe(false);
  expect(response).toHaveBeenCalledTimes(5);
  expect(reload).not.toHaveBeenCalled();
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
