import { createRoot, createSignal } from 'solid-js';
import { afterEach, expect, it, vi } from 'vitest';
import ChatView from './ChatView';

// Exercise the client signals under the normal node test runner. A status
// response replaces the runtime object even when its phase did not change.
vi.mock('solid-js', () => vi.importActual('solid-js/dist/solid.js'));
const api = vi.hoisted(() => ({
  hasActiveChatSocket: () => false,
  getChatRuntimeStatus: vi.fn(async (_id: string) => ({running: false})),
  getSymphonyLocalIssues: async () => ({issues: []}),
  getSession: async (id: string) => ({session_id: id, messages: []}),
}));
const sessionStore = vi.hoisted(() => ({
  currentSessionId: (): string => 'research', currentSession: () => ({session_id: 'research'}),
  sessions: () => [{session_id: 'research'}, {session_id: 'other'}],
  messages: () => [] as unknown[], questionHistory: () => [], questionRequest: () => null,
  selectedAgentName: () => 'build', isRunning: () => false,
  getSessionRuntimeState: () => ({}), setSessionIsRunning: () => {}, setSessionStatus: () => {},
  updateContext: vi.fn(), setMessages: vi.fn(),
}));
vi.mock('../stores/session', () => ({ sessionStore }));
vi.mock('../api/client', () => api);
vi.mock('./MessageItem', () => ({default: () => null, ToolCallItem: () => null}));
vi.mock('./MarkdownContent', () => ({default: () => null}));
vi.mock('./BrowserLivePanel', () => ({default: () => null}));
vi.mock('./composer/InteractionPanel', () => ({default: () => null}));

let dispose: (() => void) | undefined;
afterEach(() => {
  dispose?.();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it('does not turn status responses into immediate polls, but wakes on session switch and visibility', async () => {
  vi.useFakeTimers();
  const page = Object.assign(new EventTarget(), {visibilityState: 'visible'});
  vi.stubGlobal('document', page);
  vi.stubGlobal('window', Object.assign(new EventTarget(), {
    setTimeout, clearTimeout, requestAnimationFrame: () => 1, cancelAnimationFrame: () => {},
  }));
  const [session, select] = createSignal('research');
  const [runtime, update] = createSignal({});
  const messages: unknown[] = [];
  sessionStore.messages = () => messages;
  sessionStore.currentSessionId = session;
  sessionStore.currentSession = () => ({session_id: session()});
  sessionStore.getSessionRuntimeState = runtime;
  sessionStore.setSessionIsRunning = () => {
    // Bound a broken implementation rather than starving the test runner.
    if (api.getChatRuntimeStatus.mock.calls.length < 10) update(previous => ({...previous}));
  };
  createRoot(end => {
    dispose = end;
    ChatView({turns: [], workspaceLabel:'project', places: {
      key: session, liveKeys: () => ['research', 'other'],
    }} as unknown as Parameters<typeof ChatView>[0]);
  });
  await vi.advanceTimersByTimeAsync(1000);
  expect(api.getChatRuntimeStatus.mock.calls).toEqual([['research']]);
  await vi.advanceTimersByTimeAsync(16000);
  expect(api.getChatRuntimeStatus).toHaveBeenCalledTimes(2);
  select('other');
  await vi.advanceTimersByTimeAsync(500);
  expect(api.getChatRuntimeStatus.mock.calls).toEqual([['research'], ['research'], ['other']]);
  page.visibilityState = 'hidden';
  page.dispatchEvent(new Event('visibilitychange'));
  await vi.advanceTimersByTimeAsync(30000);
  expect(api.getChatRuntimeStatus).toHaveBeenCalledTimes(3);
  page.visibilityState = 'visible';
  page.dispatchEvent(new Event('visibilitychange'));
  await vi.advanceTimersByTimeAsync(500);
  expect(api.getChatRuntimeStatus).toHaveBeenCalledTimes(4);
  // The initial queue load is not a new event. A resumed background turn
  // and its subsequent delivery need not wait 15s for the next idle poll.
  update({guidanceStatuses: {q: 'paused'}});
  await vi.advanceTimersByTimeAsync(100);
  expect(api.getChatRuntimeStatus).toHaveBeenCalledTimes(4);
  update({guidanceStatuses: {q: 'pending'}});
  await vi.advanceTimersByTimeAsync(100);
  expect(api.getChatRuntimeStatus).toHaveBeenCalledTimes(5);
  update({guidanceStatuses: {q: 'applied'}});
  await vi.advanceTimersByTimeAsync(100);
  update({guidanceStatuses: {q: 'applied'}});
  await vi.advanceTimersByTimeAsync(100);
  expect(api.getChatRuntimeStatus).toHaveBeenCalledTimes(6);
});
