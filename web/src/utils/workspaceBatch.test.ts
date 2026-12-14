import { afterEach, expect, it, vi } from 'vitest';
import { batchCandidates, runWorkspaceBatch } from './workspaceBatch';
import type { DeletedWorkdirItem } from '../api/workdirs';

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it('keeps recoverable workspaces, running purges and residual cleanup separate', () => {
  const deleted: DeletedWorkdirItem[] = [
    { workspace_id: 'a', status: 'deleted', files_present: true },
    { workspace_id: 'b', status: 'purged', residual_files: true, updated_at: 12 },
    { workspace_id: 'c', status: 'purging', purge_running: true },
    { workspace_id: 'd', status: 'purged', residual_files: false },
    { workspace_id: 'e', status: 'deleting', files_present: true },
    { workspace_id: 'f', status: 'purge_failed' },
    { workspace_id: 'g', status: 'deleted', files_present: false },
  ];
  expect(batchCandidates('restore', [], deleted).map(d => d.id)).toEqual(['a', 'e']);
  expect(batchCandidates('purge', [], deleted).map(d => d.id)).toEqual(['a', 'f', 'g']);
  expect(batchCandidates('cleanup', [], deleted)).toEqual([{ id: 'b', label: 'b', updatedAt: 12 }]);
  expect(batchCandidates('trash', [{ name: 'x', path: '', project_name: '用户项目' }], deleted))
    .toEqual([{ id: 'x', label: '用户项目' }]);
});

it('submits once per selection and reports a stale item without stopping the rest', async () => {
  vi.useFakeTimers();
  const request = vi.fn()
    .mockResolvedValueOnce(Response.json({ detail: 'workspace state changed; retry the request' }, { status: 409 }))
    .mockResolvedValueOnce(Response.json({ status: 'purging' }))
    .mockResolvedValueOnce(Response.json({ status: 'purging', running: true }))
    .mockResolvedValueOnce(Response.json({ status: 'purged' }));
  vi.stubGlobal('fetch', request);
  const result = runWorkspaceBatch('cleanup', [
    { id: 'one', label: '旧项目', updatedAt: 10 }, { id: 'two', label: '新项目', updatedAt: 12 },
  ], vi.fn());
  await vi.runAllTimersAsync();
  expect(await result).toEqual({ completed: 1, errors: ['旧项目：工作区状态已变化，请刷新后重新确认。'], pending: [] });
  expect(request.mock.calls.map(([, init]) => init?.method ?? 'GET')).toEqual(['POST', 'POST', 'GET', 'GET']);
  expect(JSON.parse(request.mock.calls[1][1].body)).toEqual({ confirm_workspace_id: 'two', expected_updated_at: 12 });
});

it('does not report slow background cleanup as success or resubmit it', async () => {
  vi.useFakeTimers();
  const request = vi.fn(async () => Response.json({ status: 'purging', running: true }));
  vi.stubGlobal('fetch', request);
  const result = runWorkspaceBatch('purge', [{ id: 'one', label: '等待清理' }], vi.fn());
  await vi.runAllTimersAsync();
  expect(await result).toEqual({ completed: 0, errors: [], pending: ['等待清理'] });
});
