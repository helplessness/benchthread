import { createMemo, untrack } from 'solid-js';
import type { PresentedChatTurn } from './chatPresentation';

/** Index streamed turns once per update, retaining one accessor per mounted row. */
export function createChatTurnRows(turns: () => PresentedChatTurn[]) {
  const index = createMemo(() => new Map(turns().map(turn => [turn.key, turn])));
  return {
    keys: () => Array.from(index().keys()),
    row(key: string) {
      const initial = untrack(() => index().get(key));
      if (!initial) return;
      // Solid may refresh a child before <For> disposes it on a session switch
      // or history edit. Keep its last value only for that row's lifetime.
      return createMemo<PresentedChatTurn>(previous => index().get(key) ?? previous, initial);
    },
  };
}
