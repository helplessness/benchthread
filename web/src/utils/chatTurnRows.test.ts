import { batch, createMemo, createRoot, createSignal, mapArray } from 'solid-js';
import { expect, it, vi } from 'vitest';
import { createChatTurnRows } from './chatTurnRows';
import type { PresentedChatTurn } from './chatPresentation';

vi.mock('solid-js', () => vi.importActual('solid-js/dist/solid.js'));

const turn = (key: string, id = key): PresentedChatTurn =>
  ({ key, result: { id, role:'assistant', content:id }, processMessages:[], running:false });

it('survives a child read during the transition to an empty session', () => {
  createRoot(dispose => {
    const [turns, setTurns] = createSignal([turn('a')]);
    const list = createChatTurnRows(turns);
    const rows = mapArray(list.keys, key => {
      const row = list.row(key)!;
      return createMemo(() => row().result?.id);
    });
    const oldChild = rows()[0];
    expect(oldChild()).toBe('a');
    batch(() => {
      setTurns([]);
      // Simulate a preview refreshing its dependent row before list disposal.
      expect(oldChild()).toBe('a');
      expect(rows()).toEqual([]);
    });
    setTurns([turn('b')]);
    expect(rows().map(row => row())).toEqual(['b']);
    expect(list.row('a')).toBeUndefined();
    dispose();
  });
});

it('updates a streamed answer in place, then forgets truncated turns', () => {
  createRoot(dispose => {
    const [turns, setTurns] = createSignal([turn('a'), turn('b')]);
    const list = createChatTurnRows(turns);
    const rows = mapArray(list.keys, key => list.row(key)!);
    const first = rows()[0];
    setTurns([turn('a','edited')]);
    expect(rows()).toHaveLength(1);
    expect(rows()[0]).toBe(first);
    expect(first().result?.id).toBe('edited');
    setTurns([turn('a','edited'), turn('b','new')]);
    expect(rows()[1]().result?.id).toBe('new');
    dispose();
  });
});
