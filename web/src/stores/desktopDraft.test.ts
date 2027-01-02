import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { bindDesktopEditor, openSessionEditor } from './desktopDraft';

const frame = {
  workspace_id: 'lab', session_id: 'same', draft_id: 'session', generation: 1, context: 'owner-and-gate',
  text: 'original', revision: 2, pending: [], drafts: [],
};
const pending = { request_id: 'client', text: frame.text, revision: 2, kind: 'chat' as const };
const reservation = { ...frame, revision: 3, pending: [pending], text: '', decision: {revision: 3, result:'pending'} };
const failed = () => Promise.reject(new Error('断开'));
const response = (json: object, status = 200) => Promise.resolve(Response.json(json, {status}));
const restored = vi.fn();
type Payload = { action?: string; operation_id?: string; expected_revision?: number; text?: string };
let calls: Payload[];
const start = async (...actions: Array<() => Promise<Response>>) => {
  vi.stubGlobal('fetch', vi.fn((_url: string, options: RequestInit) => {
    calls.push(JSON.parse(String(options.body)));
    if (calls.length === 1) return response(frame);
    const send = actions.shift();
    if (!send) throw Error('unexpected mutation');
    return send();
  }));
  const current = openSessionEditor('one', 'lab', 'same', restored)!;
  await current.flush();
  return current;
};
beforeEach(() => {
  calls = [];
  restored.mockReset();
  bindDesktopEditor('same-name/root-1');
});
afterEach(() => {
  bindDesktopEditor('');
  vi.unstubAllGlobals();
});

it('refuses a turn when the durable text write failed', async () => {
  const editor = await start(() => response({detail:'拒绝'}, 403));
  editor.edit('changed');
  await expect(editor.prepare('chat','changed','client',() => true)).rejects.toThrow();
  expect(calls.map(m=>m.action)).toEqual([undefined,'save']);
  expect(editor.status()).toContain('未保存');
  expect(editor.snapshot()?.text).toBe(frame.text);
});

it('queries the original save across repeated disconnects; never repeats the save', async () => {
  const editor = await start(failed, failed, () => response({...frame, text:'changed', revision:3,
    decision:{revision:3,result:'saved'}}));
  editor.edit('changed');
  await expect(editor.flush()).rejects.toThrow();
  await editor.retry();
  expect(calls.map(m=>m.action)).toEqual([undefined,'save','decision','decision']);
  expect(new Set(calls.slice(1).map(c=>c.operation_id)).size).toBe(1);
  expect(editor.status()).toBe('已保存到本机');
  expect(editor.snapshot()?.text).toBe('changed');
});

it('recovers an untransmitted reservation without sending or clearing the original', async () => {
  const editor = await start(failed, failed, () => response(reservation),
    () => response({...frame,revision:4,decision:{revision:4,result:'restored'}}));
  await expect(editor.prepare('chat',frame.text,'client',()=>true)).rejects.toThrow();
  await editor.retry();
  expect(calls.map(m=>m.action)).toEqual([undefined,'prepare','decision','decision','unsent']);
  expect(editor.snapshot()?.pending).toEqual([]);
  expect(editor.snapshot()?.text).toBe(frame.text);
  expect(restored).not.toHaveBeenCalledWith('');
});

it('preserves newer same-text edits across delayed confirmation and a separately cleared revision', async () => {
  let ack!: (value: Response) => void;
  const wait = new Promise<Response>(resolve => { ack = resolve; });
  const editor = await start(() => response(reservation), () => wait,
    () => response({...frame,revision:4,decision:{revision:4,result:'saved'}}));
  const ticket = await editor.prepare('chat',frame.text,'client',()=>true);
  const checking = editor.settle(ticket);
  await Promise.resolve();
  editor.edit('newer');
  editor.edit(frame.text);
  ack(await response({...frame,text:'',revision:3,decision:{revision:3,result:'accepted'}}));
  expect(await checking).toBe(true);
  await editor.flush();
  expect(calls.map(m=>m.action)).toEqual([undefined,'prepare','confirm','save']);
  expect(calls[2].expected_revision).toBe(2);
  expect(calls[3]).toMatchObject({expected_revision:3,text:frame.text});
  expect(editor.snapshot()).toMatchObject({revision:4,text:frame.text});
  expect(restored.mock.calls).toEqual([[frame.text],['']]);
});

it('rechecks a late side reply using the original pending proof and never resends', async () => {
  const side = {...reservation, pending: [{...pending, kind:'side'}]};
  const editor = await start(() => response(side), () => response({detail:'receipt_unknown'}, 409),
    () => response({...side, pending:[], decision:{revision:3, result:'accepted'}}));
  const ticket = await editor.prepare('side', frame.text, 'client', () => true);
  expect(await editor.settle(ticket)).toBe(false);
  await editor.checkSideReply('different');
  expect(editor.snapshot()?.pending).toEqual(side.pending);
  await editor.checkSideReply('client');
  expect(editor.snapshot()?.pending).toEqual([]);
  expect(calls.map(item => item.action)).toEqual([undefined, 'prepare', 'confirm', 'confirm']);
  expect(calls[calls.length - 1]).toMatchObject({expected_revision:2, request_id:'client', kind:'side'});
});

it.each(['restored','accepted','receipt_unknown'])('permits removal of an unsent chat only on a restored receipt (%s)', async result => {
  const editor = await start(() => response(reservation), () => result === 'receipt_unknown'
    ? response({detail:result},409)
    : response({...frame, text:result === 'restored' ? frame.text : '', revision:4, pending:[], decision:{revision:4,result}}));
  const ticket = await editor.prepare('chat',frame.text,'client',()=>true);
  expect(await editor.settle(ticket,'unsent')).toBe(result === 'restored');
  expect(restored.mock.calls).toEqual(result === 'restored' ? [[frame.text],[''],[frame.text]] : [[frame.text],['']]);
  expect(calls.map(item => item.action)).toEqual([undefined,'prepare','unsent']);
});

it('preserves pending text until exact confirmation and does not guess delivery on error', async () => {
  const editor = await start(() => response(reservation), () => response({detail:'receipt_unknown'},409));
  const ticket = await editor.prepare('chat',frame.text,'client',()=>true);
  expect(await editor.settle(ticket)).toBe(false);
  expect(editor.snapshot()?.pending).toEqual([pending]);
  expect(calls.map(m=>m.action)).toEqual([undefined,'prepare','confirm']);
});

it('does not overwrite a concurrently advanced draft; user can inspect and select the new revision', async () => {
  const editor = await start(() => response({detail:'draft_conflict'},409),
    () => response({...frame,text:'another window',revision:3}));
  editor.edit('mine');
  await expect(editor.flush()).rejects.toThrow();
  expect(editor.notice()).toContain('变更');
  expect(restored.mock.calls).toEqual([[frame.text]]);
  editor.useSaved();
  expect(restored).toHaveBeenLastCalledWith('another window');
  expect(calls).toHaveLength(3);
});

it('rejects a late decision after changing local identity even if ids coincide', async () => {
  const editor = await start(() => {
    bindDesktopEditor('same-name/root-2');
    return response(reservation);
  });
  await expect(editor.prepare('chat',frame.text,'client',()=>true)).rejects.toThrow();
  expect(restored.mock.calls).toEqual([[frame.text]]);
  expect(calls.map(m=>m.action)).toEqual([undefined,'prepare']);
});
