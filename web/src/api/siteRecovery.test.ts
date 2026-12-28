import { afterEach, expect, it, vi } from 'vitest';
import { getChatRuntimeStatus, hasActiveChatSocket, sendMessage } from './chat';
import { sessionStore } from '../stores/session';
import { FileNameConflict, fileSession, listSiteFiles, readSite, type Station } from './space';
import { openFileView } from './computeFiles';

vi.mock('../siteSession', async importOriginal => ({
  ...await importOriginal<typeof import('../siteSession')>(), namedSite: true, siteSocket: async () => [],
}));

afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

it.each(['busy', 'duplicate', 'switched', 'changed', 'unavailable',
  'claim','claimPending','claimStale','claimOther','claimBusy'])(
  'a refused turn owns its final snapshot even when the peer closes first (%s)', async mode => {
    const id = 'other-client-' + mode;
    const resume = mode.startsWith('claim');
    const identifier = 'exec-' + '7'.repeat(32);
    const initial = [{ id: 'first', role: 'user', content: '原来的问题' }];
    const winner = { id: 'other', role: 'user', content: '另一端已发送' };
    const running = mode !== 'duplicate';
    const sends = vi.fn(), delivery = vi.fn();
    let reads = 0, statuses = 0;
    class Socket {
      static CONNECTING = 0;
      static OPEN = 1;
      readyState = 1;
      onopen?: () => void;
      onmessage?: (frame: {data: string}) => void;
      onclose?: (event: {code: number}) => void;
      constructor() { queueMicrotask(() => this.onopen?.()); }
      send() {
        sends();
        queueMicrotask(() => {
          this.onmessage?.({ data: JSON.stringify(resume && mode !== 'claimBusy' ? {
            type: 'async_resume_rejected', session_id: id, done: true,
            error: mode === 'claimOther' ? 'async_resume_original_context_unavailable' : 'async_resume_already_claimed',
          } : { type: 'run_conflict', session_id: id, running, done: true,
            reason: running ? 'session_busy' : 'duplicate_completed' }) });
          this.close();
        });
      }
      close() {
        if (this.readyState === 3) return;
        this.readyState = 3;
        this.onclose?.({ code: 1000 });
      }
    }
    const row = (version: string) => ({session_id: id, metadata: {chat_version: version}} as any);
    vi.stubGlobal('window', { location: { protocol: 'http:', host: 'localhost' } });
    vi.stubGlobal('WebSocket', Socket);
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.startsWith('/api/chat/status/')) {
        statuses++;
        return Response.json({ session_id: id, running: true });
      }
      expect(url).toBe('/api/sessions/' + id);
      reads++;
      await Promise.resolve();
      if (mode === 'unavailable') return new Response('', {status: 503});
      if (mode === 'switched') sessionStore.setSessions([]);
      if (mode === 'changed') sessionStore.setSessions([row('newer')]);
      if (mode === 'claimStale') sessionStore.setSessions([]);
      if (resume) {
        const next = row('next');
        next.metadata.async_completion_events = [{
          identifier, continuation_status: mode === 'claim' || mode === 'claimStale' ? 'continued' : 'available',
        }];
        return Response.json({ ...next, messages: [...initial, winner] });
      }
      return Response.json({ ...row('next'), messages: [...initial, winner] });
    }));
    sessionStore.setSessions([row('initial')]);
    sessionStore.setCurrentSessionId(id);
    sessionStore.setMessages([...initial] as any);
    const result = sendMessage('保留为草稿', {onDraftDelivery: delivery,
      async_continuation_id: resume ? identifier : undefined});
    if (resume) {
      const expected = mode === 'claimOther' ? '原会话' : mode === 'claimBusy' ? '另一条消息' : '已领取';
      await expect(result).rejects.toThrow(expected);
    } else await result;
    await new Promise(resolve => setTimeout(resolve, 0));
    expect([sends.mock.calls.length, reads, statuses]).toEqual([1, 1, 0]);
    expect(delivery.mock.calls.flat()).toEqual(['sent', 'rejected']);
    expect(hasActiveChatSocket(id)).toBe(false);
    expect(sessionStore.getSessionRuntimeState(id).status).not.toContain('断开');
    if (resume) {
      expect(sessionStore.getSessionRuntimeState(id).status).not.toContain('async_resume');
      expect(sessionStore.messages().some(m => m.content === '保留为草稿')).toBe(false);
      if (mode === 'claimStale') {
        expect(sessionStore.sessions()).toHaveLength(0);
        expect(sessionStore.messages().some(m => m.id === winner.id)).toBe(false);
      } else {
        expect(sessionStore.currentSession()?.metadata?.async_completion_events?.[0]?.continuation_status)
          .toBe(mode === 'claim' ? 'continued' : 'available');
      }
      return;
    }
    if (mode === 'switched') {
      expect(sessionStore.sessions()).toHaveLength(0);
      expect(sessionStore.messages().some(m => m.id === 'other')).toBe(false);
      return;
    }
    const discard = mode === 'changed' || mode === 'unavailable';
    expect(sessionStore.messages().map(m => m.id)).toEqual(discard ? ['first'] : ['first', 'other']);
    expect(sessionStore.currentSession()?.metadata?.chat_version)
      .toBe(mode === 'changed' ? 'newer' : discard ? 'initial' : 'next');
    expect(sessionStore.getSessionRuntimeState(id).isRunning).toBe(running);
  },
);

it.each(['running', 'complete', 'outage', 'removed', 'newer'])(
  'reconciles an unexpected close once and ignores superseded runtime replies (%s)', async mode => {
    const id = 'interrupted-' + mode;
    const row = (version: string) => ({session_id: id, metadata: {chat_version: version}} as any);
    const sends = vi.fn(), delivery = vi.fn();
    let reads = 0, statuses = 0;
    class InterruptedSocket {
      static CONNECTING = 0;
      static OPEN = 1;
      readyState = 1;
      onopen?: () => void;
      onclose?: (event: {code: number}) => void;
      constructor() { queueMicrotask(() => this.onopen?.()); }
      send() {
        sends();
        queueMicrotask(() => { this.readyState = 3; this.onclose?.({ code: 1006 }); });
      }
    }
    vi.stubGlobal('window', { location: { protocol: 'http:', host: 'localhost' } });
    vi.stubGlobal('WebSocket', InterruptedSocket);
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.startsWith('/api/chat/status/')) {
        statuses++;
        if (mode === 'removed') sessionStore.setSessions([]);
        if (mode === 'outage') return new Response('', {status: 503});
        return Response.json({ session_id: id, running: mode !== 'complete' });
      }
      expect(url).toBe('/api/sessions/' + id);
      reads++;
      if (mode === 'outage') return new Response('', {status: 503});
      if (mode === 'newer') {
        sessionStore.setSessions([row('fresh')]);
        sessionStore.setSessionIsRunning(id, false);
        sessionStore.setSessionStatus(id, '已在另一端完成');
      }
      return Response.json({ ...row('returned'), messages: [{id: 'found', role: 'user', content: '已收到'}] });
    }));
    sessionStore.setSessions([row('first')]);
    sessionStore.setCurrentSessionId(id);
    sessionStore.setMessages([]);
    await sendMessage('只发一次', {onDraftDelivery: delivery});
    expect([sends.mock.calls.length, reads, statuses]).toEqual([1, mode === 'removed' ? 0 : 1, 1]);
    expect(delivery.mock.calls.flat()).toEqual(['sent']);
    expect(hasActiveChatSocket(id)).toBe(false);
    const visible = mode === 'running' || mode === 'complete';
    expect(sessionStore.messages().some(m => m.id === 'found')).toBe(visible);
    if (mode === 'removed') { expect(sessionStore.sessions()).toHaveLength(0); return; }
    expect(sessionStore.currentSession()?.metadata?.chat_version)
      .toBe(visible ? 'returned' : mode === 'newer' ? 'fresh' : 'first');
    const runtime = sessionStore.getSessionRuntimeState(id);
    if (mode === 'newer') expect(runtime.status).toBe('已在另一端完成');
    expect(runtime.isRunning).toBe(mode === 'running' || mode === 'outage');
  },
);

it.each(['draft', 'receipt', 'retained tools'])('uses the visible station version only for its receipt (%s)', async mode => {
  const resume = mode !== 'draft';
  const id = 'paired-' + mode, identifier = 'exec-' + '8'.repeat(32);
  const card = {id: 'msg-async-continuation-' + identifier, presentation: 'async_completion',
    role: 'assistant' as const, content: 'done'};
  const shown = [card, {id: 'a',role:'assistant' as const, content:'from Web'}];
  const versions: string[] = [];
  class Socket {
    static CONNECTING = 0;
    static OPEN = 1;
    readyState = 1;
    onopen?: () => void;
    onmessage?: (frame: {data: string}) => void;
    constructor() { queueMicrotask(() => this.onopen?.()); }
    send(payload: string) {
      versions.push(JSON.parse(payload).chat_version);
      queueMicrotask(() => this.onmessage?.({ data: JSON.stringify({
        type: 'error', session_id: id, code: 'context_stale', error: '版本冲突', done:true,
      }) }));
    }
    close() { this.readyState = 3; }
  }
  vi.stubGlobal('window', { location: { protocol: 'http:', host: 'localhost' } });
  vi.stubGlobal('WebSocket', Socket);
  let preflight = resume;
  const fetch = vi.fn(async () => {
    if (preflight) {
      preflight = false;
      return Response.json({session_id:id, metadata:{chat_version:'rendered',chat_history_confirmed:true,
        async_completion_events:[{identifier,continuation_status:'available'}]}, messages:shown});
    }
    return Response.json({session_id:id,metadata:{chat_version:'latest'},
      messages:[...shown, {id:'new',role:'user',content:'更新'}]});
  });
  vi.stubGlobal('fetch', fetch);
  sessionStore.setSessions([{session_id:id, metadata:{chat_version:'draft'}} as any]);
  sessionStore.setCurrentSessionId(id);
  sessionStore.setMessages(mode === 'retained tools'
    ? [card, {...shown[1], tool_calls: [{tool_name: 'read', arguments: {}}]}] : shown);
  await expect(resume ? sendMessage('继续异步任务 ' + identifier + '。', {async_continuation_id:identifier})
    : sendMessage('原来的草稿')).rejects.toThrow(resume ? '本次未继续' : '版本冲突');
  expect(versions).toEqual([resume ? 'rendered' : 'draft']);
  expect(fetch).toHaveBeenCalledTimes(resume ? 2 : 1);
  expect(sessionStore.messages()[0]).toBe(card);
  expect(sessionStore.messages().map(item => item.content)).toEqual(['done', 'from Web', '更新']);
  expect(sessionStore.currentSession()?.metadata?.chat_version).toBe('latest');
});

it.each(['unknown', 'changed', 'another-session', 'switched', 'offline', 'taken'])(
  'never sends a receipt action with an unresolved station history (%s)', async mode => {
    const id = 'check-' + mode, identifier = 'exec-' + '4'.repeat(32);
    const card = {id:'msg-async-continuation-' + identifier, presentation:'async_completion',
      role:'assistant' as const, content:'done'};
    const socket = vi.fn();
    const fetch = vi.fn(async () => {
      if (mode === 'switched') sessionStore.setCurrentSessionId('elsewhere');
      if (mode === 'offline') return new Response(null, {status:503});
      return Response.json({
        session_id: mode === 'another-session' ? 'foreign' : id,
        metadata:{chat_version:'new',chat_history_confirmed:mode !== 'unknown',
          async_completion_events:[{identifier,continuation_status:mode === 'taken' ? 'continued' : 'available'}]},
        messages: mode === 'changed' ? [card, {id:'q',role:'user',content:'更新'}] : [card],
      });
    });
    vi.stubGlobal('WebSocket', socket);
    vi.stubGlobal('fetch', fetch);
    sessionStore.setSessions([{session_id:id, metadata:{chat_version:'draft'}} as any]);
    sessionStore.setCurrentSessionId(id);
    sessionStore.setMessages([card]);
    await expect(sendMessage('继续异步任务 ' + identifier + '。', {async_continuation_id:identifier}))
      .rejects.toThrow('本次未继续');
    expect(socket).not.toHaveBeenCalled();
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(sessionStore.sessions()[0].metadata?.chat_version).toBe('draft');
    if (mode === 'changed') expect(sessionStore.messages().map(m => m.id)).toEqual([card.id, 'q']);
    if (mode === 'taken') expect(sessionStore.currentSession()?.metadata?.async_completion_events?.[0]?.continuation_status)
      .toBe('continued');
  });

it('recovers a silent admitted socket only from a new snapshot with the original user turn', async () => {
  const id = 'interrupted-at-terminal';
  const sent: string[] = [];
  let admitted!: () => void;
  const accepted = new Promise<void>(resolve => { admitted = resolve; });
  let idle = true, version = 'initial', user = 'wrong-id', reads = 0;
  class Socket {
    static CONNECTING = 0;
    static OPEN = 1;
    readyState = 1;
    onopen?: () => void;
    onmessage?: (frame: {data: string}) => void;
    constructor() { queueMicrotask(() => this.onopen?.()); }
    send(payload: string) {
      const r = JSON.parse(payload);
      sent.push(r.message);
      queueMicrotask(() => this.onmessage?.({ data: JSON.stringify({
        type: 'session', session_id: id, accepted_request_id: r.request_id, user_message_id: 'original',
      }) }));
    }
    close() { this.readyState = 3; }
  }
  vi.stubGlobal('window', { location: { protocol: 'http:', host: 'localhost' } });
  vi.stubGlobal('WebSocket', Socket);
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    if (url.includes('/chat/status/')) return Response.json({ session_id: id, running: !idle, chat_running: !idle });
    if (url.startsWith('/api/sessions/')) {
      reads++;
      return Response.json({ session_id: id, metadata: { chat_version: version },
        messages: [{ role: 'user', content: '一次', id: user }, { role: 'assistant', content: '原回复', id: 'a' }] });
    }
    throw Error(url);
  }));
  vi.useFakeTimers({ toFake: ['Date'] });
  sessionStore.setSessions([{ session_id: id, metadata: { chat_version: version } } as any]);
  sessionStore.setCurrentSessionId(id);
  sessionStore.setMessages([]);
  const turn = sendMessage('一次', { onSiteAdmission: admitted });
  await Promise.race([accepted, turn.then(() => { throw Error('early completion'); })]);
  const poll = async () => {
    await getChatRuntimeStatus(id);
    await new Promise<void>(resolve => setTimeout(resolve, 0));
  };
  await poll(); await poll();
  vi.setSystemTime(Date.now() + 10_000);
  await poll();
  idle = false; await poll();
  idle = true; await poll();
  expect(reads).toBe(0);
  await poll();
  expect(reads).toBe(1);
  version = 'fresh'; await poll();
  expect(hasActiveChatSocket(id)).toBe(true);
  expect(sessionStore.messages().some(message => message.content === '原回复')).toBe(false);
  user = 'original'; await poll();
  await turn;
  expect(hasActiveChatSocket(id)).toBe(false);
  expect(sent).toEqual(['一次']);
  expect(sessionStore.messages().map(m => m.content)).toEqual(['一次', '原回复']);
  expect(sessionStore.currentSession()?.metadata?.chat_version).toBe('fresh');
  expect(sessionStore.getSessionRuntimeState(id).deliveryTurnRunning).toBe(false);
});

it.each(['admitted', 'wrong-receipt', 'conflict', 'late'])('reads the visible history after a %s site error without another send', async mode => {
  const id = 'site-error-' + mode;
  const messages = [{ role: 'user', content: '旧问题', id: 'u0' }, { role: 'assistant', content: '旧回答', id: 'a0' }];
  let sends = 0, reads = 0;
  class Socket {
    static CONNECTING = 0;
    static OPEN = 1;
    readyState = 1;
    onopen?: () => void;
    onclose?: (event: { code: number }) => void;
    onmessage?: (frame: {data: string}) => void;
    constructor() { queueMicrotask(() => this.onopen?.()); }
    send(payload: string) {
      sends++;
      const request = JSON.parse(payload);
      const frame = (data: object) => this.onmessage?.({ data: JSON.stringify({ session_id: id, ...data }) });
      queueMicrotask(() => {
        if (mode !== 'conflict') frame({ type: 'session', accepted_request_id: request.request_id, user_message_id: 'u1' });
        frame({ type: 'error', code: mode === 'conflict' ? 'context_stale' : 'provider_failed', error: '未完成', done: true });
        this.close();
      });
    }
    close() {
      if (this.readyState === 3) return;
      this.readyState = 3;
      this.onclose?.({ code: 1000 });
    }
  }
  vi.stubGlobal('window', { location: { protocol: 'http:', host: 'localhost' } });
  vi.stubGlobal('WebSocket', Socket);
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    if (url !== '/api/sessions/' + id) throw Error(url);
    reads++;
    if (mode === 'late') sessionStore.setSessions([{ session_id: id, metadata: { chat_version: 'newer' } } as any]);
    return Response.json({ session_id: id, metadata: { chat_version: 'current' },
      messages: [...messages, { role: 'user', id: mode === 'wrong-receipt' ? 'other' : 'u1',
        content: mode === 'conflict' ? '另一端发送' : '这一次' }, { role: 'assistant', id: 'a1', content: '服务端记录' }] });
  }));
  sessionStore.setSessions([{ session_id: id, metadata: { chat_version: 'initial' } } as any]);
  sessionStore.setCurrentSessionId(id);
  sessionStore.setMessages([...messages] as any);
  const admit = vi.fn();
  await expect(sendMessage('这一次', { onSiteAdmission: admit })).rejects.toThrow('未完成');
  expect([sends, reads, admit.mock.calls.length]).toEqual([1, 1, mode === 'conflict' ? 0 : 1]);
  expect(sessionStore.currentSession()?.metadata?.chat_version)
    .toBe(mode === 'late' ? 'newer' : mode === 'wrong-receipt' ? 'initial' : 'current');
  const shown = sessionStore.messages().map(item => item.content);
  expect(shown).toContain('旧回答');
  expect(shown.includes('服务端记录')).toBe(mode === 'admitted' || mode === 'conflict');
  if (mode === 'conflict') expect(shown).toEqual(['旧问题', '旧回答', '另一端发送', '服务端记录']);
  expect(hasActiveChatSocket(id)).toBe(false);
});

it.each(['reserve','part','seal','partial','unverified'])('recovers %s via the original transfer receipt', async mode => {
  const file = new File([new Uint8Array(4100)], 'test.txt');
  const client = fileSession('project', {} as Station, false);
  const writes: number[] = [];
  const ops: string[] = [];
  let sealed = false, received = 0, id = '', manifest: any;
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
    const op = url.split('/').pop()!;
    ops.push(op);
    if (op === 'open') return Response.json({binding: 'one'});
    if (op === 'reserve') {
      ({ id, manifest } = JSON.parse(init.body as string));
      if (mode === 'reserve') return new Response(null, { status: 503 });
    }
    if (op === 'part') {
      const cursor = new Headers(init.headers).get('X-Artifact-Part');
      expect(cursor).toBe(['one', id, 0, received].join('.'));
      if (mode === 'partial' && ops.filter(s => s === 'part').length === 1) throw new TypeError('network');
      writes.push(received);
      received += (init.body as Blob).size;
      if (mode === 'part' || mode === 'unverified') throw new TypeError('lost ack');
      return Response.json({id, received});
    }
    if (op === 'seal') {
      sealed = true;
      if (mode === 'seal') throw new TypeError('lost ack');
    }
    if (op === 'receipt') {
      expect(JSON.parse(init.body as string)).toEqual({id, binding: 'one'});
      if (mode === 'unverified') return Response.json({id: 'other'});
    }
    return Response.json(sealed ? {id, state: 'sealed', manifest, ref: {version: 'ok'}} :
      {id, state: 'receiving', received: [received]});
  }));
  await client.open();
  const result = client.upload(file, file.name, () => {});
  if (mode === 'unverified') {
    await expect(result).rejects.toThrow('校验');
    expect(ops).not.toContain('seal');
  } else {
    await expect(result).resolves.toMatchObject({ version: 'ok' });
    expect(ops.filter(op => op === 'seal')).toHaveLength(1);
  }
  expect(ops.filter(op => op === 'reserve')).toHaveLength(1);
  expect(ops.filter(op => op === 'receipt')).toHaveLength(1);
  expect(writes).toEqual(mode === 'partial' ? [0, 2050] : [0]);
  client.close();
});

it.each(['same','changed','different-channel','absent','revoked','regular-upload'])(
  'resolves a name collision only by an exact verified attachment reference (%s)', async mode => {
    const file = new File(['data'], 'orbit.txt');
    const client = fileSession('project', {} as Station, false);
    const calls: string[] = [];
    const ref = {kind:'artifact',version:'v1',artifact_id:'object-A'};
    const entry = {name:file.name,count:1,size:file.size,ref};
    let manifest: {files:{sha256:string}[]};
    vi.stubGlobal('fetch', vi.fn(async (url:string, init:RequestInit) => {
      const op = url.split('/').pop()!;
      calls.push(op);
      const data = JSON.parse(init.body as string);
      if (op === 'open') return Response.json({binding:'mine'});
      expect(data.binding).toBe('mine');
      if (op === 'reserve') {
        manifest=data.manifest;
        return Response.json({detail:'name_conflict'}, {status:409});
      }
      if (op === 'list') {
        expect(data.name).toBe(file.name);
        return Response.json({entries:mode==='absent'?[]:[entry],next:null});
      }
      expect(data.ref).toEqual(ref);
      if (op === 'stat') {
        if (mode === 'changed') manifest.files[0].sha256 = '0'.repeat(64);
        return Response.json({...entry,manifest,ref:mode==='different-channel'?{...ref,version:'v2'}:ref});
      }
      if (op === 'verify') return mode==='revoked' ? Response.json({detail:'authorization_revoked'},{status:403})
        : Response.json({valid:true});
      throw Error('Unexpected write or download: ' + op);
    }));
    await client.open();
    const task = client.upload(file, file.name, vi.fn(), mode!=='regular-upload');
    if (mode === 'same') {
      await expect(task).resolves.toEqual(ref);
      expect(calls).toEqual(['open','reserve','list','stat','verify']);
    } else if (mode === 'revoked') await expect(task).rejects.toThrow('权限');
    else await expect(task).rejects.toBeInstanceOf(FileNameConflict);
    if (mode === 'regular-upload') expect(calls).toEqual(['open','reserve']);
    expect(calls.filter(op => ['part','seal','delete','read'].includes(op))).toEqual([]);
    client.close();
  }
);

it.each(['deadline', 'closed'])('stops an in-flight station file list when %s', async mode => {
  const owner = new AbortController();
  const deadline = new AbortController();
  const timeout = vi.spyOn(AbortSignal, 'timeout').mockImplementation(ms =>
    ms === 90000 ? deadline.signal : new AbortController().signal);
  const retry = vi.fn();
  const calls: string[] = [];
  vi.stubGlobal('fetch', async (url: string) => {
    const action = url.split('/').pop()!;
    calls.push(action);
    if (action === 'open') return Response.json({binding:'verified'});
    (mode === 'deadline' ? deadline : owner).abort();
    return Response.json({items:['stale']});
  });
  try {
    const station: Station = {site:'', binding:'', label:'lab', account:'account', tenant:'tenant', origin:'https://lab.test'};
    await expect(listSiteFiles('demo', station, 0, owner.signal, retry)).rejects.toMatchObject({name:'AbortError'});
    expect(calls).toEqual(['open','list']);
    expect(retry).not.toHaveBeenCalled();
  } finally {
    timeout.mockRestore();
  }
});

it.each(['success','retry','refused','changed','closed','failed','list'])(
  'opens the selected result without enumerating unrelated personal files (%s)', async mode => {
    const ref = {kind:'artifact_bundle', space_id:'W', service_id:'lab', bundle_id:'test', version:'v1'};
    const client = fileSession('project', {} as Station, false);
    const calls: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (url:string, init: RequestInit) => {
      const op = url.split('/').pop()!;
      calls.push(op);
      if (op === 'open') return Response.json({binding:'verified'});
      const args = JSON.parse(init.body as string);
      expect(args.binding).toBe('verified');
      if (op === 'list' && mode === 'list') return Response.json({entries:[]});
      expect(op).toBe('stat');
      expect(args.ref).toEqual(ref);
      if ((mode === 'retry' && calls.length===2) || mode === 'failed') return new Response(null,{status:503});
      if (mode === 'refused') return new Response(null,{status:403});
      if (mode === 'closed') client.close();
      return Response.json({ref:mode === 'changed' ? {...ref,version:'v2'} : ref});
    }));
    const request = openFileView(client, mode === 'list' ? undefined : ref);
    if (mode === 'list') {
      await expect(request).resolves.toMatchObject({page:{entries:[]}});
      expect(calls).toEqual(['open','list']);
    } else {
      if (['refused','closed','changed','failed'].includes(mode)) await expect(request).rejects.toBeDefined();
      else await expect(request).resolves.toMatchObject({bundle:{ref}});
      expect(calls).toEqual(['retry','failed'].includes(mode) ? ['open','stat','stat'] : ['open','stat']);
    }
    client.close();
  });

it.each([503,403])('lists files on the active result binding without reopening and only retries transport failure (%i)', async status => {
  const client = fileSession('project', {} as Station, false);
  const calls: string[] = [];
  const ref = {kind:'bundle',bundle_id:'bundle',version:'v1'};
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    const op = url.split('/').pop()!;
    calls.push(op);
    if (op === 'open') return Response.json({binding:'active'});
    const args = JSON.parse(String(init.body));
    expect(args.binding).toBe('active');
    if (op === 'stat') return Response.json({ref});
    expect(args.offset).toBe(0);
    if (calls.length===3) return new Response(null,{status});
    return Response.json({entries:[],next:null});
  });
  await openFileView(client,ref);
  if (status===403) await expect(client.list()).rejects.toBeDefined();
  else await expect(client.list()).resolves.toEqual({entries:[],next:null});
  expect(calls).toEqual(['open','stat','list',...(status===503?['list']:[])]);
  client.close();
});

it('drops a late file response after switching identities and does not retry refusals', async () => {
  const c = new AbortController();
  const f = vi.fn(async () => { throw Error('拒绝'); });
  await expect(readSite(c.signal, f)).rejects.toThrow('拒绝');
  expect(f).toHaveBeenCalledTimes(1);
  await expect(readSite(c.signal, async () => { c.abort(); return 1; })).rejects.toMatchObject({name: 'AbortError'});
});
