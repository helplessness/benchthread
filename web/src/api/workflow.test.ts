import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  confirmWorkflowDraft, getWorkflowTemplates, restartWorkflowDraft, updateWorkflowDraft, WorkflowDraftConflict,
  autosaveWorkflowDraft, getWorkflowVersion, listWorkflowVersions, restoreWorkflowDraft,
} from './workflow';

afterEach(() => vi.unstubAllGlobals());

describe('temporary workflow revision protocol', () => {
  it('scopes unfinished text, preview and restore without sending a template in a restore request', async () => {
    const fetcher = vi.fn(async (_url: string, _options: RequestInit) => ({ok: true, json: async () => ({})}));
    vi.stubGlobal('fetch', fetcher);
    const scope = {session_id:'session', workdir_name:'a b'};
    const pending = {...scope, expected_revision:2, json_text:'{', inputs:{flag:'false', count:'0'}};
    const restore = {...scope, expected_revision:3, revision:1};
    await autosaveWorkflowDraft('test/key', pending);
    await listWorkflowVersions('test/key', scope);
    await getWorkflowVersion('test/key', scope, 1);
    await restoreWorkflowDraft('test/key', restore);
    const path = '/api/workflow/drafts/test%2Fkey';
    expect(fetcher.mock.calls.map(([url, init]) => [url, init.method || 'GET', init.body && JSON.parse(String(init.body))])).toEqual([
      [path + '/autosave','PUT',pending],
      [path + '/versions?session_id=session&workdir_name=a+b','GET',undefined],
      [path + '/versions?session_id=session&workdir_name=a+b&revision=1','GET',undefined],
      [path + '/restore','POST',restore],
    ]);
  });

  it('carries the revision for saves, confirmation and restarts, including zero and false', async () => {
    const fetcher = vi.fn(async (_url: string, _options: RequestInit) => ({ok: true, json: async () => ({})}));
    vi.stubGlobal('fetch', fetcher);
    const scope = {session_id: 'session', workdir_name: '工作区'};
    const edit = { ...scope, expected_revision: 1, name: '草稿', template: { display_name: '草稿' } };
    const start = { ...scope, expected_revision: 2, input_payload: { flag: false, count: 0 } };
    await updateWorkflowDraft('draft', edit);
    await confirmWorkflowDraft('draft', start);
    await restartWorkflowDraft('draft', start);
    expect(fetcher.mock.calls.map(([url, init]) => [url, init.method, JSON.parse(String(init.body))])).toEqual([
      ['/api/workflow/drafts/draft', 'PUT', edit],
      ['/api/workflow/drafts/draft/confirm', 'POST', start],
      ['/api/workflow/drafts/draft/restart', 'POST', start],
    ]);
  });

  it('distinguishes a conflict from parameter errors while retaining the server message', async () => {
    const request = () => confirmWorkflowDraft('draft', { expected_revision: 1 });
    for (const [status, detail, message, isConflict] of [
      [409, {error: 'workflow_draft_revision_conflict', message: '修订过期'}, '修订过期', true],
      [409, {code: 'version_conflict'}, '记录已变化', true],
      [409, '状态正在被其他操作占用', '状态正在被其他操作占用', false],
      [409, {code: 'operation_pending'}, '操作结果待核实', false],
      [400, {message: '缺少 input_csv'}, '缺少 input_csv', false],
    ] as const) {
      vi.stubGlobal('fetch', async () => ({ ok: false, status, json: async () => ({ detail }) }));
      const result = request();
      await expect(result).rejects.toThrow(message);
      if (isConflict) await expect(result).rejects.toBeInstanceOf(WorkflowDraftConflict);
      else await expect(result).rejects.not.toBeInstanceOf(WorkflowDraftConflict);
    }
  });
});

describe('workflow template workspace scope', () => {
  it('sends session/workspace and does not deduplicate requests across workspaces', async () => {
    const fetcher = vi.fn(async (_url: string) => ({ ok: true, json: async () => ({ templates: [], count: 0 }) }));
    vi.stubGlobal('fetch', fetcher);
    await Promise.all([
      getWorkflowTemplates({ includeDisabled: true, session_id: 'a', workdir_name: '中文 空间' }),
      getWorkflowTemplates({ includeDisabled: true, session_id: 'b', workdir_name: 'other' }),
    ]);
    expect(fetcher).toHaveBeenCalledTimes(2);
    const url = new URL(String(fetcher.mock.calls[0][0]), 'http://localhost');
    expect(url.searchParams.get('session_id')).toBe('a');
    expect(url.searchParams.get('workdir_name')).toBe('中文 空间');
    expect(url.searchParams.get('include_disabled')).toBe('true');
  });
});
