import { afterEach, expect, it, vi } from 'vitest';
import { chatWithSubagent, controlWorkerExecution, getSideChats, getSubagents, injectSideChat } from './subagents';
import { forkSession } from './sessions';
import { confirmOutcomeResult } from './chat';
import { sessionStore } from '../stores/session';
import { toInlineHref } from '../utils/inlineFiles';
import { resolveCitation } from './evidence';

afterEach(() => vi.unstubAllGlobals());

it('edits, branches and accepts only the selected child, even when the parent is running', async () => {
  const parent = 'side-actions-parent', child = 'side/actions';
  const requests: Array<[string, Record<string, unknown>]> = [];
  vi.stubGlobal('fetch', vi.fn(async (url: string, options: RequestInit) => {
    requests.push([url, JSON.parse(String(options.body))]);
    return Response.json({status:'accepted', session_id:child, confirmation_state:'accepted',
      verification:{advisory:true, verification_status:'UNVERIFIED', delivery_state:'accepted'},
      session:{session_id:'new', messages:[]}});
  }));
  const previous = sessionStore.currentSessionId();
  sessionStore.switchSession(parent);
  sessionStore.setSessionIsRunning(parent, true);
  sessionStore.setMessages([{id:'same',role:'assistant',content:'主会话'}]);
  try {
    await chatWithSubagent(parent, child, '只改这里', {integrateToParent:false, background:true, editMessageId:'prompt'});
    await forkSession(child, 'same', parent);
    await confirmOutcomeResult({sessionId:child, parentSessionId:parent, messageId:'same', decision:'accept', clientRequestId:'ok'});
    expect(requests).toEqual([
      ['/api/subagents/chat', {parent_session_id:parent,subagent_session_id:child,message:'只改这里',
        edit_message_id:'prompt',background:true,integrate_to_parent:false}],
      ['/api/sessions/side%2Factions/fork', {message_id:'same',parent_session_id:parent}],
      ['/api/chat/outcome-confirmation', expect.objectContaining({session_id:child,parent_session_id:parent,decision:'accept'})],
    ]);
    expect(sessionStore.currentSessionId()).toBe(parent);
    expect(sessionStore.isRunning()).toBe(true);
    expect(sessionStore.messages()).toEqual([{id:'same',role:'assistant',content:'主会话'}]);
  } finally {
    sessionStore.setSessionIsRunning(parent, false);
    sessionStore.switchSession(previous || '');
  }
});

it('uses a scoped file URL and sends the exact side id when reading a citation', async () => {
  for (const path of ['upload/a.png', '/workspace/outputs/文档.zip']) {
    const url = new URL(toInlineHref(path, 'demo', true, 'side-one'), 'http://localhost');
    expect(url.searchParams.get('side_session_id')).toBe('side-one');
    expect(url.searchParams.get('workspace_id')).toBe('demo');
    expect(url.pathname).toBe(path.endsWith('zip') ? '/api/files/download' : '/api/files/inline');
  }
  expect(toInlineHref('upload/a.png', 'demo')).not.toContain('side_session_id');
  const fetchMock = vi.fn().mockResolvedValue(Response.json({state:'available'}));
  vi.stubGlobal('fetch', fetchMock);
  await resolveCitation({kind:'evidence', id:'ev-one', side_session_id:'side-one'}, 'demo', 'main', new AbortController().signal);
  expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({
    session_id:'main', workspace_id:'demo', side_session_id:'side-one', kind:'evidence', id:'ev-one',
  });
});

it('resumes the same task with explicit limits and surfaces budget rejection', async () => {
  const fetchMock = vi.fn().mockResolvedValue({ok:false, json:async()=>({detail:'预算已耗尽'})});
  vi.stubGlobal('fetch', fetchMock);
  await expect(controlWorkerExecution('worker/a', 'task/b', 'resume', {tokens:200})).rejects.toThrow('预算已耗尽');
  expect(fetchMock).toHaveBeenCalledExactlyOnceWith('/api/subagents/worker%2Fa/tasks/task%2Fb/control', {
    method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:'resume',tokens:200}),
  });
});

it('keeps side chats out of the main collaboration API projection', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
    ok: true,
    json: async () => ({ subagents: [
      { session_id: 'worker', side_question: false },
      { session_id: 'side', side_question: true },
    ] }),
  }));
  expect(await getSubagents('side-isolation-test')).toEqual([{ session_id: 'worker', side_question: false }]);
});

it('does not restore stale tabs if the user switches sessions while reading the body', async () => {
  const controller = new AbortController();
  const fetchMock = vi.fn().mockResolvedValue({
    ok: true, json: async () => {
      controller.abort();
      return { side_chats: [{ session_id: 'moved' }] };
    },
  });
  vi.stubGlobal('fetch', fetchMock);
  await expect(getSideChats('old', controller.signal)).rejects.toMatchObject({ name: 'AbortError' });
  expect(fetchMock).toHaveBeenCalledWith('/api/sessions/old/side-chats', {cache:'no-store', signal: controller.signal});
});

it('does not turn a temporary list failure into an empty set of saved tabs', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
    ok: false, json: async () => ({ detail: '暂时不可用' }),
  }));
  await expect(getSideChats('main')).rejects.toThrow('暂时不可用');
});

it('injects directly without changing the main composer draft or sending a new turn', async () => {
  const fetchMock = vi.fn().mockResolvedValue({
    ok: true, json: async () => ({ status: 'injected', mode: 'context', message_count: 4, duplicate: false }),
  });
  vi.stubGlobal('fetch', fetchMock);
  expect((await injectSideChat('main', 'side')).mode).toBe('context');
  expect(fetchMock).toHaveBeenCalledExactlyOnceWith('/api/sessions/main/side-chats/side/inject', { method: 'POST' });
});
