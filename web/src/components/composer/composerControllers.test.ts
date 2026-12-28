import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createRoot, createSignal } from 'solid-js';
import type { AttachedFile } from '../../stores/composer';
import { createComposerPrediction } from './createComposerPrediction';
import { createFileMentions } from './createFileMentions';
import { createGuidanceQueue } from './createGuidanceQueue';

// Effects and onMount must run as in the browser, even under the node test runner.
vi.mock('solid-js', () => vi.importActual('solid-js/dist/solid.js'));
const api = vi.hoisted(() => ({
  searchWorkspaceFiles: vi.fn(), getChatGuidanceQueue: vi.fn(), deleteChatGuidanceItem: vi.fn(),
}));
const store = vi.hoisted(() => ({
  currentSessionId: () => 'session-1' as string | null,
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
      input, setInput, attachedFiles, setAttachedFiles,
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
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(state.isGenerating()).toBe(false);
    state.setDraft('');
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
    expect(state.text()).toBe('继续验收。');
    state.offer('chat-a', 'new-reply', 'before-reload');
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(stored.size).toBe(0);
  });
});

describe('composer guidance queue', () => {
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
    expect(queue.latestActiveGuidance()?.id).toBe('pending-501');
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
    expect(queue.latestActiveGuidance()?.id).toBe('new');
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
