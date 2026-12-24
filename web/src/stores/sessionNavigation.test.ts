import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { getSession, resetSessionRequestCache } from '../api/sessions';
import { sessionStore, type Session } from './session';
import { createSessionNavigator, sessionFromSummary, sessionTimestamp } from './sessionNavigation';
import { unreadReplyId } from '../utils/sessionWorkspaces';

const a: Session = {
  session_id:'a', title:'日常事务', workspace_id:'one', mode:'general', messages:[],
  agent_name:'plan', reasoning_effort:'high', created_at:10, updated_at:20,
};
const b: Session = {
  session_id:'b', title:'研究任务', workspace_id:'one', mode:'research', research_id:'project', messages:[],
  created_at:10, updated_at:20,
};
const deferred = () => {
  let finish!: (response: Response) => void;
  const promise = new Promise<Response>(resolve => { finish = resolve; });
  return {promise, finish};
};

beforeEach(() => {
  resetSessionRequestCache();
  sessionStore.setSessions([a,b]);
  sessionStore.switchSession('a');
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('session navigation', () => {
  it('keeps the active conversation when deleting a peer and skips archived rows on fallback', () => {
    const archived = { ...b, session_id: 'archived', is_archived: true, updated_at: 50 };
    sessionStore.setSessions([a, b, archived, { ...a, session_id: 'peer' }]);
    sessionStore.deleteSession('peer');
    expect(sessionStore.currentSession()?.session_id).toBe('a');
    sessionStore.deleteSession('a');
    expect(sessionStore.currentSessionId()).toBe('b');
    expect(sessionStore.currentSession()?.session_id).toBe('b');
    sessionStore.deleteSession('b');
    expect(sessionStore.currentSessionId()).toBeNull();
    expect(sessionStore.sessions().map(row => row.session_id)).toEqual(['archived']);
  });

  it('tracks only new completed replies and ignores selection, older read callbacks and repeated polls', () => {
    const poll = (id?: string) => sessionStore.mergeSessions([a, sessionFromSummary({
      session_id:'b', title:'任务', agent_name:'build', created_at:10, updated_at:20, message_count:2,
      usage:{prompt_tokens:1,completion_tokens:1,total_tokens:2},
      task_runtime:{session_id:'b',active_total:0,counts:{},active_counts:{},updated_at:20},
      completed_reply_id:id, chat_running:false,
    })], 'active');
    const unread = () => unreadReplyId(sessionStore.sessions().find(session => session.session_id === 'b'));
    poll('history');
    expect(unread()).toBeUndefined();
    sessionStore.recordCompletedReply('b', 'new');
    sessionStore.markReplyViewed('b', 'new');
    expect(unread()).toBe('new');
    poll(); // An older backend without delivery IDs must not erase the local signal.
    expect(unread()).toBe('new');
    poll('new');
    sessionStore.switchSession('b');
    sessionStore.markReplyViewed('b', 'history');
    expect(unread()).toBe('new');
    sessionStore.markReplyViewed('b', 'new');
    poll('new');
    expect(unread()).toBeUndefined();
    poll('another');
    expect(unread()).toBe('another');
  });
  it.each(['cancel', 'timeout'])('drops a late station selection on %s even when the transport finishes', async mode => {
    const reply = deferred();
    vi.stubGlobal('fetch', vi.fn().mockReturnValue(reply.promise));
    const cancel = new AbortController();
    const home = vi.fn();
    const nav = createSessionNavigator(() => 'owner', () => false, home);
    const before = sessionStore.currentSessionId();
    const read = nav.open('b', { station: {
      workspace_id:'one', generation:1, signal:cancel.signal, until:Date.now() + (mode === 'timeout' ? -1 : 10000),
    } });
    if (mode === 'cancel') cancel.abort();
    reply.finish(Response.json({ ...b, metadata: { workspace_generation:1 } }));
    expect(await read).toBe(false);
    expect(sessionStore.currentSessionId()).toBe(before);
    expect(home).not.toHaveBeenCalled();
  });
  it('suppresses an old response even when returning to the same session ID', async () => {
    const old = deferred();
    const fetch = vi.fn().mockReturnValueOnce(old.promise)
      .mockResolvedValueOnce(Response.json(a)).mockResolvedValueOnce(Response.json({...b,title:'当前'}));
    vi.stubGlobal('fetch', fetch);
    const nav = createSessionNavigator(() => 'owner', () => false, vi.fn());
    const first = nav.open('b');
    await nav.open('a');
    expect(await nav.open('b')).toBe(true);
    old.finish(Response.json({...b,title:'过期'}));
    expect(await first).toBe(false);
    expect(sessionStore.currentSession()?.title).toBe('当前');
    expect(sessionStore.selectedReasoningEffort()).toBe('medium');
    expect(sessionStore.selectedAgentName()).toBe('build');
  });
  it('cannot append after a second navigation, owner change, or closing the window', async () => {
    for (const action of ['invalidate', 'identity', 'dispose']) {
      let owner = 'owner', disposed = false;
      const update = vi.fn(), job = deferred();
      const nav = createSessionNavigator(() => owner, () => disposed, vi.fn());
      vi.stubGlobal('fetch', vi.fn(() => job.promise));
      const pending = nav.open('b', {expected:b, onVerified:update});
      if (action === 'identity') owner = 'different';
      if (action === 'invalidate') nav.invalidate();
      if (action === 'dispose') disposed = true;
      job.finish(Response.json(b));
      expect(await pending).toBe(false);
      expect(update).not.toHaveBeenCalled();
      expect(sessionStore.currentSessionId()).toBe('a');
    }
  });
  it.each([{mode:'general'}, {workspace_id:'other'}, {research_id:'other'}, {is_archived:true}, {parent_id:'child'}])(
    'checks a server-side change before committing the draft patch %o', async patch => {
      const update = vi.fn();
      vi.stubGlobal('fetch', vi.fn(async () => Response.json({...b,...patch})));
      const nav = createSessionNavigator(() => 'owner', () => false, vi.fn());
      await expect(nav.open('b', {expected:b, onVerified:update})).rejects.toThrow();
      expect(update).not.toHaveBeenCalled();
      expect(sessionStore.currentSessionId()).toBe('a');
    });
  it('keeps local history for a temporary error and removes a revoked entry', async () => {
    const fetch = vi.fn().mockResolvedValueOnce(new Response(null, {status:503}))
      .mockResolvedValueOnce(new Response(null, {status:403}));
    vi.stubGlobal('fetch', fetch);
    const unavailable = vi.fn();
    sessionStore.setSessionStatus('a', '待处理');
    const nav = createSessionNavigator(() => 'owner', () => false, vi.fn(), unavailable);
    expect(await nav.open('b')).toBe(false);
    expect(unavailable).not.toHaveBeenCalled();
    expect(sessionStore.currentSessionId()).toBe('b');
    expect(await nav.open('b')).toBe(false);
    expect(sessionStore.sessions().map(item=>item.session_id)).toEqual(['a']);
    expect(sessionStore.currentSessionId()).toBe('a');
    expect(sessionStore.getSessionRuntimeState('a').status).toBe('待处理');
    expect(unavailable).toHaveBeenCalledTimes(1);
  });
  it('guards against a pending cached response refilling the cache after an explicit refresh', async () => {
    const old = deferred();
    const fetch = vi.fn().mockReturnValueOnce(old.promise).mockResolvedValueOnce(Response.json(b));
    vi.stubGlobal('fetch', fetch);
    const first = getSession('b');
    expect((await getSession('b', {bustCache:true}))?.title).toBe(b.title);
    old.finish(Response.json({...b,title:'旧缓存'}));
    await first;
    expect((await getSession('b'))?.title).toBe(b.title);
    expect(fetch).toHaveBeenCalledTimes(2);
  });
  it('does not restore stale research metadata or reset the scheduling preference on refresh', () => {
    const result = sessionFromSummary({session_id:'b',mode:'general',research_id:'stale',updated_at:10} as
      Parameters<typeof sessionFromSummary>[0], {...b,scheduler_mode:'chain',metadata:{mode:'research',research_id:'p'}});
    expect(result).toMatchObject({scheduler_mode:'chain',updated_at:10000,mode:'general',research_id:'',
      metadata:{mode:'general',research_id:''}});
    expect(sessionTimestamp(1700000000000)).toBe(1700000000000);
  });
});
