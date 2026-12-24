import { afterEach, expect, it, vi } from 'vitest';
import { getChatRuntimeStatus, hasActiveChatSocket, sendMessage } from './chat';
import { sessionStore } from '../stores/session';
import { fileSession, readSite, type Station } from './space';

vi.mock('../siteSession', async importOriginal => ({
  ...await importOriginal<typeof import('../siteSession')>(), namedSite: true, siteSocket: async () => [],
}));

afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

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

it('drops a late file response after switching identities and does not retry refusals', async () => {
  const c = new AbortController();
  const f = vi.fn(async () => { throw Error('拒绝'); });
  await expect(readSite(c.signal, f)).rejects.toThrow('拒绝');
  expect(f).toHaveBeenCalledTimes(1);
  await expect(readSite(c.signal, async () => { c.abort(); return 1; })).rejects.toMatchObject({name: 'AbortError'});
});
