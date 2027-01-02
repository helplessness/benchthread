import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createRoot, createSignal } from 'solid-js';
import type { AttachedFile } from '../../stores/composer';
import { createComposerPrediction, latestAssistantReply } from './createComposerPrediction';
import { createFileMentions } from './createFileMentions';
import { createGuidanceQueue, reconcileQueuedMessages } from './createGuidanceQueue';
import { reportPausedQueue } from '../../api/queueSync';

// Effects and onMount must run as in the browser, even under the node test runner.
vi.mock('solid-js', () => vi.importActual('solid-js/dist/solid.js'));
const api = vi.hoisted(() => ({
  searchWorkspaceFiles: vi.fn(), getChatGuidanceQueue: vi.fn(), deleteChatGuidanceItem: vi.fn(),
}));
const store = vi.hoisted(() => ({
  currentSessionId: () => 'session-1' as string | null,
  messages: () => [{metadata:{guidance:{id:'delivered'}}}, {metadata:{guidance:{id:'ordinary'}}}],
  isRunning: (): boolean => false,
  setIsRunning: vi.fn(), setStatus: vi.fn(),
}));
const site = vi.hoisted(() => ({ enabled: false }));
vi.mock('../../siteSession', async importOriginal => ({
  ...await importOriginal<typeof import('../../siteSession')>(),
  get namedSite() { return site.enabled; },
  capabilities: () => ({ execution: false, chat_guidance: true }),
}));
vi.mock('../../api/client', () => api);
vi.mock('../../stores/session', () => ({ sessionStore: store }));

const file = (path: string) => ({
  name: path, path, type: 'file' as const, size: 10, modified_at: 0, origin: 'uploaded' as const,
});
const disposers: Array<() => void> = [];

function mentions() {
  return createRoot(dispose => {
    disposers.push(dispose);
    const [input, setInput] = createSignal('@report');
    const [attachedFiles, setAttachedFiles] = createSignal<AttachedFile[]>([]);
    const controls = createFileMentions({
      input, setInput, attachedFiles, setAttachedFiles, feedback:vi.fn(),
      workspaceId: () => 'workspace-1', textarea: () => undefined,
      autoSizeTextarea: vi.fn(), closeCommandMenu: vi.fn(),
    });
    return { ...controls, input, attachedFiles, dispose };
  });
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.clearAllMocks();
  store.currentSessionId = () => 'session-1';
  store.isRunning = () => false;
  vi.stubGlobal('window', { setInterval, clearInterval });
});
afterEach(() => {
  disposers.splice(0).forEach(dispose => dispose());
  site.enabled = false;
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe('composer file mentions', () => {
  it('debounces search and ignores a response after the menu is closed', async () => {
    let finish!: (value: ReturnType<typeof file>[]) => void;
    api.searchWorkspaceFiles.mockImplementation(() => new Promise(resolve => { finish = resolve; }));
    const menu = mentions();
    menu.refreshFileMentionMenu('@r');
    menu.refreshFileMentionMenu('@report');
    await vi.advanceTimersByTimeAsync(140);
    expect(api.searchWorkspaceFiles).toHaveBeenCalledExactlyOnceWith('report', 'workspace-1', 40, expect.any(Function));
    menu.closeFileMentionMenu();
    finish([file('report.txt')]);
    await Promise.resolve();
    expect(menu.fileMentionItems()).toEqual([]);
    expect(menu.isFileMentionMenuOpen()).toBe(false);
    expect(menu.fileMentionLoading()).toBe(false);
  });

  it('attaches a selected file once and removes the active token', () => {
    const menu = mentions();
    menu.applyFileMention(file('report.txt'));
    expect(menu.input()).toBe('');
    expect(menu.attachedFiles()).toEqual([
      expect.objectContaining({ name: 'report.txt', path: 'report.txt', source: 'mention' }),
    ]);
    menu.applyFileMention(file('report.txt'));
    expect(menu.attachedFiles()).toHaveLength(1);
  });

  it('cancels a pending search when the composer is disposed', async () => {
    const menu = mentions();
    menu.refreshFileMentionMenu('@report');
    menu.dispose();
    await vi.advanceTimersByTimeAsync(200);
    expect(api.searchWorkspaceFiles).not.toHaveBeenCalled();
  });
});

describe('composer predictions', () => {
  it('never suggests the previous turn after another user message in the same editor', () => {
    const assistant = {id:'reply',role:'assistant',content:'ok'} as const;
    const tool = {id:'result',role:'tool',content:'output'} as const;
    const user = {id:'next',role:'user',content:'continue'} as const;
    expect(latestAssistantReply([assistant, tool])).toBe(assistant);
    expect(latestAssistantReply([assistant, user, tool])).toBeUndefined();
    expect(latestAssistantReply([])).toBeUndefined();
  });
  it('requests once for a completed turn and discards a response after predictions are disabled', async () => {
    let finish!: (response: Response) => void;
    const fetch = vi.fn((_url: string, _options: RequestInit) => new Promise<Response>(resolve => { finish = resolve; }));
    vi.stubGlobal('fetch', fetch);
    const state = createRoot(dispose => {
      disposers.push(dispose);
      const [enabled, setEnabled] = createSignal(true);
      return { ...createComposerPrediction(() => 'account-a:disabled-chat', enabled, () => 'message-1'), setEnabled };
    });
    const complete = state.beginTurn('request-1');
    expect(state.isGenerating()).toBe(false);
    complete('chat-a', 'message-1');
    complete('chat-a', 'message-1');
    expect(state.isGenerating()).toBe(false);
    expect(fetch).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(350);
    expect(state.isGenerating()).toBe(true);
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(fetch.mock.calls[0][0]).toBe('/api/sessions/chat-a/composer-prediction');
    expect(JSON.parse(String(fetch.mock.calls[0][1].body))).toEqual({ message_id: 'message-1' });
    const signal = fetch.mock.calls[0][1].signal;

    state.setEnabled(false);
    expect(signal?.aborted).toBe(true);
    expect(state.isGenerating()).toBe(false);
    const completeWhileDisabled = state.beginTurn('request-2');
    completeWhileDisabled('chat-a', 'message-2');
    expect(fetch).toHaveBeenCalledTimes(1);
    state.setEnabled(true);
    finish(new Response(JSON.stringify({ suggestion: '这条建议已经过期' })));
    await vi.advanceTimersByTimeAsync(0);
    expect(state.text()).toBe('');
  });

  it.each([
    new Response(JSON.stringify({ suggestion: null })),
    new Response('Unavailable', { status: 503 }),
  ])('clears the progress indicator when no suggestion arrives', async response => {
    vi.stubGlobal('fetch', vi.fn(async () => response));
    const state = createRoot(dispose => {
      disposers.push(dispose);
      return createComposerPrediction(() => 'account-a:no-suggestion', () => true, () => 'message-1');
    });
    state.beginTurn('request-1')('chat-a', 'message-1');
    vi.advanceTimersByTime(350);
    expect(state.isGenerating()).toBe(true);
    await vi.advanceTimersByTimeAsync(0);
    expect(state.isGenerating()).toBe(false);
    expect(state.text()).toBe('');
  });

  it('keeps the suggestion when a draft hides it and when the conversation is reopened', async () => {
    let finish!: (response: Response) => void;
    const fetch = vi.fn(() => new Promise<Response>(resolve => { finish = resolve; }));
    vi.stubGlobal('fetch', fetch);
    const state = createRoot(dispose => {
      disposers.push(dispose);
      const [scope, setScope] = createSignal('account-a:chat-a');
      const [draft, setDraft] = createSignal('');
      const [reply, setReply] = createSignal('message-1');
      return {
        ...createComposerPrediction(scope, () => true, () => draft() ? undefined : reply()),
        setScope, setDraft, setReply,
      };
    });
    const complete = state.beginTurn('request-1');
    state.setDraft('用户已经开始输入');
    complete('chat-a', 'message-1');
    await vi.advanceTimersByTimeAsync(500);
    expect(fetch).not.toHaveBeenCalled();
    expect(state.isGenerating()).toBe(false);
    state.setDraft('');
    await vi.advanceTimersByTimeAsync(350);
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(state.isGenerating()).toBe(true);
    state.setScope('account-a:chat-b');
    expect(state.isGenerating()).toBe(false);
    finish(new Response(JSON.stringify({ suggestion: '列出要验证的场景。' })));
    await vi.advanceTimersByTimeAsync(0);
    state.setDraft('');
    expect(state.text()).toBe('');
    state.setScope('account-a:chat-a');
    expect(state.text()).toBe('列出要验证的场景。');
    expect(state.isGenerating()).toBe(false);
    state.setDraft('另一条草稿');
    expect(state.text()).toBe('');
    state.setDraft('');
    expect(state.text()).toBe('列出要验证的场景。');
    state.setReply('message-2');
    expect(state.text()).toBe('');
    state.setReply('message-1');
    state.dismiss();
    expect(state.text()).toBe('');
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it('recovers only the locally submitted reply after a renderer reload, even with a stale busy status', async () => {
    const stored = new Map<string, string>();
    vi.stubGlobal('sessionStorage', {
      getItem: (key: string) => stored.get(key) ?? null,
      setItem: (key: string, value: string) => stored.set(key, value),
      removeItem: (key: string) => stored.delete(key),
    });
    const fetch = vi.fn(async () => new Response(JSON.stringify({ suggestion: '继续验收。' })));
    vi.stubGlobal('fetch', fetch);
    createRoot(dispose => {
      createComposerPrediction(() => 'account-a:reload-chat', () => true, () => 'new-reply').beginTurn('before-reload');
      dispose();
    });
    const state = createRoot(dispose => {
      disposers.push(dispose);
      const [idle, setIdle] = createSignal(true);
      return {
        ...createComposerPrediction(() => 'account-a:reload-chat', () => true, () => idle() ? 'new-reply' : undefined),
        setIdle,
      };
    });
    state.offer('chat-a', 'old-reply', 'older-request');
    expect(fetch).not.toHaveBeenCalled();
    state.offer('chat-a', 'new-reply', 'before-reload');
    state.setIdle(false);
    await vi.advanceTimersByTimeAsync(0);
    expect(state.text()).toBe('');
    state.setIdle(true);
    await vi.advanceTimersByTimeAsync(350);
    expect(state.text()).toBe('继续验收。');
    state.offer('chat-a', 'new-reply', 'before-reload');
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(stored.size).toBe(0);
  });

  it('consumes a closed reply without a request, even after reload and duplicate completion', async () => {
    const stored = new Map<string, string>();
    vi.stubGlobal('sessionStorage', {
      getItem: (key: string) => stored.get(key) ?? null,
      setItem: (key: string, value: string) => stored.set(key, value),
      removeItem: (key: string) => stored.delete(key),
    });
    const fetch = vi.fn();
    vi.stubGlobal('fetch', fetch);
    const scope = () => 'account:closed';
    createRoot(dispose => {
      createComposerPrediction(scope, () => true, () => undefined).beginTurn('sent');
      dispose();
    });
    const state = createRoot(dispose => {
      disposers.push(dispose);
      const [skip, setSkip] = createSignal(true);
      const meta = () => ({ native_chat_request_id: 'sent', skip_composer_prediction: skip() });
      return { ...createComposerPrediction(scope, () => true, () => 'done', meta), setSkip };
    });
    state.offer('chat-a', 'done', 'sent');
    expect(stored.size).toBe(0);
    state.setSkip(false);
    state.offer('chat-a', 'done', 'sent');
    await vi.advanceTimersByTimeAsync(1000);
    expect(fetch).not.toHaveBeenCalled();
    expect(state.isGenerating()).toBe(false);
    expect(state.text()).toBe('');
  });

  it('waits for the correct inline reply and an empty composer without a network fallback', async () => {
    const fetch = vi.fn();
    vi.stubGlobal('fetch', fetch);
    const state = createRoot(dispose => {
      disposers.push(dispose);
      const [scope, setScope] = createSignal('my-inline-conversation');
      const [draft, setDraft] = createSignal('');
      const [metadata, setMeta] = createSignal<Record<string, unknown>>();
      return {
        ...createComposerPrediction(scope, () => true, () => draft() ? undefined : 'answer', metadata),
        setScope, setDraft, setMeta,
      };
    });
    const done = state.beginTurn('this-turn');
    done('session', 'answer');
    await vi.advanceTimersByTimeAsync(500);
    const inline = { native_chat_request_id: 'this-turn', skip_composer_prediction: true, composer_suggestion: '按时间排序。' };
    state.setMeta({ ...inline, native_chat_request_id: 'wrong-turn' });
    await vi.advanceTimersByTimeAsync(500);
    expect(state.text()).toBe('');
    state.setDraft('自己的草稿');
    state.setMeta(inline);
    state.setScope('a-different-chat');
    state.setDraft('');
    expect(state.text()).toBe('');
    state.setScope('my-inline-conversation');
    expect(state.text()).toBe('按时间排序。');
    expect(state.isGenerating()).toBe(false);
    state.setDraft('修改后');
    expect(state.text()).toBe('');
    state.setDraft('');
    expect(state.text()).toBe('按时间排序。');
    state.dismiss();
    done('session', 'answer');
    await vi.advanceTimersByTimeAsync(500);
    expect(state.text()).toBe('');
    expect(fetch).not.toHaveBeenCalled();
  });

  it.each([undefined, '第一行\n第二行', '只在开启时显示'])('honors no-hint replies and preference changes (%s)', async hint => {
    const fetch = vi.fn();
    vi.stubGlobal('fetch', fetch);
    const state = createRoot(dispose => {
      disposers.push(dispose);
      const [enabled, setEnabled] = createSignal(true);
      return {
        ...createComposerPrediction(() => 'inline-preference', enabled, () => 'a', () => ({
          native_chat_request_id: 'r', skip_composer_prediction: true, composer_suggestion: hint,
        })), setEnabled,
      };
    });
    const complete = state.beginTurn('r');
    complete('s', 'a');
    expect(state.text()).toBe(hint === '只在开启时显示' ? hint : '');
    state.setEnabled(false);
    state.setEnabled(true);
    complete('s', 'a');
    await vi.advanceTimersByTimeAsync(600);
    expect(state.text()).toBe('');
    expect(fetch).not.toHaveBeenCalled();
  });

  it('preserves idle predictions when an older server replies without the inline flag', async () => {
    const fetch = vi.fn(async () => new Response(JSON.stringify({ suggestion: '旧版建议' })));
    vi.stubGlobal('fetch', fetch);
    const state = createRoot(dispose => {
      disposers.push(dispose);
      return createComposerPrediction(() => 'legacy', () => true, () => 'a', () => ({ native_chat_request_id: 'r' }));
    });
    state.beginTurn('r')('s', 'a');
    expect(fetch).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(350);
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(state.text()).toBe('旧版建议');
  });

  it('only starts when the matching composer is visible and stays idle', async () => {
    const page = Object.assign(new EventTarget(), { visibilityState: 'hidden' });
    vi.stubGlobal('document', page);
    const fetch = vi.fn(async () => new Response(JSON.stringify({ suggestion: '列一份清单。' })));
    vi.stubGlobal('fetch', fetch);
    const state = createRoot(dispose => {
      disposers.push(dispose);
      const [scope, setScope] = createSignal('a');
      const [visible, setVisible] = createSignal<string>();
      return { ...createComposerPrediction(scope, () => true, visible), setScope, setVisible };
    });
    state.beginTurn('r')('a', 'm');
    state.setVisible('m');
    await vi.advanceTimersByTimeAsync(1000);
    page.visibilityState = 'visible';
    page.dispatchEvent(new Event('visibilitychange'));
    await vi.advanceTimersByTimeAsync(300);
    state.setVisible(undefined); // typing or using the attachment picker
    await vi.advanceTimersByTimeAsync(600);
    state.setVisible('m');
    await vi.advanceTimersByTimeAsync(250);
    state.setScope('b');
    await vi.advanceTimersByTimeAsync(700);
    state.setVisible('unrelated');
    state.setScope('a');
    await vi.advanceTimersByTimeAsync(500);
    expect(fetch).not.toHaveBeenCalled();
    state.setVisible('m');
    await vi.advanceTimersByTimeAsync(349);
    expect(fetch).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(state.text()).toBe('列一份清单。');
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it.each(['disable', 'next turn', 'unmount', 'cancel'])('drops a waiting suggestion on %s', async action => {
    const fetch = vi.fn();
    vi.stubGlobal('fetch', fetch);
    const state = createRoot(dispose => {
      const [enabled, setEnabled] = createSignal(true);
      return { ...createComposerPrediction(() => 'idle', enabled, () => 'reply'), setEnabled, dispose };
    });
    state.beginTurn('one')('chat', 'reply');
    await vi.advanceTimersByTimeAsync(300);
    if (action === 'next turn') state.beginTurn('two');
    if (action === 'unmount') state.dispose();
    if (action === 'cancel') state.cancelCurrent();
    if (action === 'disable') { state.setEnabled(false); state.setEnabled(true); }
    await vi.advanceTimersByTimeAsync(500);
    expect(fetch).not.toHaveBeenCalled();
    if (action !== 'unmount') state.dispose();
  });
});

describe('composer guidance queue', () => {
  it('updates only temporary queue bubbles and never replaces text with a short preview', () => {
    const entry = { id: 'q', mode: 'queue' as const, optimistic_queue: true };
    const temp = { id: 'draft', role: 'user' as const, content: 'original', metadata: { guidance: entry } };
    const applied = { ...temp, id: 'stored', metadata: { guidance: { ...entry, applied_safe_point: 'done' } } };
    const messages = [temp, applied];
    const edited = { id: 'q', editable: true, message: 'corrected' };
    expect(reconcileQueuedMessages(messages, [{ ...edited, editable: false }])).toBe(messages);
    expect(reconcileQueuedMessages(messages, [edited]).map(m => m.content)).toEqual(['corrected', 'original']);
    expect(reconcileQueuedMessages(messages, [{ ...edited, deferred_reason: 'user_paused' }])).toEqual([applied]);
    expect(reconcileQueuedMessages(messages, [{ ...edited, status: 'superseded' }])).toEqual([applied]);
    expect(reconcileQueuedMessages(messages, [], 'q')).toEqual([applied]);
  });

  it('separates the latest pending item and count for each destination', async () => {
    const items = [
      {id:'q1',mode:'queue',status:'pending',message:'稍后'},
      {id:'s1',mode:'steer',status:'deferred',message:'现在'},
      {id:'q2',mode:'queue',status:'pending',message:'再稍后'},
      {id:'s2',mode:'steer',status:'applied',message:'已处理'},
    ];
    api.getChatGuidanceQueue.mockResolvedValue({session_id:'session-1',items});
    const queue = createRoot(dispose => {disposers.push(dispose);return createGuidanceQueue();});
    await Promise.resolve();
    expect(queue.pendingGuidanceGroups()).toEqual([{item:items[1],count:1},{item:items[2],count:2}]);
    api.deleteChatGuidanceItem.mockResolvedValue({session_id:'session-1',items:items.slice(0,2),pending_guidance_count:2});
    await queue.handleDeleteGuidance(items[2].id);
    expect(api.deleteChatGuidanceItem).toHaveBeenCalledWith('session-1','q2');
    expect(store.setStatus).toHaveBeenLastCalledWith(expect.stringContaining('已取消排队'));
    expect(queue.pendingGuidanceGroups()).toEqual([{item:items[1],count:1},{item:items[0],count:1}]);
    await queue.handleDeleteGuidance(items[1].id);
    expect(store.setStatus).toHaveBeenLastCalledWith(expect.stringContaining('已取消追加'));
  });

  it('hides an applied relay without hiding an optimistic queue message in the same chat', async () => {
    api.getChatGuidanceQueue.mockResolvedValue({session_id:'session-1', items:[
      {id:'delivered',source:'side_chat',mode:'steer',status:'pending',message:'修改要求'},
      {id:'ordinary',mode:'queue',status:'pending',message:'下一轮'},
    ]});
    const queue = createRoot(dispose => {disposers.push(dispose);return createGuidanceQueue();});
    await Promise.resolve();
    expect(queue.activeGuidanceItems().map(item => item.id)).toEqual(['ordinary']);
  });

  it('counts every pending item without hiding the latest unapplied notice', async () => {
    const items = Array.from({ length: 501 }, (_, i) => ({
      id: `pending-${i + 1}`, message: 'queued fixture', mode: 'queue', status: 'pending',
    }));
    api.getChatGuidanceQueue.mockResolvedValue({
      session_id: 'session-1',
      items: [...items, { id: 'latest-notice', message: 'fixture', status: 'failed', failure_code: 'expired_turn_unapplied' }],
    });
    const queue = createRoot(dispose => {
      disposers.push(dispose);
      return createGuidanceQueue();
    });
    await Promise.resolve();
    expect(queue.activeGuidanceItems()).toHaveLength(501);
    expect(queue.activeGuidanceItems()[0]?.id).toBe('pending-1');
    expect(queue.pendingGuidanceGroups()).toMatchObject([{item:{id:'pending-501'},count:501}]);
    expect(queue.latestUnappliedGuidance()?.id).toBe('latest-notice');
  });

  it('remembers exactly the dismissed guidance after the page is recreated', async () => {
    const saved = new Map<string, string>();
    vi.stubGlobal('localStorage', {
      getItem: (key: string) => saved.get(key) ?? null,
      setItem: (key: string, value: string) => saved.set(key, value),
    });
    const unapplied = (id: string) => ({
      id, message: 'synthetic guidance text', status: 'failed', failure_code: 'expired_turn_unapplied',
    });
    const response = { session_id: 'session-1', items: [unapplied('guidance-a')] };
    api.getChatGuidanceQueue.mockResolvedValue(response);
    const first = createRoot(dispose => ({ ...createGuidanceQueue(), dispose }));
    disposers.push(first.dispose);
    await Promise.resolve();
    expect(first.latestUnappliedGuidance()?.id).toBe('guidance-a');
    first.dismissUnappliedGuidance('guidance-a');
    expect(first.latestUnappliedGuidance()).toBeUndefined();
    first.dispose();
    expect([...saved.values()]).toEqual(['["guidance-a"]']);
    const afterReload = createRoot(dispose => {
      disposers.push(dispose);
      return createGuidanceQueue();
    });
    await Promise.resolve();
    expect(afterReload.latestUnappliedGuidance()).toBeUndefined();
    response.items = [unapplied('guidance-a'), unapplied('guidance-b')];
    await afterReload.refreshGuidanceQueue();
    expect(afterReload.latestUnappliedGuidance()?.id).toBe('guidance-b');
  });

  it('refreshes once per session change and discards the previous session response', async () => {
    let finishFirst!: (value: unknown) => void;
    api.getChatGuidanceQueue.mockImplementation((id: string) => id === 'session-1'
      ? new Promise(resolve => { finishFirst = resolve; })
      : Promise.resolve({ session_id: id, items: [{ id: 'new', message: '新任务', status: 'pending' }] }));
    const [sessionId, setSessionId] = createSignal<string | null>('session-1');
    store.currentSessionId = sessionId;
    const queue = createRoot(dispose => {
      disposers.push(dispose);
      return createGuidanceQueue();
    });
    expect(api.getChatGuidanceQueue).toHaveBeenCalledTimes(1);
    setSessionId('session-2');
    await Promise.resolve();
    expect(api.getChatGuidanceQueue).toHaveBeenCalledTimes(2);
    finishFirst({ session_id: 'session-1', items: [{ id: 'old', message: '旧任务', status: 'pending' }] });
    await Promise.resolve();
    expect(queue.pendingGuidanceGroups()).toMatchObject([{item:{id:'new'},count:1}]);
    setSessionId(null);
    expect(queue.activeGuidanceItems()).toEqual([]);
  });

  it('a slow read survives multiple polling intervals without losing its active turn', async () => {
    store.isRunning = () => true;
    let complete!: (value: unknown) => void;
    api.getChatGuidanceQueue.mockImplementationOnce(() => new Promise(resolve => { complete = resolve; }));
    const queue = createRoot(dispose => {
      disposers.push(dispose);
      return createGuidanceQueue();
    });
    await vi.advanceTimersByTimeAsync(7800);
    expect(api.getChatGuidanceQueue).toHaveBeenCalledTimes(1);
    complete({ session_id: 'session-1', active_turn_id: 'one', items: [] });
    await vi.advanceTimersByTimeAsync(1);
    expect(queue.activeTurn()).toBe('one');
  });

  it('keeps paused items in sync at idle cadence and refreshes while inspecting', async () => {
    let inspecting = false;
    const item = { id: 'held', message: '待复核', status: 'pending', deferred_reason: 'user_paused' };
    api.getChatGuidanceQueue.mockResolvedValue({ session_id: 'session-1', items: [item] });
    const queue = createRoot(dispose => {
      disposers.push(dispose);
      return createGuidanceQueue(undefined, true, () => inspecting);
    });
    await vi.advanceTimersByTimeAsync(12500);
    expect(api.getChatGuidanceQueue).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(2500);
    expect(api.getChatGuidanceQueue).toHaveBeenCalledTimes(2);
    inspecting = true;
    api.getChatGuidanceQueue.mockResolvedValue({ session_id: 'session-1', items: [] });
    await vi.advanceTimersByTimeAsync(2500);
    expect(api.getChatGuidanceQueue).toHaveBeenCalledTimes(3);
    expect(queue.activeGuidanceItems()).toEqual([]);
    inspecting = false;
    await vi.advanceTimersByTimeAsync(15000);
    expect(api.getChatGuidanceQueue).toHaveBeenCalledTimes(3);
  });

  it('discovers a newly paused queue from another client without polling an empty queue', async () => {
    const page = Object.assign(new EventTarget(), { setInterval, clearInterval });
    let receive!: (event: {data: string}) => void;
    const close = vi.fn();
    class Channel {
      set onmessage(handler: typeof receive) { receive = handler; }
      close = close;
    }
    vi.stubGlobal('window', Object.assign(page, {BroadcastChannel: Channel}));
    const id = 'session-1';
    const held = { id:'q', mode:'queue', status:'pending', message:'new', deferred_reason:'user_paused' };
    api.getChatGuidanceQueue.mockResolvedValueOnce({session_id:id, items:[]})
      .mockResolvedValueOnce({session_id:id, items:[held]})
      .mockResolvedValue({session_id:id, items:[{...held, message:'latest'}]});
    const [queue, stop] = createRoot(dispose => [createGuidanceQueue(), dispose] as const);
    try {
      await vi.advanceTimersByTimeAsync(20000);
      reportPausedQueue('other', 1);
      reportPausedQueue(id, undefined);
      receive({data:'other'});
      expect(api.getChatGuidanceQueue).toHaveBeenCalledTimes(1);
      reportPausedQueue(id, 1);
      await vi.advanceTimersByTimeAsync(0);
      expect(queue.activeGuidanceItems()[0].message).toBe('new');
      reportPausedQueue(id, 1);
      expect(api.getChatGuidanceQueue).toHaveBeenCalledTimes(2);
      receive({data:id});
      await vi.advanceTimersByTimeAsync(0);
      expect(queue.activeGuidanceItems()[0].message).toBe('latest');
    } finally {
      stop();
    }
    expect(close).toHaveBeenCalledOnce();
    reportPausedQueue(id, 0);
    expect(api.getChatGuidanceQueue).toHaveBeenCalledTimes(3);
  });

  it('stops polling once only settled guidance remains', async () => {
    api.getChatGuidanceQueue.mockResolvedValue({
      session_id: 'session-1',
      items: [{ id: 'finished', message: 'fixture', status: 'applied', mode: 'steer' }],
    });
    createRoot(dispose => {
      disposers.push(dispose);
      createGuidanceQueue();
    });
    await vi.advanceTimersByTimeAsync(7500);
    expect(api.getChatGuidanceQueue).toHaveBeenCalledTimes(1);
  });

  it('rechecks a new site turn promptly and drops all its timers when the session closes', async () => {
    site.enabled = true;
    store.isRunning = () => true;
    const [id, setId] = createSignal<string | null>('session-1');
    store.currentSessionId = id;
    api.getChatGuidanceQueue.mockResolvedValueOnce({ session_id: id(), items: [] })
      .mockResolvedValue({ session_id: id(), active_turn_id: 'ready', items: [] });
    const queue = createRoot(dispose => {
      disposers.push(dispose);
      return createGuidanceQueue();
    });
    await vi.advanceTimersByTimeAsync(500);
    expect(queue.activeTurn()).toBe('ready');
    await vi.advanceTimersByTimeAsync(900);
    expect(api.getChatGuidanceQueue).toHaveBeenCalledTimes(2);
    setId('session-2');
    setId(null);
    await vi.advanceTimersByTimeAsync(4000);
    expect(queue.activeTurn()).toBe('');
    expect(api.getChatGuidanceQueue).toHaveBeenCalledTimes(3);
  });

  it('releases pending site reads when switching A to B to A, keeping only the last turn', async () => {
    site.enabled = true;
    const [id, setId] = createSignal('session-1');
    store.currentSessionId = id;
    const pending: Array<(turn: string) => void> = [];
    api.getChatGuidanceQueue.mockImplementation((session: string) => new Promise(resolve => {
      pending.push(turn => resolve({ session_id: session, active_turn_id: turn, items: [] }));
    }));
    const { queue, dispose } = createRoot(dispose => ({ queue: createGuidanceQueue(), dispose }));
    try {
      setId('session-2');
      setId('session-1');
      const reads = api.getChatGuidanceQueue.mock.calls.map(call => call[1] as AbortSignal);
      expect(reads.map(read => read.aborted)).toEqual([true, true, false]);
      pending[2]('current');
      pending[1]('other');
      pending[0]('old');
      await vi.advanceTimersByTimeAsync(1);
      expect(queue.activeTurn()).toBe('current');
      setId('session-3');
      const last = api.getChatGuidanceQueue.mock.calls[3][1] as AbortSignal;
      expect(last.aborted).toBe(false);
      dispose();
      expect(last.aborted).toBe(true);
    } finally { dispose(); }
  });

  it('polls only active queues and stops on disposal', async () => {
    store.isRunning = () => true;
    api.getChatGuidanceQueue.mockResolvedValue({ session_id: 'session-1', items: [] });
    const dispose = createRoot(dispose => {
      disposers.push(dispose);
      createGuidanceQueue();
      return dispose;
    });
    await vi.advanceTimersByTimeAsync(2500);
    expect(api.getChatGuidanceQueue).toHaveBeenCalledTimes(2);
    dispose();
    await vi.advanceTimersByTimeAsync(5000);
    expect(api.getChatGuidanceQueue).toHaveBeenCalledTimes(2);
  });
});
