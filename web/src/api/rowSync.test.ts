import { it, expect, vi, afterEach } from 'vitest';
import { rowReader } from './rowSync';
import { phoneFrames } from '../mobile/viewSync';
import type { PhoneView } from '../mobile/connection';

afterEach(() => vi.unstubAllGlobals());
it('reorders, replaces and removes rows against an immutable baseline; falls back on bad cursor', async () => {
  const read = rowReader('messages');
  const responses = [
    { messages: [{ id: 'a' }, { id: 'b' }], sync: { cursor: '1' } },
    { messages: [{ id: 'c' }], sync: { cursor: '2', base: '1', order: [1, null] } },
    { messages: [], sync: { cursor: '3', base: '2', order: [3] } },
    { messages: [{ id: 'd' }] },
  ];
  const request = vi.fn(async (_url: string, _opts: RequestInit) => Response.json(responses.shift()));
  vi.stubGlobal('fetch', request);
  (await read('one')).data.messages[1].id = 'local';
  expect((await read('one')).data.messages).toEqual([{ id: 'b' }, { id: 'c' }]);
  expect((await read('one')).data.messages).toEqual([{ id: 'd' }]);
  expect(request.mock.calls[3][1].headers).toEqual({});
});
it('rejects a gap, reconnect without a full view, or a change in phone scope', () => {
  const view = {
    session: 's',
    device: 'd',
    access: 'view',
    workspace: 'a',
    messages: [{ id: 'a' }],
  } as PhoneView;
  const delta = { type: 'delta', keep: 1, sequence: 2, view: { ...view, messages: [] } };
  const accept = phoneFrames();
  expect(() => accept(delta)).toThrow();
  accept({ type: 'view', sequence: 1, view });
  expect(() => accept({ ...delta, view: { ...view, focus: 'other' } })).toThrow();
  expect(() => accept({ ...delta, sequence: 3 })).toThrow();
  expect(accept(delta)?.messages).toEqual(view.messages);
  expect(() => accept(delta)).toThrow();
});
