import { createRoot } from 'solid-js';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createWorkbench } from './workbench';
import { loginAgain } from './SiteConnections';
import { switchingSession } from '../components/sessionSources';

const station = vi.hoisted(() => vi.fn());
vi.mock('./bridge', () => ({ desktop: { siteAccount: station } }));
const site = { id: 'home', alias: 'campus', origin: 'https://campus.test', binding: 'a', instance: 'i',
  subject: { userId:'a', email: 'a@test', tenant: 't' }, status: 'online', validUntil: Date.now() + 300000 };
const item = { session_id: 'one', workspace_id: 'work', generation: 1, title: 'one', running: true, updated: 10 };
const index = { projects: [{ ...item, sessions: [item] }] };
const url = 'http://127.0.0.1:32123';
const response = { sites: [site], page: url, workspace: index };
const hello = {kind:'ready',instance:'i',user:'a',tenant:'t',pages:['console','jobs']};

async function opening(board?: () => void) {
  const h = createRoot(() => createWorkbench(board));
  await h.sync();
  await h.refresh(site.id);
  await h.open(site.id, item);
  const child = { postMessage: vi.fn() };
  h.frames()[0].window = child as unknown as Window;
  const event = (data: unknown, origin = url, source = child) => h.receive({ data, origin, source } as unknown as MessageEvent);
  const confirm = () => event({kind:'opened', request: child.postMessage.mock.calls.slice(-1)[0]?.[0].request, ok:true});
  return { h, child, event, confirm };
}

async function opened() {
  const r = await opening();
  await r.event(hello);
  await r.confirm();
  expect(r.h.view()?.detail.session_id).toBe('one');
  return r;
}
describe('installed Web selection', () => {
  beforeEach(() => {
    vi.useFakeTimers(); vi.stubGlobal('window', globalThis);
    station.mockReset().mockResolvedValue(response);
  });
  afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

  it('opens the exact revoked site directly without waiting for the next monitor tick', async () => {
    const dispatch = vi.fn();
    vi.stubGlobal('dispatchEvent', dispatch);
    const loggedOut = { ...site, status: 'reauth', binding: undefined };
    station.mockResolvedValueOnce({ sites: [loggedOut] });
    expect(await loginAgain(site.id, site.origin)).toBe(true);
    expect(station.mock.calls).toEqual([[{ action: 'list' }]]);
    expect(dispatch.mock.calls[0][0].type).toBe('tcode:manage-sites');
    expect(dispatch.mock.calls[0][0].detail).toEqual({ origin: site.origin });

    for (const snapshot of [site, { ...loggedOut, status: 'review' },
      { ...loggedOut, id: 'other' }, { ...loggedOut, origin: 'https://other.test' }]) {
      station.mockResolvedValueOnce({ sites: [snapshot] });
      expect(await loginAgain(site.id, site.origin)).toBe(false);
    }
    station.mockRejectedValueOnce(new Error('closed'));
    expect(await loginAgain(site.id, site.origin)).toBe(false);
    expect(dispatch).toHaveBeenCalledTimes(1);
  });

  it('loads the first verified index on a cold reconnect without opening a session', async () => {
    const h = createRoot(() => createWorkbench());
    const offline = { ...site, status: 'offline', binding: undefined, retryable: true };
    station.mockResolvedValueOnce({ sites: [offline] });
    await h.sync();
    expect(h.section(site.id)?.recovery?.attempt).toBe(1);
    station.mockClear();
    await Promise.all([h.reconnect(site.id), h.reconnect(site.id)]);
    expect(station.mock.calls.map(([cmd]) => cmd.action)).toEqual(['check', 'workspace']);
    expect(h.section(site.id)?.data).toEqual(index);
    expect(h.frames()).toHaveLength(0);
  });

  it('stops cold retries when a saved login becomes unavailable', async () => {
    const h = createRoot(() => createWorkbench());
    const offline = { ...site, status: 'offline', binding: undefined };
    station.mockResolvedValueOnce({ sites: [{ ...offline, retryable: true }] })
      .mockResolvedValueOnce({ sites: [offline] });
    await h.sync();
    await h.reconnect(site.id);
    expect(h.section(site.id)?.recovery).toBeUndefined();
    expect(h.section(site.id)?.data).toBeUndefined();
  });

  it('opens the desktop board only from the verified active header', async () => {
    const board = vi.fn();
    const { h, event, confirm } = await opening(board);
    const ask = {kind:'all-tasks'};
    await event(ask);
    await event(hello);
    await confirm();
    await event(ask, 'https://other.test');
    await event(ask, url, { postMessage: vi.fn() });
    expect(board).not.toHaveBeenCalled();
    await event(ask);
    expect(board).toHaveBeenCalledExactlyOnceWith();
    h.local();
    await event(ask);
    expect(board).toHaveBeenCalledTimes(1);
  });

  it('routes a task only after the verified station acknowledged the original selection', async () => {
    const { h, event, child, confirm } = await opened();
    const job = 'exec-' + 'b'.repeat(32);
    await h.open(site.id, item, undefined, job);
    const last = () => child.postMessage.mock.calls.slice(-1)[0][0];
    const command = last();
    expect(command).toMatchObject({kind:'open', job, session_id:'one', workspace_id:'work', generation:1});
    await event({kind:'opened',request:command.request-1,ok:true});
    expect(last()).toBe(command);
    await confirm();
    expect(last()).toMatchObject({kind:'job',job,session_id:'one',generation:1});
    await h.open(site.id, undefined, undefined, job);
    const standalone = last();
    expect(standalone).toMatchObject({kind:'open-execution',job});
    expect(standalone).not.toHaveProperty('session_id');
    await confirm();
    expect(last()).toMatchObject({kind:'job',job,account:true});
    expect(last()).not.toHaveProperty('session_id');
  });

  it('accepts download receipts only for the displayed station and its own blob URL', async () => {
    const { h, event } = await opened();
    const d = {kind:'job-download',job:'exec-' + 'a'.repeat(32),version:'v1',member:1,
      url:'blob:' + url + '/12345678-abcd-1234-9999-bbbbaaaacccc'};
    await event(d,'http://127.0.0.1:11111');
    await event({...d,url:'blob:http://127.0.0.1:11/bad'});
    await event({...d,member:-1});
    expect(h.download()).toBeUndefined();
    await event(d);
    expect(h.download()?.job).toBe(d.job);
    h.local();
    await event({...d,member:2});
    expect(h.download()?.member).toBe(1);
  });

  it('accepts only a dirty bit from the bound, ready document and discards it on removal', async () => {
    const { h, event, confirm } = await opening();
    const input = {kind: 'unsent', dirty: true};
    await event(input);
    await event(hello);
    await confirm();
    await event(input, 'https://elsewhere.test');
    await event(input, url, {postMessage: vi.fn()});
    await event({...input, dirty: 'yes'});
    expect(h.frames()[0].unsent).toBeFalsy();
    await event(input);
    expect(h.frames()[0].unsent).toBe(true);
    h.local();
    expect(h.frames()[0].unsent).toBe(true);
    await event({...input, dirty: false});
    expect(h.frames()[0].unsent).toBe(false);
    h.reset();
    await event(input);
    expect(h.frames()).toHaveLength(0);
  });

  it('keeps the old composer on hold until the current request finishes, even on supersession', async () => {
    const { h, child, confirm, event } = await opened();
    child.postMessage.mockClear();
    await h.open(site.id, item);
    expect(switchingSession()).toBe(true);
    const previous = child.postMessage.mock.calls.slice(-1)[0]?.[0].request;
    await h.open(site.id, item);
    await event({kind: 'opened', request: previous, ok: true});
    expect(switchingSession()).toBe(true);
    await confirm();
    expect(switchingSession()).toBe(false);
    expect(child.postMessage.mock.calls.filter(([v]) => v.kind === 'switching').map(([v]) => v.busy)).toEqual([true, false]);
    await h.open(site.id, item);
    h.local();
    expect(switchingSession()).toBe(false);
    expect(child.postMessage).toHaveBeenLastCalledWith({ kind: 'switching', busy: false }, url);
  });

  it.each([true, false])('resolves a lost creation receipt by the original operation only, match=%s', async match => {
    const { h, child, confirm } = await opened();
    const id = 'site-68ad3d874aa125e1c31a567f5c6d39c2d354190a00b27e36ebb171297399e229';
    const uuid = vi.spyOn(crypto, 'randomUUID').mockReturnValue('44444444-4444-4444-4444-444444444444');
    try {
      child.postMessage.mockClear();
      const sameTitle = { ...item, session_id: 'other' };
      const sessions = [item, sameTitle, ...(match ? [{ ...item, session_id: id }] : [])];
      station.mockClear().mockResolvedValueOnce({ error: 'timeout', retryable: true })
        .mockResolvedValue({ ...response, workspace: { projects: [{ ...item, sessions }] } });
      await h.create(site.id, item);
      expect(station.mock.calls.map(([arg]) => arg.command?.action || 'index')).toEqual(['create', 'index']);
      if (match) {
        expect(child.postMessage).toHaveBeenCalledWith(expect.objectContaining({ kind:'open', session_id:id }), url);
        await confirm();
        expect(h.view()?.detail.session_id).toBe(id);
        expect(h.note()).toBe('');
      } else {
        expect(h.view()?.detail.session_id).toBe(item.session_id);
        expect(child.postMessage).not.toHaveBeenCalledWith(expect.objectContaining({kind: 'open'}), url);
      }
    } finally { uuid.mockRestore(); }
    expect(child.postMessage.mock.calls.filter(([v]) => v.kind === 'switching').map(([v]) => v.busy)).toEqual([true, false]);
    expect(switchingSession()).toBe(false);
  });

  it('requires the exact child window and origin before disclosing even a station selection', async () => {
    const {h, child,event,confirm} = await opening();
    await event(hello,'https://campus.test');
    await event(hello,url,{postMessage: vi.fn()});
    expect(child.postMessage).not.toHaveBeenCalled();
    await event(hello);
    expect(child.postMessage.mock.calls.slice(-1)[0]?.[0]).toEqual({kind:'open',session_id:'one',workspace_id:'work',
      generation:1,request:expect.any(Number),until:expect.any(Number)});
    await event({kind:'opened',request:7,ok:true});
    expect(h.view()).toBeUndefined();
    const request = child.postMessage.mock.calls.slice(-1)[0][0].request;
    h.local();
    expect(child.postMessage).toHaveBeenLastCalledWith({kind:'cancel-open', request}, url);
    await confirm();
    expect(h.active()).toBe('');
  });
  it.each([{user:'b'}, {tenant:'b'}, {instance:'other'}])('rejects a mismatched identity %j', async override => {
    const {h,child,event} = await opening();
    await event({...hello,...override});
    expect(child.postMessage).not.toHaveBeenCalled();
    expect(h.frames()).toHaveLength(0);
  });

  it('does not issue reads of chat or replace the frame, selection or tree on repeated unchanged listings', async () => {
    const {h,child} = await opened();
    const previous = [h.view(), h.groups(), h.frames()];
    child.postMessage.mockClear();
    station.mockClear().mockResolvedValue(structuredClone(response));
    await Promise.all([h.refresh(site.id,true), h.refresh(site.id,true)]);
    expect(station).toHaveBeenCalledTimes(1);
    expect(station.mock.calls[0][0].command).toBeUndefined();
    expect(child.postMessage).not.toHaveBeenCalled();
    [h.view(), h.groups(), h.frames()].forEach((v,i) => expect(v).toBe(previous[i]));
  });
  it('keeps a live Web frame through a short loss, coalesces reconnects, never repeats a write', async () => {
    const {h,child} = await opened();
    station.mockResolvedValueOnce({error:'timeout',retryable:true});
    const prior = h.frames()[0];
    await h.refresh(site.id);
    expect(h.reconnecting()).toBe(true);
    station.mockClear();
    await h.create(site.id, item);
    await Promise.all([h.reconnect(site.id), h.reconnect(site.id)]);
    expect(h.frames()[0]).toBe(prior);
    expect(h.reconnecting()).toBe(false);
    expect(child.postMessage.mock.calls.filter(([v]) => v.kind === 'reconnected')).toHaveLength(1);
    expect(station.mock.calls.map(([arg]) => arg.command?.action || arg.action)).toEqual(['workspace']);
    expect(child.postMessage.mock.calls.filter(([v])=>v.kind==='open')).toHaveLength(1);
  });
  it('gives a late, verified first page a separate detail deadline and sends only once', async () => {
    const { h, event, child } = await opening();
    expect(h.opening()).toBe(site.id);
    await vi.advanceTimersByTimeAsync(42803);
    const start = Date.now();
    await event(hello);
    const op = child.postMessage.mock.calls.slice(-1)[0][0];
    expect(op).toMatchObject({kind:'open', session_id:item.session_id, until:start+44000});
    await vi.advanceTimersByTimeAsync(3500);
    await event(hello);
    expect(child.postMessage.mock.calls.filter(([m])=>m.kind==='open')).toHaveLength(1);
    expect(h.navigating()).toBe(site.id);
    await event({kind:'opened',request:op.request,ok:true});
    expect(h.view()?.detail.session_id).toBe(item.session_id);
    expect(h.opening()).toBeUndefined();
  });

  it('lets users cancel before the desktop has mounted a page and closes only an unused late page', async () => {
    const h = createRoot(() => createWorkbench());
    await h.sync();
    await h.refresh(site.id);
    let release!: (value: typeof response) => void;
    station.mockImplementationOnce(() => new Promise(resolve => { release = resolve; }));
    const open = h.open(site.id, item);
    expect(h.opening()).toBe(site.id);
    h.cancelOpen(site.id);
    expect(switchingSession()).toBe(false);
    release(response);
    await open;
    expect(station).toHaveBeenCalledWith({ action:'release', id:site.id, binding:site.binding, page:url });
    expect(h.frames()).toHaveLength(0);
    expect(h.view()).toBeUndefined();
  });

  it('keeps a newer mount of the same binding when an older request returns late', async () => {
    const h = createRoot(() => createWorkbench());
    await h.sync();
    await h.refresh(site.id);
    let release!: (value: typeof response) => void;
    station.mockImplementationOnce(() => new Promise(resolve => { release = resolve; }));
    const first = h.open(site.id, item);
    h.cancelOpen(site.id);
    await h.open(site.id, item);
    release(response);
    await first;
    expect(h.frames()).toHaveLength(1);
    expect(h.opening()).toBe(site.id);
    expect(station.mock.calls.some(([cmd]) => cmd.action === 'release')).toBe(false);
    h.cancelOpen(site.id);
  });

  it('clears a previous sign-in error on verified re-login, not on an ordinary list refresh', async () => {
    const h = createRoot(() => createWorkbench());
    station.mockResolvedValueOnce({ sites: [{ ...site, status:'reauth', binding:undefined }] });
    await h.sync();
    h.setNote('登录已失效', site.id);
    await h.sync();
    expect(h.note()).toBe('');
    h.setNote('请核对未确认操作', site.id);
    await h.sync();
    expect(h.note()).toBe('请核对未确认操作');
  });

  it('discards an unconfirmed selection on cancel without accepting a late page', async () => {
    const { h, event, child } = await opening();
    h.cancelOpen('other');
    expect(h.opening()).toBe(site.id);
    h.cancelOpen(site.id);
    expect(h.frames()).toHaveLength(0);
    expect(h.navigating()).toBe('');
    await event(hello);
    expect(child.postMessage).not.toHaveBeenCalled();
    expect(h.view()).toBeUndefined();
    expect(switchingSession()).toBe(false);
  });

  it('cancels only the selected read, keeping the previous page and suppressing late commands', async () => {
    const { h, child, event } = await opened();
    const before = h.view();
    const frame = h.frames()[0];
    await h.open(site.id, item, 'delete');
    const request = child.postMessage.mock.calls.slice(-1)[0][0].request;
    h.cancelOpen(site.id);
    await event({kind:'opened',request,ok:true});
    await vi.advanceTimersByTimeAsync(46000);
    expect(child.postMessage).toHaveBeenCalledWith({kind:'cancel-open',request}, url);
    expect(child.postMessage.mock.calls.some(([m]) => m.kind === 'manage')).toBe(false);
    expect(h.view()).toBe(before);
    expect(h.frames()[0]).toBe(frame);
    expect(h.note()).toBe('');
    expect(h.navigating()).toBe('');
    expect(switchingSession()).toBe(false);
  });

  it('gives a slow verified page a separate session-list window without opening it early', async () => {
    const {h, child, event, confirm} = await opening();
    await vi.advanceTimersByTimeAsync(27000);
    await event({kind:'context-ready'});
    await vi.advanceTimersByTimeAsync(26000);
    expect(h.frames()).toHaveLength(1);
    expect(h.frames()[0].ready).toBe(false);
    expect(child.postMessage).not.toHaveBeenCalled();
    await event(hello);
    await confirm();
    expect(h.view()?.detail.session_id).toBe('one');
  });

  it('cannot extend bootstrap indefinitely with duplicate phase signals', async () => {
    const {h, event} = await opening();
    await vi.advanceTimersByTimeAsync(26000);
    await event({kind:'context-ready'});
    await vi.advanceTimersByTimeAsync(20000);
    await event({kind:'context-ready'});
    await vi.advanceTimersByTimeAsync(26000);
    expect(h.frames()).toHaveLength(0);
    expect(h.navigating()).toBe('');
  });

  it('retries the same read on request, ignores late frames and never repeats management commands', async () => {
    const { h, event, child, confirm } = await opened();
    const job = 'exec-' + '1'.repeat(32);
    await h.open(site.id, item, undefined, job);
    const first = child.postMessage.mock.calls.slice(-1)[0][0];
    await vi.advanceTimersByTimeAsync(46000);
    expect(h.failedTask()?.job).toBe(job);
    expect(h.navigating()).toBe('');
    await event({kind:'opened',request:first.request,ok:true});
    expect(h.failedTask()?.job).toBe(job);
    await h.retryOpen();
    const second = child.postMessage.mock.calls.slice(-1)[0][0];
    expect(second).toMatchObject({kind:'open',job,session_id:'one',workspace_id:'work',generation:1});
    expect(second.request).not.toBe(first.request);
    expect(h.failedTask()).toBeUndefined();
    await confirm();
    expect(child.postMessage.mock.calls.slice(-1)[0][0]).toMatchObject({kind:'job',job});
    await h.open(site.id, item, 'delete');
    await vi.advanceTimersByTimeAsync(46000);
    expect(h.failedTask()).toBeUndefined();
    expect(child.postMessage.mock.calls.flat().some(c => c.kind === 'manage')).toBe(false);
  });
  it('discards failed task navigation when the account binding changes', async () => {
    const {h,child} = await opened();
    await h.open(site.id, undefined, undefined, 'exec-' + 'b'.repeat(32));
    await vi.advanceTimersByTimeAsync(46000);
    expect(h.failedTask()).toBeDefined();
    station.mockResolvedValueOnce({sites:[{...site,binding:'replacement'}]});
    await h.sync();
    const calls = child.postMessage.mock.calls.length;
    await h.retryOpen();
    expect(h.failedTask()).toBeUndefined();
    expect(child.postMessage.mock.calls.length).toBe(calls);
  });
  it.each(['timeout','startup-failed'])('allows a clean retry after %s without dropping the tree', async reason => {
    const { h, event } = await opening();
    if (reason === 'timeout') await vi.advanceTimersByTimeAsync(46000);
    else await event({ kind: reason });
    expect(h.frames()).toHaveLength(0);
    expect(station).toHaveBeenCalledWith({action:'release',id:site.id,binding:site.binding,page:url});
    expect(h.navigating()).toBe('');
    await h.open(site.id, item);
    expect(h.frames()).toHaveLength(1);
    await event(hello);
    expect(h.frames()[0].ready).toBe(false);
  });
  it('does not reload a live app if a selection is slow or bootstrap errors arrive late', async () => {
    const {h,event} = await opened();
    const first = h.frames()[0];
    await h.open(site.id, item);
    await event({kind:'startup-failed'});
    await vi.advanceTimersByTimeAsync(46000);
    expect(h.frames()[0]).toBe(first);
    expect(h.view()?.detail.session_id).toBe(item.session_id);
  });
  it('runs a named menu action once, only in the selected Web page after it confirms the exact open', async () => {
    const {h,event,child,confirm} = await opened();
    child.postMessage.mockClear();
    await h.open(site.id, item, 'delete');
    const commands = () => child.postMessage.mock.calls.filter(([v]) => v.kind !== 'switching');
    const request = commands()[0][0].request;
    await event({kind:'opened', request:request-1,ok:true});
    expect(commands()).toHaveLength(1);
    await confirm();
    await event({kind:'opened', request,ok:true});
    expect(commands()).toHaveLength(2);
    expect(commands()[1]).toEqual([{kind:'manage',session_id:'one',
      workspace_id:'work',generation:1,request,action:'delete'},url]);
    await event({kind:'removed',session_id:'two'});
    expect(h.view()?.detail.session_id).toBe('one');
    await event({kind:'removed',session_id:'one'});
    expect(h.view()).toBeUndefined();
    expect(h.empty()).toBe(site.binding);
    h.command('skills');
    expect(child.postMessage).toHaveBeenLastCalledWith({ kind: 'skills', page: undefined }, url);
    h.command('history');
    expect(child.postMessage.mock.calls.slice(-1)[0]?.[0].kind).toBe('history');
  });
  it('sends a retirement receipt only to the matching installed site, even when it is hidden', async () => {
    const { h, child } = await opened();
    const original = h.frames()[0].site;
    h.local();
    child.postMessage.mockClear();
    h.retireDrafts({...original, binding: 'not-the-same-account'}, item);
    expect(child.postMessage).not.toHaveBeenCalled();
    h.retireDrafts(original, item);
    h.retireDrafts(original, item, ['one']);
    expect(child.postMessage.mock.calls).toEqual([
      [{kind:'drafts-retired',workspace_id:'work',generation:1}, url],
      [{kind:'drafts-retired',workspace_id:'work',generation:1,session_ids:['one']}, url],
    ]);
  });

  it('refreshes the installed directory only for workspace changes, without reloading the editor', async () => {
    const { h, child } = await opened();
    const frame = h.frames()[0];
    child.postMessage.mockClear();
    const row = { ...index.projects[0], name: '站内实验', folder: { alias: '', pinned: false, rank: 2 } };
    const another = { ...row, workspace_id: 'other', name: '另一个项目', sessions: [] };
    async function publish(...projects: (typeof row)[]) {
      station.mockResolvedValueOnce({ ...response, workspace: { projects } });
      await h.refresh(site.id, true);
    }
    await publish(row, another);
    const renamed = { ...row, folder: { ...row.folder, alias: '实验书签' } };
    await publish(renamed, another);
    expect(h.view()?.project.folder?.alias).toBe('实验书签');
    await publish(another, { ...renamed, folder: { ...renamed.folder, pinned: true, rank: 0 },
      sessions: [{ ...item, updated: 12 }] });
    expect(child.postMessage).toHaveBeenCalledTimes(2);
    await publish(renamed, { ...another, generation: 2 });
    await publish(renamed);
    expect(child.postMessage.mock.calls).toEqual(Array.from({ length: 4 }, () => [{kind:'directory-changed'}, url]));
    expect(h.frames()[0]).toBe(frame);
    expect(h.view()?.detail.session_id).toBe('one');
  });
  it('keeps the editor mounted during repeated checks and three real changes to access expiry', async () => {
    const {h,child} = await opened();
    const previous = [h.view(), h.groups(), h.frames()];
    child.postMessage.mockClear();
    await h.sync();
    expect(h.groups()).toBe(previous[1]);
    for (let i=1;i<=3;i++) {
      station.mockResolvedValue({...response, sites:[{...site,validUntil:site.validUntil+300000*i}]});
      await h.sync();
      await h.refresh(site.id,true);
      expect(h.view()).toBe(previous[0]);
      expect(h.frames()).toBe(previous[2]);
    }
    expect(child.postMessage).not.toHaveBeenCalled();
  });
  it('refreshes the access deadline without navigation and keeps unrelated drafts after a deletion', async () => {
    const {h,event,child} = await opened();
    const frame = h.frames()[0];
    const expiry = site.validUntil+600000;
    station.mockResolvedValue({...response,sites:[{...site,validUntil:expiry}]});
    await event({kind:'unreachable'});
    await vi.advanceTimersByTimeAsync(1);
    expect(h.reconnecting()).toBe(true);
    expect(h.selected()?.site.validUntil).toBe(expiry);
    await h.reconnect(site.id);
    expect(h.reconnecting()).toBe(false);
    expect(h.frames()[0]).toBe(frame);
    station.mockResolvedValue({...response,workspace:{projects:[{...item,sessions:[]}]}});
    await h.refresh(site.id);
    expect(h.frames()[0]).toBe(frame);
    expect(h.view()).toBeUndefined();
    expect(child.postMessage).toHaveBeenLastCalledWith({kind:'unavailable',session_id:'one',workspace_id:'work',generation:1},url);
    station.mockResolvedValue({...response,sites:[]});
    await h.sync();
    expect(h.frames()).toHaveLength(0);
  });
  it('keeps other projects mounted for a verified trash entry and closes on loss of ownership', async () => {
    const {h, child} = await opened();
    const frame = h.frames()[0];
    station.mockResolvedValue({...response, workspace:{projects:[], deleted:[{workspace_id:'work', generation:1}]}});
    await h.refresh(site.id);
    expect(h.frames()[0]).toBe(frame);
    expect(h.view()).toBeUndefined();
    expect(child.postMessage).toHaveBeenLastCalledWith({kind:'unavailable',session_id:'one',
      workspace_id:'work',generation:1,workspaceRemoved:true},url);
    station.mockResolvedValue({...response,sites:[]});
    await h.sync();
    expect(h.frames()).toHaveLength(0);
  });
  it('propagates Web renames to the open page without navigating or replacing it', async () => {
    const {h, child} = await opened();
    const frame = h.frames()[0];
    child.postMessage.mockClear();
    station.mockResolvedValue({...response, workspace:{projects:[{...item,sessions:[{...item,title:'实验改名'}]}]}});
    await h.refresh(site.id, true);
    await h.refresh(site.id, true);
    expect(h.view()?.detail.title).toBe('实验改名');
    expect(h.frames()[0]).toBe(frame);
    expect(child.postMessage.mock.calls).toEqual([[{kind:'title',session_id:'one',
      workspace_id:'work',generation:1,title:'实验改名'},url]]);
  });
  it('follows a verified fallback after deletion without replacing the Web frame', async () => {
    const { h, event, child } = await opened();
    child.postMessage.mockClear();
    const other = {...item, session_id: 'two'};
    station.mockResolvedValue({...response, workspace:{projects:[{...item,sessions:[other]}]}});
    await event({kind:'removed',session_id:item.session_id});
    expect(h.view()).toBeUndefined();
    for (const generation of [null, undefined, 2]) {
      await event({kind:'selection', ...other, generation});
      expect(h.view()).toBeUndefined();
    }
    await event({kind:'selection', ...other});
    expect(h.view()?.detail.session_id).toBe('two');
    expect(h.empty()).toBe('');
    h.command('navigate', 'mcp');
    expect(child.postMessage).toHaveBeenLastCalledWith({kind:'navigate', page:'mcp'}, url);
  });
  it('checks the exact revoked binding even immediately after a healthy read', async () => {
    const { h, event } = await opened();
    station.mockClear().mockResolvedValue({sites:[{...site, status:'reauth', binding:undefined}]});
    await event({kind:'retired'});
    await Promise.resolve();
    expect(station.mock.calls.map(([cmd]) => cmd)).toContainEqual({
      action:'check', id:site.id, background:true, binding:site.binding
    });
    expect(h.section(site.id)?.site.status).toBe('reauth');
    expect(h.frames()).toHaveLength(0);
  });

  it('retires content on account change and ignores late page events', async () => {
    const {h,event} = await opened();
    station.mockResolvedValueOnce({ sites: [{ ...site, binding: 'b' }] });
    await h.sync();
    await event({kind:'selection', ...item});
    expect(h.frames()).toHaveLength(0);
    expect(h.view()).toBeUndefined();
  });
  it.each([401,403,404,409,undefined])('hides denied content %s',async status=>{
    const { h } = await opened();
    station.mockResolvedValueOnce({ error: 'denied', status });
    await h.refresh(site.id);
    expect(h.view()).toBeUndefined();
    expect(h.frames()).toHaveLength(0);
    expect(h.reconnecting()).toBe(false);
  });
});
