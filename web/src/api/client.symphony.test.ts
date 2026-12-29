import { afterEach, describe, expect, it, vi } from 'vitest';

import { batchDeleteSymphonyLocalIssues, deleteSymphonyLocalIssue, getSymphonyLocalIssues } from './client';

describe('异步任务看板', () => {
  afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

  it('ages an authorized receipt from the client request, never from a late response or the server clock', async () => {
    const clock = vi.spyOn(Date, 'now').mockReturnValue(100000);
    vi.stubGlobal('fetch', vi.fn(async () => {
      clock.mockReturnValue(109001);
      return Response.json({ issues: [{ id: 'job' }], readStartedAt: 109001 });
    }).mockResolvedValueOnce(Response.json({ issues: [] }, { status: 403 })));
    const exact = () => getSymphonyLocalIssues(10, '', { workspaceId: 'demo', query: 'job' });
    expect((await exact()).readStartedAt).toBeUndefined();
    expect((await exact()).readStartedAt).toBe(100000);
  });

  it('keeps the selected scope and only broadens it on an explicit change', async () => {
    const fetchMock = vi.fn(async (_url: string) =>
      ({ ok: true, json: async () => ({ issues: [{ id: 'task' }], has_more: true }) }));
    vi.stubGlobal('fetch', fetchMock);
    const list = await getSymphonyLocalIssues(500, 'parent', { sessionIds: new Set(['parent', 'child']) });
    await getSymphonyLocalIssues(500, 'second', { workspaceId: '项目 A' });
    await getSymphonyLocalIssues(500, 'second');
    expect(list.has_more).toBe(true);
    expect(fetchMock.mock.calls.map(([url]) => Object.fromEntries(new URL(url, 'https://site.test').searchParams)))
      .toEqual([
        { limit: '500', session_id: 'parent', filter_session_ids: 'parent,child' },
        { limit: '500', session_id: 'second', workspace_id: '项目 A' },
        { limit: '500', session_id: 'second' },
      ]);
  });

  it('separates low-priority activity reads from exact user requests', async () => {
    const request = vi.fn(async (_url: string, _options: RequestInit) => Response.json({
      issues: [{ id: 'job', state: 'completed' }],
    }));
    vi.stubGlobal('fetch', request);
    const { signal } = new AbortController();
    const result = await getSymphonyLocalIssues(200, 'chat', { activity: true, sessionIds: ['chat'], signal });
    await getSymphonyLocalIssues(10, '', { workspaceId: 'demo', query: 'job', receiptSessionId: 'chat', signal });
    expect(result.issues).toEqual([{ id: 'job', state: 'completed' }]);
    const [[poll, a], [detail, b]] = request.mock.calls;
    expect(poll).toContain('activity=true');
    expect(poll).toContain('filter_session_ids=chat');
    expect(a).toEqual({ signal, priority: 'low' });
    expect(detail).not.toContain('activity');
    expect(b).toEqual({ signal, priority: 'high' });
  });

  it('does not report a failed refresh or an unreadable response as an empty board', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    vi.stubGlobal('fetch', vi.fn()
      .mockResolvedValueOnce({ ok: true, json: async () => ({}) })
      .mockRejectedValueOnce(Error('offline'))
      .mockResolvedValueOnce({ ok: true, json: async () => ({ issues: [] }) }));
    expect((await getSymphonyLocalIssues()).unavailable).toBe(true);
    expect((await getSymphonyLocalIssues()).unavailable).toBe(true);
    expect((await getSymphonyLocalIssues()).unavailable).toBeFalsy();
  });
});

describe('Symphony batch delete API client', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('uses the same board routes without cancelling jobs on a site', async () => {
    const issues = [{ id: 'exec-1', identifier: 'exec-1' }];
    const request = vi.fn()
      .mockResolvedValueOnce({ ok: true, json: async () => ({ status: 'already_deleted' }) })
      .mockResolvedValueOnce({ ok: true, json: async () => ({ results: [{ ...issues[0], status: 'deleted' }] }) })
      .mockResolvedValue({ ok: true, json: async () => ({}) });
    vi.stubGlobal('fetch', request);
    await deleteSymphonyLocalIssue(issues[0]);
    await batchDeleteSymphonyLocalIssues(issues, false);
    expect(request.mock.calls[0][0]).toBe('/api/symphony/local-issue');
    expect(request.mock.calls[0][1].method).toBe('DELETE');
    expect(JSON.parse(request.mock.calls[0][1].body)).toEqual(issues[0]);
    expect(JSON.parse(request.mock.calls[1][1].body)).toEqual({ issues, cancel_active: false });
    await expect(deleteSymphonyLocalIssue(issues[0])).rejects.toThrow('刷新看板');
    await expect(batchDeleteSymphonyLocalIssues(issues, false)).rejects.toThrow('刷新看板');
  });

  it('submits selected issues and requests cancellation of active tasks', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({
        status: 'deleted',
        requested_count: 2,
        deleted_count: 2,
        failed_count: 0,
        results: [
          { identifier: 'LOCAL-ONE', status: 'deleted' },
          { identifier: 'LOCAL-TWO', status: 'deleted' },
        ],
      }),
    });
    vi.stubGlobal('fetch', fetchMock);

    const result = await batchDeleteSymphonyLocalIssues([
      { id: 'issue-one', identifier: 'LOCAL-ONE' },
      { id: 'issue-two', identifier: 'LOCAL-TWO' },
    ]);

    expect(fetchMock).toHaveBeenCalledWith(
      '/api/symphony/local-issues/batch-delete',
      expect.objectContaining({
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
      }),
    );
    const request = fetchMock.mock.calls[0][1];
    expect(JSON.parse(String(request.body))).toEqual({
      issues: [
        { id: 'issue-one', identifier: 'LOCAL-ONE' },
        { id: 'issue-two', identifier: 'LOCAL-TWO' },
      ],
      cancel_active: true,
    });
    expect(result.deleted_count).toBe(2);
  });

  it('surfaces a top-level batch failure', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: false,
      status: 400,
      json: async () => ({ detail: 'at least one issue is required' }),
    }));

    await expect(batchDeleteSymphonyLocalIssues([])).rejects.toThrow(
      'at least one issue is required',
    );
  });
});
