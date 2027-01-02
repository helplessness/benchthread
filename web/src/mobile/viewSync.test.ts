import { expect, it } from 'vitest';
import { phoneFrames } from './viewSync';
import type { PhoneView } from './connection';
import frames from './viewSync.fixture.json';

// Captured from a paired read-only WSS gateway. Retain the message stream
// and scope markers only. Each new socket must start with its own full view.
it('reconstructs the same ten messages after a lost frame and a new ticket', () => {
  const [start, first, second, third, restored] = frames as Array<{
    type: string; sequence: number; keep?: number; view: PhoneView;
  }>;
  const read = phoneFrames();
  expect(read(start)?.messages).toHaveLength(4);
  expect(read(first)?.messages).toHaveLength(6);
  expect(() => read(third)).toThrow();
  const clean = phoneFrames();
  const recovered = clean(restored)!;
  const uninterrupted = phoneFrames();
  [start, first, second].forEach(uninterrupted);
  expect(uninterrupted(third)?.messages).toEqual(recovered.messages);
  expect(new Set(recovered.messages.map((message) => message.id)).size).toBe(10);
});
