import { afterEach, describe, expect, it, vi } from 'vitest';
import { discoverJobApp, jobResultRequest } from './jobApp';

const block = {type: 'mcp_app', session_id: 'test', async_task: 'exec-test',
  server_name: 'station', tool_name: 'results', resource_uri: 'ui://station/results'};

describe('station job results', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('only discovers a descriptor until the user opens the result', async () => {
    const fetcher = vi.fn().mockResolvedValue({ok: true, json: async () => ({block})});
    vi.stubGlobal('fetch', fetcher);
    const app = await discoverJobApp('test', 'exec-test', new AbortController().signal);
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(JSON.parse(fetcher.mock.calls[0][1].body)).toEqual({session_id:'test', identifier:'exec-test', probe:true});
    expect(app?.resource_uri).toBe(block.resource_uri);
    await jobResultRequest(app!);
    expect(JSON.parse(fetcher.mock.calls[1][1].body)).toEqual({session_id:'test', identifier:'exec-test',
      resource_uri: block.resource_uri});
  });

  it.each([{session_id:'different'}, {async_task:'other'}, {resource_uri:'https://example.invalid/app'},
    {type:'artifact'}])('ignores mismatched history %j', async change => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ok:true,json:async()=>({block:{...block, ...change}})}));
    expect(await discoverJobApp('test', 'exec-test', new AbortController().signal)).toBeUndefined();
  });
});
