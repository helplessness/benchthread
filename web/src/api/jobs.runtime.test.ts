import { afterEach, expect, it, vi } from 'vitest';
import { getLegacyJobDetails, getRuntimeJob, getRuntimeJobEvents, recoverJobArtifacts, resumeJob, retryJob } from './jobs';
import { readFileSync } from 'node:fs';

afterEach(() => vi.unstubAllGlobals());

function respond(status: number, data: unknown) {
  vi.stubGlobal('fetch', vi.fn().mockImplementation(async () => new Response(JSON.stringify(data), { status })));
}

it('does not request either legacy endpoint for built-in jobs', async () => {
  respond(404, { detail: 'not in the external registry' });
  expect(await getLegacyJobDetails('managed-id', { job_ref: { broker: 'tcode-local' } })).toBeNull();
  expect(await getLegacyJobDetails('tcode-job-old-receipt', {})).toBeNull();
  expect(fetch).not.toHaveBeenCalled();
});

it.each([{ timeline: [] }, { timeline: [{ title: 'Done' }] }])(
  'uses the workspace timeline in a single request (%j)', async ({ timeline }) => {
    const workspace = { workdir: '/workspace/remote', lifecycle_status: 'completed', timeline };
    respond(200, { workspace });
    expect(await getLegacyJobDetails('external', {})).toEqual(workspace);
    expect(fetch).toHaveBeenCalledExactlyOnceWith('/api/jobs/external/workspace', { signal: undefined });
  },
);

it('requests a timeline after a successful workspace response from an older service', async () => {
  vi.stubGlobal('fetch', vi.fn(async (url: string) => new Response(JSON.stringify(url.endsWith('/timeline')
    ? { lifecycle_status: 'completed', timeline: [{ title: 'Done' }] }
    : { workspace: { workdir: '/workspace/remote', artifacts: ['echo.dat'] } }))));
  expect(await getLegacyJobDetails('external', {})).toEqual({
    workdir: '/workspace/remote', artifacts: ['echo.dat'], lifecycle_status: 'completed', timeline: [{ title: 'Done' }],
  });
  expect(fetch).toHaveBeenNthCalledWith(1, '/api/jobs/external/workspace', { signal: undefined });
  expect(fetch).toHaveBeenNthCalledWith(2, '/api/jobs/external/timeline', { signal: undefined });
});

it.each([[404, 'workspace'], [403, 'timeline'], [503, 'timeline']])(
  'reports legacy %s on %s without guessing the cause', async (status, path) => {
    vi.stubGlobal('fetch', vi.fn(async (url: string) => url.endsWith('/' + path)
      ? new Response(JSON.stringify({ detail: 'server error detail' }), { status })
      : new Response(JSON.stringify({ workspace: {}, timeline: [] }))));
    await expect(getLegacyJobDetails('external', {})).rejects.toThrow(
      /^无法读取任务详情，请检查访问权限或服务状态$/,
    );
    expect(fetch).toHaveBeenCalledTimes(path === 'workspace' ? 1 : 2);
  },
);

it('does not request a compatibility timeline after the job view is cancelled', async () => {
  const controller = new AbortController();
  vi.stubGlobal('fetch', vi.fn(async () => {
    controller.abort();
    return new Response(JSON.stringify({ workspace: {} }));
  }));
  await expect(getLegacyJobDetails('external', {}, controller.signal)).rejects.toMatchObject({ name: 'AbortError' });
  expect(fetch).toHaveBeenCalledExactlyOnceWith('/api/jobs/external/workspace', { signal: controller.signal });
});

it('retains an accepted job ID when the Tracker update conflicts', async () => {
  respond(200, { job_id: 'replacement', tracker_update: 'conflict' });
  expect(await retryJob('previous/job', { reuse_issue: false })).toMatchObject({
    job_id: 'replacement', tracker_update: 'conflict',
  });
  expect(fetch).toHaveBeenCalledExactlyOnceWith('/api/jobs/previous%2Fjob/retry', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{"reuse_issue":false}',
  });
  respond(503, {});
  await expect(resumeJob('previous')).rejects.toThrow('恢复任务失败');
});

it('allows tracker-only jobs to omit the optional runtime projection', async () => {
  respond(200, { job: null, projection_state: 'tracker_only' });
  expect(await getRuntimeJob('remote', 'session', 'workspace', { trackerIdentifier: 'LOCAL-1' })).toBeNull();
  respond(404, { detail: 'job not found' });
  await expect(getRuntimeJob('remote', 'session', 'workspace')).rejects.toThrow('job not found');
});

it('does not suppress session ownership, service or network errors', async () => {
  for (const [status, detail] of [[404, 'job not found'], [404, 'session or job not found'], [403, 'Forbidden'], [500, 'unavailable']] as const) {
    respond(status, { detail });
    await expect(getRuntimeJob('remote', 'session', 'workspace', { trackerIdentifier: 'LOCAL-1' })).rejects.toThrow(detail);
  }
  vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('network unavailable')));
  await expect(getRuntimeJob('remote', 'session', 'workspace', { trackerIdentifier: 'LOCAL-1' })).rejects.toThrow('network unavailable');
});

it('preserves existing runtime records and owner query parameters', async () => {
  respond(200, { job: { job_id: 'native', cursor: 3 } });
  expect(await getRuntimeJob('native', 'session', 'workspace')).toEqual({ job_id: 'native', cursor: 3 });
  expect(fetch).toHaveBeenCalledWith('/api/runtime/jobs/native?session_id=session&workspace_id=workspace');
});

it('rejects incomplete successful responses rather than treating them as missing projections', async () => {
  respond(200, { job: null });
  await expect(getRuntimeJob('remote', 'session', 'workspace', { trackerIdentifier: 'LOCAL-1' })).rejects.toThrow();
  respond(200, { job: null, projection_state: 'tracker_only' });
  await expect(getRuntimeJob('remote', 'session', 'workspace')).rejects.toThrow();
});

it('aborts dismissed runtime and timeline reads without cancelling a job', async () => {
  const request = new AbortController();
  vi.stubGlobal('fetch', vi.fn((_url, {signal}: RequestInit) => new Promise((_resolve, reject) => {
    signal?.addEventListener('abort', () => reject(signal.reason), { once: true });
  })));
  const record = getRuntimeJob('old', 'session', 'workspace', { signal: request.signal });
  const events = getRuntimeJobEvents('old', 'session', 'workspace', 0, request.signal);
  request.abort();
  const results = await Promise.allSettled([record, events]);
  for (const result of results) expect(result).toMatchObject({ status: 'rejected', reason: { name: 'AbortError' } });
  expect(fetch).toHaveBeenCalledTimes(2);
  for (const [url, options] of vi.mocked(fetch).mock.calls) {
    expect(url).toMatch(/^\/api\/runtime\/jobs\/old(?:\/events)?\?/);
    expect(options).toEqual({ signal: request.signal });
  }
});

it('retrieves existing artifacts with owner scope, never invokes retry or resume', async () => {
  const payload = {session_id:'s', workspace_id:'w', tracker_identifier:'LOCAL-1', bundle_id:'bundle_existing'};
  respond(200, {success:true, recovery:{total_files:21,original_status:'failed'}, workspace:{transfer_state:'ready'}});
  const result = await recoverJobArtifacts('job/one', payload);
  expect(result.recovery.original_status).toBe('failed');
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch).toHaveBeenCalledWith('/api/runtime/jobs/job%2Fone/recover-artifacts', {
    method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload),
  });
  respond(409, {detail:'文件归属不符'});
  await expect(recoverJobArtifacts('one',payload)).rejects.toThrow('文件归属不符');
  respond(200, {success:true});
  await expect(recoverJobArtifacts('one',payload)).rejects.toThrow();
});

it('keeps recovery progress and failures explicit in the existing task panel', () => {
  const panel = readFileSync(new URL('../components/JobWorkspacePanel.tsx', import.meta.url),'utf8');
  expect(panel).toContain('取回文件，不重新运行');
  expect(panel).toContain('正在下载并校验');
  expect(panel).toContain('disabled={recovering()');
  expect(panel).toContain('role="alert" class="text-sm">{recoveryError()}');
});
