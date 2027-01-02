import { createRoot, createSignal } from 'solid-js';
import { afterEach, expect, it, vi } from 'vitest';
import GoalModePanel from './GoalModePanel';

vi.mock('solid-js', () => vi.importActual('solid-js/dist/solid.js'));
const read = vi.hoisted(() => vi.fn());
vi.mock('../api/goalMode', () => ({ goalRequest: read }));
vi.mock('../api/client', () => ({}));
vi.mock('../stores/session', () => ({
  sessionStore: { currentSessionId: () => undefined, currentSession: () => null, messages: () => [] },
}));
vi.mock('./GoalResearchPanel', () => ({default: () => null}));

let dispose: (() => void) | undefined;
afterEach(() => {
  dispose?.();
  read.mockReset();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function mount() {
  vi.useFakeTimers();
  const page = Object.assign(new EventTarget(), {visibilityState: 'visible'});
  vi.stubGlobal('document', page);
  vi.stubGlobal('window', new EventTarget());
  const [session, select] = createSignal('one');
  createRoot(end => {
    dispose = end;
    GoalModePanel({get sessionId() { return session(); }, workspaceId:'work', native:true});
  });
  return {select, visible(value: boolean) {
    page.visibilityState = value ? 'visible' : 'hidden';
    page.dispatchEvent(new Event('visibilitychange'));
  }};
}

it('keeps remote jobs responsive, pauses hidden reads and refreshes on return without resetting the session', async () => {
  const running = {id:'g', status:'waiting_external', rounds_used:1};
  read.mockResolvedValue(running);
  const {visible, select} = mount();
  await vi.advanceTimersByTimeAsync(4100);
  expect(read).toHaveBeenCalledTimes(3);
  visible(false);
  await vi.advanceTimersByTimeAsync(30000);
  expect(read).toHaveBeenCalledTimes(3);
  read.mockResolvedValue({...running, status:'completed'});
  visible(true);
  await vi.advanceTimersByTimeAsync(100);
  expect(read).toHaveBeenCalledTimes(4);
  expect(read.mock.lastCall?.[5]).toBe(running);
  await vi.advanceTimersByTimeAsync(11000);
  expect(read).toHaveBeenCalledTimes(4);
  await vi.advanceTimersByTimeAsync(8000);
  expect(read).toHaveBeenCalledTimes(5);
  select('two');
  await vi.advanceTimersByTimeAsync(100);
  expect(read.mock.lastCall?.[0]).toBe('two');
  expect(read.mock.lastCall?.[5]).toBeNull();
});

it('backs off on read failures, retries on focus and never overlaps requests', async () => {
  let release!: () => void;
  read.mockRejectedValueOnce(new Error('offline')).mockRejectedValueOnce(new Error('offline'))
    .mockImplementationOnce(() => new Promise(resolve => {
      release = () => resolve({id:'g', status:'running'});
    })).mockResolvedValue({id:'g', status:'running'});
  mount();
  await vi.advanceTimersByTimeAsync(5000);
  expect(read).toHaveBeenCalledTimes(1);
  await vi.advanceTimersByTimeAsync(4000);
  expect(read).toHaveBeenCalledTimes(2);
  window.dispatchEvent(new Event('focus'));
  await vi.advanceTimersByTimeAsync(30000);
  expect(read).toHaveBeenCalledTimes(3);
  release();
  await vi.advanceTimersByTimeAsync(2100);
  expect(read).toHaveBeenCalledTimes(4);
});
