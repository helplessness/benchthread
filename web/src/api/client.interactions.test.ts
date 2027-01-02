import { afterEach, describe, expect, it, vi } from 'vitest';
import { sendMessage, cancelMessage, stopReply, getChatGuidanceQueue, getChatRuntimeStatus, hasActiveChatSocket, respondPermission, respondQuestion, respondQuestions } from './client';
import { sessionStore } from '../stores/session';
import { markAsyncCompletionContinued } from './sessions';

afterEach(() => vi.unstubAllGlobals());

describe('session interaction failures and races', () => {
  it('only stops the observed reply and never falls back to clearing the session or queue', async () => {
    const id = 'mobile-stop';
    sessionStore.setSessionIsRunning(id, true);
    const http = vi.fn()
      .mockResolvedValueOnce(Response.json({session_id:id,reply_id:'first',items:[]}))
      .mockResolvedValueOnce(Response.json({status:'stopping',session_id:id,reply_id:'first'}))
      .mockResolvedValueOnce(Response.json({}, {status:409}))
      .mockResolvedValueOnce(Response.json({}, {status:404}));
    vi.stubGlobal('fetch', http);
    const queue = await getChatGuidanceQueue(id);
    await stopReply(id, queue.reply_id!);
    await expect(stopReply(id, 'first')).rejects.toThrow('回复已变化');
    await expect(stopReply(id, 'unknown')).rejects.toThrow('未能确认');
    await expect(stopReply(id, '')).rejects.toThrow('没有可停止');
    expect(http).toHaveBeenCalledTimes(4);
    for (const [path, opts] of http.mock.calls.slice(1)) {
      expect(path).toContain('/api/chat/stop-reply?session_id=mobile-stop&reply_id=');
      expect(opts).toEqual({method:'POST',redirect:'error'});
    }
    expect(sessionStore.getSessionRuntimeState(id).isRunning).toBe(true);
    sessionStore.setSessionIsRunning(id, false);
  });
  it('keeps queue, in-turn and side-chat receipts scoped to the correct session', async () => {
    const id = 'guidance-receipts';
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({session_id:id,items:[
      {id:'q',mode:'queue',status:'cancelled',message:'相同正文'},
      {id:'p',mode:'queue',status:'pending',deferred_reason:'user_paused',message:'暂不处理'},
      {id:'s',mode:'steer',status:'applied',message:'相同正文'},
      {id:'relay',mode:'steer',source:'side_chat',status:'failed',message:'侧聊'},
    ]}))));
    await getChatGuidanceQueue(id);
    expect(sessionStore.getSessionRuntimeState(id).guidanceStatuses).toEqual({
      q:'cancelled', p:'paused', s:'applied', relay:'failed',
    });
    expect(sessionStore.getSessionRuntimeState('unrelated').guidanceStatuses).toBeUndefined();
  });

  it.each([true, false])('only merges the newest permission poll per session (newest empty: %s)', async empty => {
    const id = `poll-order-${empty}`, other = id + '-other';
    const waiting: Array<(r: Response) => void> = [];
    vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>(resolve => waiting.push(resolve))));
    const response = (session: string, pending: boolean) => new Response(JSON.stringify({
      session_id: session, permission_request: pending ? { session_id: session, request_id: 'live', tool_name: 'read' } : null,
    }));
    const older = getChatRuntimeStatus(id), newer = getChatRuntimeStatus(id), separate = getChatRuntimeStatus(other);
    waiting[1](response(id, !empty)); await newer;
    waiting[0](response(id, empty)); await older;
    waiting[2](response(other, true)); await separate;
    expect(sessionStore.getSessionRuntimeState(id).permissionRequest?.request_id).toBe(empty ? undefined : 'live');
    expect(sessionStore.getSessionRuntimeState(other).permissionRequest?.request_id).toBe('live');
  });
  it('recovers a live native permission for its session only and clears it after resolution', async () => {
    const id='cold-permission', p={session_id:id,request_id:'p1',tool_name:'read',arguments:{name:'demo'}};
    const status = (permission:unknown) => vi.stubGlobal('fetch',vi.fn(async () =>
      new Response(JSON.stringify({session_id:id,permission_request:permission}))));
    status({...p,session_id:'elsewhere'}); await getChatRuntimeStatus(id);
    expect(sessionStore.getSessionRuntimeState(id).permissionRequest).toBeFalsy();
    status(p); await getChatRuntimeStatus(id);
    expect(sessionStore.getSessionRuntimeState(id).permissionRequest).toMatchObject(p);
    status(null); await getChatRuntimeStatus(id);
    expect(sessionStore.getSessionRuntimeState(id).permissionRequest).toBeFalsy();
  });
  it('does not revive an answered permission from an earlier status request',async () => {
    const id='permission-race', p={session_id:id,request_id:'answered',tool_name:'read',arguments:{}};
    let finish!: (response:Response)=>void;
    vi.stubGlobal('fetch',vi.fn(()=>new Promise<Response>(r=>{finish=r;})));
    const poll=getChatRuntimeStatus(id);
    sessionStore.setSessionPermissionRequest(id,p);
    sessionStore.setSessionPermissionRequest(id,null);
    finish(new Response(JSON.stringify({session_id:id,permission_request:p})));
    await poll;
    expect(sessionStore.getSessionRuntimeState(id).permissionRequest).toBeNull();
  });
  it.each([409, 500])('does not consume a continuation without committed server acknowledgment (%s)', async status => {
    const sessionId = `continue-uncommitted-${status}`;
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ detail: 'not committed' }), { status })));
    await expect(markAsyncCompletionContinued(sessionId, 'LOCAL-ORIGINAL')).rejects.toThrow(
      status === 409 ? '尚未确认' : '核对',
    );
    expect(sessionStore.isAsyncJobContinued(sessionId, 'LOCAL-ORIGINAL')).toBe(false);
  });
  it.each([404, 500])('rejects failed answers and permissions (%s)', async status => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ detail: 'temporary failure' }), { status })));
    await expect(respondQuestion('q', 'my answer', 'a')).rejects.toThrow();
    await expect(respondPermission('p', 'once', 'a')).rejects.toThrow();
  });

  it('updates A only when cancellation completes after switching to B', async () => {
    let finish!: (value: Response) => void;
    vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>(resolve => { finish = resolve; })));
    sessionStore.setCurrentSessionId('a');
    sessionStore.setSessionIsRunning('a', true);
    sessionStore.setSessionIsRunning('b', true);
    sessionStore.setSessionStatus('b', 'B running');
    const pending = cancelMessage();
    sessionStore.setCurrentSessionId('b');
    finish(new Response(JSON.stringify({ session_id: 'a', status: 'cancelled' })));
    await pending;
    expect(sessionStore.getSessionRuntimeState('a').isRunning).toBe(false);
    expect(sessionStore.getSessionRuntimeState('b')).toMatchObject({ isRunning: true, status: 'B running' });
  });
});

describe('pending question recovery', () => {
  const pending = (sessionId: string, requestId = 'q-recover') => ({
    request_id: requestId, session_id: sessionId,
    question: { question: '是否继续？', options: [] },
  });
  const status = (sessionId: string, question: unknown) => new Response(JSON.stringify({
    session_id: sessionId, running: true, question_request: question,
  }));

  it('recovers after refresh and preserves the form while polling', async () => {
    const id = 'recover-refresh';
    vi.stubGlobal('fetch', vi.fn(async () => status(id, pending(id))));
    await getChatRuntimeStatus(id);
    const original = sessionStore.getSessionRuntimeState(id).questionRequest;
    expect(original?.request_id).toBe('q-recover');
    await getChatRuntimeStatus(id);
    expect(sessionStore.getSessionRuntimeState(id).questionRequest).toBe(original);
    vi.stubGlobal('fetch', vi.fn(async () => status(id, null)));
    await getChatRuntimeStatus(id);
    expect(sessionStore.getSessionRuntimeState(id).questionRequest).toBeNull();
  });

  it('does not revive a question from a snapshot taken before its answer', async () => {
    const id = 'recover-answer';
    const question = pending(id, 'q-answered');
    sessionStore.setSessionQuestionRequest(id, question);
    sessionStore.addQuestionHistory(question);
    let finish!: (value: Response) => void;
    vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>(resolve => { finish = resolve; })));
    const poll = getChatRuntimeStatus(id);
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}')));
    await respondQuestion(question.request_id, '继续', id);
    finish(status(id, question));
    await poll;
    expect(sessionStore.getSessionRuntimeState(id).questionRequest).toBeNull();
  });

  it('does not erase a new socket question with an older empty snapshot', async () => {
    const id = 'recover-race';
    let finish!: (value: Response) => void;
    vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>(resolve => { finish = resolve; })));
    const poll = getChatRuntimeStatus(id);
    const question = pending(id, 'q-new');
    sessionStore.setSessionQuestionRequest(id, question);
    finish(status(id, null));
    await poll;
    expect(sessionStore.getSessionRuntimeState(id).questionRequest).toBe(question);
  });

  it('restores every pending request after refresh and submits them in one POST', async () => {
    const id = 'recover-group';
    const first = pending(id,'group-first');
    const second = pending(id,'group-second');
    vi.stubGlobal('fetch',vi.fn(async () => new Response(JSON.stringify({
      session_id:id,running:true,question_request:first,question_requests:[first,second],
    }))));
    await getChatRuntimeStatus(id);
    expect(sessionStore.questionHistory().filter(q => q.session_id === id && q.status === 'pending')).toHaveLength(2);
    const post = vi.fn(async (_url: string, _init?: RequestInit) => new Response('{}'));
    vi.stubGlobal('fetch',post);
    await respondQuestions({'group-first':'第一答','group-second':'第二答'},id);
    expect(post).toHaveBeenCalledTimes(1);
    expect(JSON.parse(String(post.mock.calls[0][1]?.body))).toEqual({
      session_id:id,answers:{'group-first':'第一答','group-second':'第二答'},
    });
    expect(sessionStore.questionHistory().filter(q => q.session_id === id && q.status === 'pending')).toHaveLength(0);
  });
});

it('separates background orchestration from an answer that is still generating', async () => {
  const id = 'delivery-background';
  for (const direct of [false, true]) {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({
      session_id:id,running:true,direct_running:direct,harness_running:false,workflow_background_active:true,
    }))));
    await getChatRuntimeStatus(id);
    expect(sessionStore.getSessionRuntimeState(id).deliveryTurnRunning).toBe(direct);
  }
});

it('does not restore a running badge from a poll that predates the final reply', async () => {
  const id = 'finished-delegation';
  let finish!: (response: Response) => void;
  vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>(resolve => { finish = resolve; })));
  sessionStore.setSessionIsRunning(id, true);
  sessionStore.setSessionDeliveryTurnRunning(id, true);
  const poll = getChatRuntimeStatus(id);
  sessionStore.setSessionIsRunning(id, false);
  finish(new Response(JSON.stringify({session_id:id, running:true, direct_running:true})));
  await poll;
  expect(sessionStore.getSessionRuntimeState(id).deliveryTurnRunning).toBe(false);
});

it('normalizes detached async work without claiming the chat composer', async () => {
  const id = 'chat-while-computing';
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({
    session_id: id, running: true, chat_running: false,
    background_running: true, child_session_active: true,
    direct_running: false, harness_running: false, pending_guidance_count: 0,
  }))));
  const runtime = await getChatRuntimeStatus(id);
  expect(runtime).toMatchObject({ running: false, chat_running: false, background_running: true, child_session_active: true });
  expect(sessionStore.getSessionRuntimeState(id).deliveryTurnRunning).toBe(false);
});

it.each([false,true])('only retracts a rejected desktop attempt when the editor confirms restoration (refresh=%s)', async refresh => {
  const id = 'pending-draft-' + refresh;
  const previous = [
    { id:'old', role:'user' as const, content:'相同正文' },
    { id:'answer', role:'assistant' as const, content:'保留原答复' },
  ];
  class Socket {
    static OPEN = 1;
    readyState = 1;
    onopen?: () => void;
    onmessage?: (frame: {data: string}) => void;
    constructor() { queueMicrotask(() => this.onopen?.()); }
    send() {
      if (refresh) sessionStore.setMessages([...previous]);
      queueMicrotask(() => this.onmessage?.({data:JSON.stringify({
        type:'error',code:'draft_not_reserved',error:'请核对原稿',session_id:id,done:true,
      })}));
    }
    close() { this.readyState = 3; }
  }
  vi.stubGlobal('window', {location:{protocol:'http:',host:'localhost'}});
  vi.stubGlobal('WebSocket', Socket);
  const error = vi.spyOn(console,'error').mockImplementation(() => {});
  try {
    sessionStore.setCurrentSessionId(id);
    sessionStore.setMessages([...previous]);
    let retract: (()=>void) | undefined;
    await expect(sendMessage('相同正文', {
      desktopDraft:'test-context', onLocalDraftEcho: remove => { retract = remove; },
    })).rejects.toThrow('请核对原稿');
    expect(sessionStore.messages().length).toBe(refresh ? 2 : 4);
    expect(sessionStore.messages()[1].content).toBe('保留原答复');
    const newer = {id:'new',role:'user' as const,content:'相同正文'};
    sessionStore.setMessages([...sessionStore.messages(),newer]);
    expect(retract).toBeTypeOf('function');
    retract!();
    retract!();
    expect(sessionStore.messages().map(row => row.id)).toEqual(['old','answer','new']);
  } finally { error.mockRestore(); }
});

it('protects a new turn from a stale idle poll even before its socket opens', async () => {
  const id = 'connecting-turn';
  const states: boolean[] = [];
  class Socket {
    static CONNECTING = 0;
    static OPEN = 1;
    static CLOSED = 3;
    readyState = Socket.CONNECTING;
    onopen?: () => void;
    onmessage?: (frame: {data: string}) => void;
    constructor() {
      queueMicrotask(() => {
        states.push(hasActiveChatSocket(id), hasActiveChatSocket('elsewhere'));
        this.readyState = Socket.OPEN;
        this.onopen?.();
      });
    }
    send() {
      states.push(hasActiveChatSocket(id));
      queueMicrotask(() => this.onmessage?.({ data: JSON.stringify({
        type: 'message', session_id: id, role: 'assistant', message_id: 'reply', content: '完成', done: true,
      }) }));
    }
    close() { this.readyState = Socket.CLOSED; }
  }
  vi.stubGlobal('window', { location: { protocol: 'http:', host: 'localhost' } });
  vi.stubGlobal('WebSocket', Socket);
  sessionStore.setCurrentSessionId(id);
  sessionStore.setMessages([]);
  await sendMessage('测试');
  expect(states).toEqual([true, false, true]);
  expect(hasActiveChatSocket(id)).toBe(false);
});

it('can send hi after async acceptance and keeps the manual continuation card', async () => {
  const id = 'async-chat-roundtrip';
  const sent: string[] = [];
  class Socket {
    static CONNECTING = 0;
    static OPEN = 1;
    static CLOSED = 3;
    readyState = Socket.OPEN;
    onopen: (() => void) | null = null;
    onmessage: ((event: { data: string }) => Promise<void>) | null = null;
    onclose: ((event: { code: number }) => void) | null = null;
    constructor() { queueMicrotask(() => this.onopen?.()); }
    send(value: string) {
      const request = JSON.parse(value);
      sent.push(request.message);
      queueMicrotask(() => void this.onmessage?.({ data: JSON.stringify(request.async_continuation_id ? {
        type: 'async_resume_rejected', session_id: id, error: 'async_resume_already_claimed', done: true,
      } : {
        type: 'message', session_id: id, role: 'assistant', done: true,
        content: request.message === 'hi' ? '你好' : '异步任务已受理',
        running: true, chat_running: false, child_session_active: true,
      }) }));
    }
    close() { this.readyState = Socket.CLOSED; queueMicrotask(() => this.onclose?.({ code: 1000 })); }
  }
  vi.stubGlobal('window', { location: { protocol: 'http:', host: 'localhost' } });
  vi.stubGlobal('WebSocket', Socket);
  sessionStore.setCurrentSessionId(id);
  sessionStore.setMessages([]);
  await sendMessage('提交后台任务');
  expect(sessionStore.isRunning()).toBe(false);
  sessionStore.addMessageForSession(id, {
    id: 'completion-card', role: 'assistant', content: '任务完成，点击继续',
    presentation: 'async_completion',
  });
  await expect(sendMessage('继续异步任务 LOCAL-ORIGINAL。', {
    async_continuation_id: 'LOCAL-ORIGINAL',
  })).rejects.toThrow('已领取');
  expect(sessionStore.getSessionRuntimeState(id).status).not.toContain('async_resume');
  expect(sessionStore.messages().some(message => message.content === '继续异步任务 LOCAL-ORIGINAL。')).toBe(false);
  await sendMessage('hi');
  expect(sent).toEqual(['提交后台任务', '继续异步任务 LOCAL-ORIGINAL。', 'hi']);
  expect(sessionStore.isRunning()).toBe(false);
  expect(sessionStore.messages().some(message => message.content === '你好')).toBe(true);
  expect(sessionStore.messages().find(message => message.id === 'completion-card')?.presentation).toBe('async_completion');
});

it.each(['completed', 'partial', 'error', 'queued', 'background', 'other-run', 'external', 'progress', 'cancelled'])(
  'tracks delivered replies for the originating session and limits predictions to live Native replies (%s)',
  async scenario => {
    const id = `prediction-${scenario}`;
    const complete = vi.fn();
    class Socket {
      static CONNECTING = 0;
      static OPEN = 1;
      static CLOSED = 3;
      readyState = Socket.OPEN;
      onopen: (() => void) | null = null;
      onmessage: ((event: { data: string }) => Promise<void>) | null = null;
      onclose: ((event: { code: number }) => void) | null = null;
      constructor() { queueMicrotask(() => this.onopen?.()); }
      send(value: string) {
        const { request_id } = JSON.parse(value);
        const legacy = {
          type: 'message', role: 'assistant', session_id: id, content: '回复内容',
          message_id: 'final-reply', done: true, pending_guidance_count: scenario === 'queued' ? 1 : 0,
          background_running: scenario === 'background',
          presentation: scenario === 'progress' ? 'commentary' : undefined,
        };
        const terminal = {
          protocol: 'tcode.agent.events', protocol_version: '2.0.0',
          event_id: `${id}-finished`, sequence: 2,
          type: scenario === 'error' ? 'run.error' : scenario === 'cancelled' ? 'run.cancelled' : 'run.finished',
          session_id: id, run_id: scenario === 'other-run' ? 'unrelated' : request_id,
          outcome: scenario === 'partial' ? 'partial' : 'completed',
          metadata: scenario === 'cancelled' ? {} : { tcode: { legacy: scenario === 'error'
            ? { type: 'error', session_id: id, error: 'fixture error' } : legacy } },
        };
        queueMicrotask(async () => {
          await this.onmessage?.({ data: JSON.stringify({
            ...terminal, event_id: `${id}-started`, sequence: 1, type: 'run.started',
            agent_id: 'build', metadata: {},
          }) });
          if (scenario === 'external' || scenario === 'progress') {
            sessionStore.setCurrentSessionId('other');
            const message = { message_id: 'final-reply', role: 'assistant', content: '回复内容' };
            await this.onmessage?.({ data: JSON.stringify({
              ...terminal, type: 'message.started', event_id: `${id}-message-start`, metadata: {}, ...message,
            }) });
            await this.onmessage?.({ data: JSON.stringify({
              ...terminal, type: 'message.finished', event_id: `${id}-message-end`, sequence: 3, message,
            }) });
            terminal.sequence = 4;
            terminal.metadata = {};
          }
          const frame = { data: JSON.stringify(terminal) };
          await this.onmessage?.(frame);
          await this.onmessage?.(frame);
        });
      }
      close() { this.readyState = Socket.CLOSED; queueMicrotask(() => this.onclose?.({ code: 1000 })); }
    }
    vi.stubGlobal('window', { location: { protocol: 'http:', host: 'localhost' } });
    vi.stubGlobal('WebSocket', Socket);
    sessionStore.setSessions([{session_id:id, created_at:1, updated_at:1, messages:[]}]);
    sessionStore.setCurrentSessionId(id);
    sessionStore.setMessages([]);
    const sending = sendMessage('测试', {
      runtime_id: scenario === 'external' ? 'codex-cli' : 'tcode-native',
      onNativeReplyCompleted: complete,
    });
    if (scenario === 'error' || scenario === 'cancelled') await expect(sending).rejects.toThrow();
    else await sending;
    if (scenario === 'completed' || scenario === 'partial') expect(complete).toHaveBeenCalledExactlyOnceWith(id, 'final-reply');
    else expect(complete).not.toHaveBeenCalled();
    expect(sessionStore.sessions().find(item => item.session_id === id)?.completed_reply_id)
      .toBe(['completed', 'partial', 'external'].includes(scenario) ? 'final-reply' : undefined);
  },
);


it('blocks continuation dispatch while the same session is switching harness', async () => {
  sessionStore.setCurrentSessionId('switching-session');
  sessionStore.setMessages([]);
  sessionStore.setHarnessSwitchPending('switching-session', true);
  try {
    expect(sessionStore.isHarnessSwitchPending('other-session')).toBe(false);
    await expect(sendMessage('继续异步任务')).rejects.toThrow('Harness 正在切换');
    expect(sessionStore.messages()).toHaveLength(0);
  } finally {
    sessionStore.setHarnessSwitchPending('switching-session', false);
  }
});
