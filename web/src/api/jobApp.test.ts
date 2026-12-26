import { afterEach, describe, expect, it, vi } from 'vitest';
import { discoverJobApp, jobResultRequest, readJobApp } from './jobApp';

const block = {schema: 'tcode.mcp-app.v2', app_id: 'sample', tool_input: {}, tool_result: {},
  mime_type: 'text/html;profile=mcp-app', fallback: '', type: 'mcp_app', session_id: 'test', async_task: 'exec-test',
  server_name: 'station', tool_name: 'results', resource_uri: 'ui://station/results'} as const;

describe('station job results', () => {
  afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });

  it('bounds the user-initiated request, including a slow body, and retries only on demand', async () => {
    const deadline = new AbortController();
    const timeout = vi.spyOn(AbortSignal, 'timeout').mockReturnValueOnce(deadline.signal);
    const fetcher = vi.fn()
      .mockResolvedValueOnce({ok:true, json:async () => { deadline.abort(); return {}; }})
      .mockResolvedValueOnce({ok:true, json:async () => ({contents:[]})});
    vi.stubGlobal('fetch', fetcher);
    const owner = new AbortController();
    await expect(readJobApp(block, owner.signal)).rejects.toThrow('加载超时');
    expect(timeout).toHaveBeenCalledWith(45000);
    expect(fetcher.mock.calls[0][1].signal.aborted).toBe(true);
    expect(fetcher).toHaveBeenCalledTimes(1);
    await expect(readJobApp(block, owner.signal)).resolves.toEqual({contents:[]});
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(fetcher.mock.calls[1][1].signal.aborted).toBe(false);
    for (const [,init] of fetcher.mock.calls)
      expect(JSON.parse(init.body)).toEqual({session_id:'test',identifier:'exec-test',resource_uri:block.resource_uri});
  });

  it.each([
    [() => { throw new TypeError('Failed to fetch'); }, '连接暂时中断'],
    [() => ({ok:false, status:503}), '连接暂时中断'],
    [() => ({ok:false, status:403}), '访问权限'],
    [() => ({ok:true, json:async () => { throw new SyntaxError('incomplete'); }}), '数据不完整'],
  ] as const)('classifies a failed viewer request (%#) without repeating it', async (reply, message) => {
    const fetcher = vi.fn(async () => reply());
    vi.stubGlobal('fetch', fetcher);
    await expect(readJobApp(block, new AbortController().signal)).rejects.toThrow(message);
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it('uses the same bounded one-shot read for a viewer tool without showing composer errors', async () => {
    const fetcher = vi.fn().mockRejectedValueOnce(new DOMException('草稿仍在本页', 'NetworkError'))
      .mockResolvedValueOnce({ok:true, json:async () => ({content:[]})});
    vi.stubGlobal('fetch', fetcher);
    const owner = new AbortController();
    const call = {name:'read', arguments:{job_id:'example'}};
    await expect(readJobApp(block, owner.signal, call)).rejects.toThrow('恢复后重新加载结果');
    expect(fetcher).toHaveBeenCalledTimes(1);
    await expect(readJobApp(block, owner.signal, call)).resolves.toEqual({content:[]});
    expect(fetcher).toHaveBeenCalledTimes(2);
    for (const [,init] of fetcher.mock.calls)
      expect(JSON.parse(init.body)).toEqual({session_id:'test',identifier:'exec-test',resource_uri:block.resource_uri,call});
  });

  it('discards a late response after leaving the conversation', async () => {
    const owner = new AbortController();
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ok:true, json:async () => { owner.abort(); return {}; }}));
    await expect(readJobApp(block, owner.signal)).rejects.toMatchObject({name:'AbortError'});
  });

  it('recovers just the descriptor when the workspace returns, without resubmitting a job or loading the App', async () => {
    vi.useFakeTimers();
    const events = new EventTarget();
    vi.stubGlobal('window', events);
    const fetcher = vi.fn().mockRejectedValueOnce(new TypeError('offline'))
      .mockResolvedValueOnce({ok:false, status:503})
      .mockResolvedValueOnce({ok:true, json:async () => ({block})});
    vi.stubGlobal('fetch', fetcher);
    const result = discoverJobApp('test','exec-test',new AbortController().signal);
    await vi.advanceTimersByTimeAsync(2000);
    expect(fetcher).toHaveBeenCalledTimes(2);
    events.dispatchEvent(new Event('tcode:workspace-reconnected'));
    events.dispatchEvent(new Event('online'));
    expect((await result)?.resource_uri).toBe(block.resource_uri);
    await vi.advanceTimersByTimeAsync(90000);
    expect(fetcher).toHaveBeenCalledTimes(3);
    for (const [,init] of fetcher.mock.calls)
      expect(JSON.parse(init.body)).toEqual({session_id:'test',identifier:'exec-test',probe:true});
  });

  it('stops background polling, waits for a genuine recovery and cancels on session disposal', async () => {
    vi.useFakeTimers();
    const events = new EventTarget();
    vi.stubGlobal('window', events);
    const fetcher = vi.fn().mockResolvedValue({ok:false, status:502});
    vi.stubGlobal('fetch', fetcher);
    const controller = new AbortController();
    const result = discoverJobApp('test','exec-test',controller.signal);
    await vi.advanceTimersByTimeAsync(150000);
    expect(fetcher).toHaveBeenCalledTimes(6);
    events.dispatchEvent(new Event('online'));
    await vi.advanceTimersByTimeAsync(10);
    expect(fetcher).toHaveBeenCalledTimes(7);
    controller.abort();
    events.dispatchEvent(new Event('tcode:workspace-reconnected'));
    expect(await result).toBeUndefined();
    expect(fetcher).toHaveBeenCalledTimes(7);
    expect(vi.getTimerCount()).toBe(0);
  });

  it.each([401,403,404,409])('does not retry denied or stale access (%i)', async status => {
    const fetcher = vi.fn().mockResolvedValue({ok:false, status});
    vi.stubGlobal('fetch', fetcher);
    expect(await discoverJobApp('test', 'exec-test', new AbortController().signal)).toBeUndefined();
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it('ignores a valid but late descriptor after navigating away', async () => {
    const controller = new AbortController();
    vi.stubGlobal('fetch',vi.fn().mockResolvedValue({ok:true, json:async () => ({block})}));
    const result = discoverJobApp('test','exec-test',controller.signal);
    controller.abort();
    expect(await result).toBeUndefined();
  });

  it('never retries the tool call even if its response was lost', async () => {
    const fetcher = vi.fn().mockRejectedValue(new TypeError('offline'));
    vi.stubGlobal('fetch',fetcher);
    await expect(jobResultRequest({
      ...block, type:'mcp_app', schema:'tcode.mcp-app.v2', app_id:'test',
      mime_type:'text/html;profile=mcp-app', tool_input:{}, tool_result:{}, fallback:'',
    }, {name:'example',arguments:{}}))
      .rejects.toThrow('offline');
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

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
