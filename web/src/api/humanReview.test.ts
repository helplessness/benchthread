import { afterEach, expect, it, vi } from 'vitest';
import { approveHumanReview, deleteHumanReview, getHumanReviewQueue, getPendingReviewNotices, rejectHumanReview, reviewDecisions } from './humanReview';
import { activeRuntimeNotices } from '../utils/sessionRuntimeNotices';

it('keeps the oldest actionable session visible in a 501-review snapshot', async () => {
  const reviews = Array.from({length:501}, (_, i) => ({id:String(i),status:'pending_review',
    tool_server:'demo', tool_name:'echo', review_data:{session_id:i ? 'recent':'oldest'}})).reverse();
  const fetcher = vi.fn(async (_url:string) => Response.json({count:501,total:501,reviews}));
  vi.stubGlobal('fetch', fetcher);
  const result = await getPendingReviewNotices();
  expect(fetcher.mock.calls[0][0]).toBe('/api/human-review/queue?notices_only=true');
  const sessions = ['oldest','recent'].map(session_id => ({session_id,workspace_id:'w'})) as Parameters<typeof activeRuntimeNotices>[0];
  expect(activeRuntimeNotices(sessions,'w',null,result.reviews)).toContainEqual(
    expect.objectContaining({sessionId:'oldest',reviewId:'0',page:'review'}));
});

it('notifies the sidebar only about the specific review confirmed by the server', async () => {
  const resolved: string[] = [];
  const onDecision = (e: Event) => { resolved.push((e as CustomEvent).detail.id); };
  reviewDecisions.addEventListener('resolved', onDecision);
  try {
    for (const [status, action] of [
      ['approved', () => approveHumanReview({issue_id:'a'})],
      ['rejected', () => rejectHumanReview({issue_id:'b',reason:'test'})],
      ['deleted', () => deleteHumanReview({issue_id:'c'})],
    ] as const) {
      vi.stubGlobal('fetch', async () => Response.json({status, review:{id:status}}));
      await action();
    }
    vi.stubGlobal('fetch', async () => Response.json({detail:'denied'}, {status:403}));
    await expect(approveHumanReview({issue_id:'other'})).rejects.toThrow('denied');
    expect(resolved).toEqual(['approved','rejected','deleted']);
  } finally { reviewDecisions.removeEventListener('resolved', onDecision); }
});

afterEach(() => vi.unstubAllGlobals());

it('targets a review using only a read request, without approving or resuming', async () => {
  const review = { id: 'r-1', identifier: 'REVIEW-1', status: 'pending_review' };
  const fetcher = vi.fn(async (_input: RequestInfo | URL) => new Response(JSON.stringify({ reviews: [review], count: 1, total: 1 })));
  vi.stubGlobal('fetch', fetcher);
  expect((await getHumanReviewQueue('', 1, { reviewId: ' r-1 ', reviewIdentifier: ' REVIEW-1 ' })).reviews).toEqual([review]);
  expect(fetcher).toHaveBeenCalledTimes(1);
  const url = new URL(fetcher.mock.calls[0][0] as string, 'http://localhost');
  expect(url.pathname).toBe('/api/human-review/queue');
  expect(url.searchParams.get('review_id')).toBe('r-1');
  expect(url.searchParams.get('review_identifier')).toBe('REVIEW-1');
  expect(url.searchParams.get('status')).toBe('');
  expect(fetcher.mock.calls[0]).toHaveLength(1); // fetch defaults to GET.
});

it('preserves the existing queue request when no target is supplied', async () => {
  const fetcher = vi.fn(async (_input: RequestInfo | URL) => new Response(JSON.stringify({ reviews: [] })));
  vi.stubGlobal('fetch', fetcher);
  await getHumanReviewQueue();
  expect(fetcher.mock.calls[0][0]).toBe('/api/human-review/queue?status=pending_review&limit=50');
});

it('passes session scope before server pagination and reports fetch failures instead of zero', async () => {
  const fetcher = vi.fn(async (_input: RequestInfo | URL) => new Response(JSON.stringify({detail:'不可访问'}), {status:403}));
  vi.stubGlobal('fetch', fetcher);
  await expect(getHumanReviewQueue('', 200, {sessionId:' session-1 '})).rejects.toThrow('不可访问');
  expect(new URL(fetcher.mock.calls[0][0] as string, 'http://localhost').searchParams.get('session_id')).toBe('session-1');
  vi.stubGlobal('fetch', async () => { throw new Error('offline'); });
  await expect(getHumanReviewQueue()).rejects.toThrow('offline');
  vi.stubGlobal('fetch', async () => new Response('not json'));
  await expect(getHumanReviewQueue()).rejects.toThrow('审核记录响应无效');
});
