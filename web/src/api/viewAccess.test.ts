import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { watchSiteResult, watchSiteView, watchStationReceipt } from './viewAccess';

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal('document', Object.assign(new EventTarget(), {hidden: false}));
  vi.stubGlobal('window', Object.assign(new EventTarget(), {setInterval, clearInterval}));
});
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

it('keeps the view on a brief outage, closes once on denial, and never calls a tool', async () => {
  const hit = vi.fn().mockRejectedValueOnce(new TypeError()).mockResolvedValueOnce({status:503})
    .mockResolvedValueOnce({status:200}).mockResolvedValueOnce({status:404});
  vi.stubGlobal('fetch', hit);
  const job = 'exec-' + 'd'.repeat(32);
  const denied = vi.fn();
  watchSiteResult(job, denied);
  watchSiteResult('local', denied);
  await vi.advanceTimersByTimeAsync(24000);
  expect(denied).not.toHaveBeenCalled();
  window.dispatchEvent(new Event('online'));
  await vi.advanceTimersByTimeAsync(30000);
  expect(denied).toHaveBeenCalledOnce();
  expect(hit).toHaveBeenCalledTimes(4);
  for (const [url] of hit.mock.calls) expect(url).toBe('/api/v1/compute/jobs/' + job + '/artifacts');
});

it('ignores a late denial from a previously closed preview and does not overlap probes', async () => {
  let resolve!: (allowed: boolean) => void;
  const deferred = new Promise<boolean>(finish => { resolve = finish; });
  const probe = vi.fn(() => deferred);
  const denied = vi.fn();
  const stop = watchSiteView(probe, denied);
  document.dispatchEvent(new Event('visibilitychange'));
  window.dispatchEvent(new Event('online'));
  expect(probe).toHaveBeenCalledOnce();
  stop();
  resolve(false);
  await vi.advanceTimersByTimeAsync(10000);
  expect(denied).not.toHaveBeenCalled();
  expect(probe).toHaveBeenCalledOnce();
});

it('consumes successful receipt metadata so the timeout does not abort an unread response', async () => {
  const payload = new Response('{"ref":{}}', { status: 200 });
  const denied = vi.fn();
  const hit = vi.fn().mockResolvedValueOnce(payload).mockResolvedValueOnce(new Response(null, { status: 403 }));
  vi.stubGlobal('fetch', hit);
  const stop = watchSiteResult('exec-' + '1'.repeat(32), denied);
  try {
    await vi.advanceTimersByTimeAsync(8000);
    expect(payload.bodyUsed).toBe(true);
    expect(denied).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(8000);
    expect(denied).toHaveBeenCalledOnce();
    expect(hit).toHaveBeenCalledTimes(2);
  } finally { stop(); }
});

it.each([403, 404, 409, 200])('drops a revoked or stale JSON view on %i without polling its contents', async status => {
  const hit = vi.fn().mockResolvedValueOnce(new Response('busy', {status: 503}))
    .mockResolvedValueOnce(Response.json({event_cursor: 7}))
    .mockResolvedValueOnce(Response.json({event_cursor: 8}, {status}));
  vi.stubGlobal('fetch', hit);
  const denied = vi.fn();
  const job = 'exec-'+'8'.repeat(32);
  watchStationReceipt(job, 7, denied);
  watchStationReceipt('local', 1, denied);
  await vi.advanceTimersByTimeAsync(16000);
  expect(denied).not.toHaveBeenCalled();
  await vi.advanceTimersByTimeAsync(32000);
  expect(denied).toHaveBeenCalledTimes(1);
  expect(hit).toHaveBeenCalledTimes(3);
  for (const [url] of hit.mock.calls) expect(url).toBe('/api/v1/compute/jobs/'+job+'/events?after=7');
});
