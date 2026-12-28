import { afterEach, describe, expect, it, vi } from 'vitest';

import { getAgents, getChatRuntimes, getModels, getSkillCatalog, pluginPanelQuery, selectModel } from './client';

describe('model API client', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('passes the composer cancellation to its catalogues without aborting settings reads', async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, json: async () => ({}) });
    vi.stubGlobal('fetch', fetchMock);
    const reader = new AbortController();
    await Promise.all([
      getAgents('session-1', 'ws', reader.signal),
      getChatRuntimes('session-1', 'ws', reader.signal),
      getModels('session-1', 'ws', reader.signal),
      getSkillCatalog('ws', reader.signal),
      getModels('session-1', 'ws'),
    ]);
    reader.abort();
    expect(fetchMock.mock.calls.map(([, init]) => init?.signal?.aborted))
      .toEqual([true, true, true, true, undefined]);
  });

  it('sends the active workspace together with the session id', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({
        current_model: 'deepseek/deepseek-v4-flash',
        models: [
          {
            id: 'deepseek/deepseek-v4-flash',
            provider_id: 'deepseek',
            model_id: 'deepseek-v4-flash',
            name: 'DeepSeek V4 Flash',
          },
        ],
      }),
    });
    vi.stubGlobal('fetch', fetchMock);

    const result = await getModels('session-ws1', 'ws1');

    expect(fetchMock).toHaveBeenCalledWith(
      '/api/models?session_id=session-ws1&workspace_id=ws1',
      { cache: 'no-store' },
    );
    expect(result.models).toHaveLength(1);
  });

  it('uses the session workspace before requesting models and rechecks failed discovery', async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(Response.json({ detail: 'workspace is purged' }, {status: 410}))
      .mockResolvedValueOnce(Response.json({ runtimes: [{ runtime_id: 'tcode-native' }] }));
    vi.stubGlobal('fetch', fetchMock);

    await expect(getChatRuntimes('session-ws1', 'ws1')).rejects.toThrow('workspace is purged');
    const result = await getChatRuntimes('session-ws1', 'ws1');
    expect(result.runtimes[0].runtime_id).toBe('tcode-native');
    expect(fetchMock.mock.calls).toEqual(Array(2).fill([
      '/api/chat/runtimes?session_id=session-ws1&workspace_id=ws1',
      { cache: 'no-store' },
    ]));
  });

  it('keeps the panel directory and workspace aligned with the model selector', () => {
    const session = { session_id: 's', workdir: '/local folder/ws1', workdir_name: 'ws1' };
    expect(Object.fromEntries(new URLSearchParams(pluginPanelQuery(session)))).toEqual({
      session_id: 's', workdir: session.workdir, workspace_id: 'ws1',
    });
    expect(new URLSearchParams(pluginPanelQuery({ ...session, workspace_id: 'ws2' })).get('workspace_id')).toBe('ws2');
  });

  it('surfaces a non-2xx response instead of returning an empty model list', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: false,
      status: 410,
      json: async () => ({ detail: 'workspace is purged' }),
    }));

    await expect(getModels('session-ws1', 'workspace-1')).rejects.toThrow(
      'workspace is purged',
    );
  });

  it('selects a model in the active workspace scope', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ model: 'local-qwen/qwen3.5-plus' }),
    });
    vi.stubGlobal('fetch', fetchMock);

    await selectModel(
      'local-qwen/qwen3.5-plus',
      'session-ws1',
      'ws1',
    );

    expect(fetchMock).toHaveBeenCalledWith(
      '/api/models/select?workspace_id=ws1',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({
          model: 'local-qwen/qwen3.5-plus',
          session_id: 'session-ws1',
        }),
      }),
    );
  });
});
