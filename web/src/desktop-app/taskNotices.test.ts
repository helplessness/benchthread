import { createRoot, createSignal } from 'solid-js';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { AsyncCompletionEvent } from '../api/generated/protocol';
import { createTaskOverview, type TaskSummary } from './taskOverview';
import { restoreTaskReceipts, taskHistory, taskStorage } from './taskHistory';
import { connectDesktopNotifications, notificationRetry, registerReminders, type TaskReminder } from './notifications';
import type { Site, Workbench } from './workbench';

vi.mock('solid-js', () => vi.importActual('solid-js/dist/solid.js'));
const bridge = vi.hoisted(() => ({
  notify: vi.fn(), dismissTaskNotice: vi.fn(), siteAccount: vi.fn(), onNotification: vi.fn(),
}));
vi.mock('./bridge', () => ({ desktop: bridge }));

const a: Site = { id:'one', origin:'https://one.test', alias:'实验室', name:'station', binding:'session-a',
  instance:'s1',subject:{userId:'A',email:'a@test',tenant:'lab'},status:'online',official:false,
  registration:'invite',remember:true,warning:false };
const b: Site = {...a, id:'two',origin:'https://two.test',instance:'s2',binding:'session-b'};
const run: TaskSummary = {execution_id:'exec-1',source:'site',target_label:'private',revision:1,attempt:1,
  execution_state:'running',publication_state:'none',check_state:'known',file_required:false,stopping:false,
  accepted_ms:2,updated_ms:4,session:null,detached:false,allowed_actions:['cancel']};
const done = {...run,revision:3,execution_state:'succeeded' as const,allowed_actions:[]};
const batch = Array.from({length:10},(_,i) => ({...done,execution_id:'exec-'+(i+1)}));
const storage = new Map<string,string>();
const results = new Map<string,TaskSummary[]>();
let dispose: () => void;
let click: (id:string) => void;

function app(initial: Site[] = [a]) {
  return createRoot(end => {
    dispose = end;
    const [sites, update] = createSignal(initial);
    const groups = () => sites().map(site => ({ site }));
    const hub = { groups, section: (id:string) => groups().find(g => g.site.id === id),
      download: () => undefined, open: vi.fn(), sync:vi.fn(), refresh: vi.fn().mockResolvedValue({projects:[]}) };
    const state = createTaskOverview(hub as unknown as Workbench, () => 'me', vi.fn());
    return {...state, hub, update};
  });
}
const wait = (test: () => boolean) => vi.waitUntil(test, {timeout:2000, interval:5});
const idle = (state: ReturnType<typeof app>) => wait(() => !state.board.busy());
const page = (id:string) => ({sites:[id === a.id ? a : b], workspace:{jobs:results.get(id) || [],next:null}});

describe('task notification recovery', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    storage.clear(); results.clear();
    vi.stubGlobal('localStorage',{getItem:(key:string)=>storage.get(key) ?? null,
      setItem:(key:string,value:string)=>storage.set(key,value),removeItem:(key:string)=>storage.delete(key)});
    vi.stubGlobal('document',new EventTarget());
    vi.stubGlobal('window',Object.assign(new EventTarget(),{setInterval,clearInterval}));
    vi.stubGlobal('fetch',vi.fn().mockResolvedValue({ok:true,json:async()=>({links:[]})}));
    bridge.siteAccount.mockImplementation(async ({id})=>page(id));
    bridge.notify.mockResolvedValue(true);
    bridge.dismissTaskNotice.mockResolvedValue(undefined);
    bridge.onNotification.mockImplementation(handler => { click=handler; return () => {}; });
  });
  afterEach(() => { dispose?.(); vi.unstubAllGlobals(); });

  it('checks a previously idle hidden station once after suspended timers, without replaying a result', async () => {
    Object.defineProperty(document, 'hidden', { value:true });
    const timers = vi.spyOn(window, 'setInterval');
    const clock = vi.spyOn(Date, 'now').mockReturnValue(100000);
    try {
      const state = app();
      await wait(() => !!state.board.verifiedAt?.('site:one'));
      await idle(state);
      expect(bridge.notify).not.toHaveBeenCalled();
      const tick = timers.mock.calls.find(([,period]) => period === 5000)![0] as () => void;
      results.set(a.id, [done]);
      clock.mockReturnValue(105000);
      tick();
      expect(bridge.siteAccount).toHaveBeenCalledTimes(1);
      clock.mockReturnValue(120000);
      tick();
      await wait(() => bridge.notify.mock.calls.length === 1);
      await idle(state);
      clock.mockReturnValue(140000);
      tick(); await idle(state);
      expect(bridge.siteAccount).toHaveBeenCalledTimes(3);
      expect(bridge.notify).toHaveBeenCalledTimes(1);
    } finally { timers.mockRestore(); clock.mockRestore(); }
  });

  it('does not skip the next visible refresh after a slow successful read or keep proof after a failure', async () => {
    const timers = vi.spyOn(window, 'setInterval');
    const clock = vi.spyOn(Date, 'now').mockReturnValue(100000);
    try {
      results.set(a.id, [run]);
      let finish!: () => void;
      bridge.siteAccount.mockImplementationOnce(() => new Promise(resolve => { finish = () => resolve(page(a.id)); }));
      const state = app();
      state.display();
      await wait(() => !!finish);
      const tick = timers.mock.calls.find(([,period]) => period === 5000)![0] as () => void;
      clock.mockReturnValue(101350);
      finish();
      await wait(() => state.board.verifiedAt?.('site:one') === 100000);
      await idle(state);
      expect(bridge.siteAccount).toHaveBeenCalledTimes(1);
      clock.mockReturnValue(105000);
      tick();
      expect(bridge.siteAccount).toHaveBeenCalledTimes(2);
      await wait(() => state.board.verifiedAt?.('site:one') === 105000);
      await idle(state);
      bridge.siteAccount.mockRejectedValueOnce(new Error('offline'));
      clock.mockReturnValue(110000);
      tick();
      await wait(() => !!state.board.sources()[0].problem);
      expect(state.board.verifiedAt?.('site:one')).toBe(0);
    } finally { timers.mockRestore(); clock.mockRestore(); }
  });

  it('distinguishes a pending first read or rebind from a verified empty board', async () => {
    let finish!: (r: ReturnType<typeof page>) => void;
    bridge.siteAccount.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    const state = app();
    await wait(() => !!finish);
    expect(state.board.sources()[0].problem).toBe('连接中');
    finish(page(a.id));
    await wait(() => !state.board.sources()[0].problem);
    expect(state.board.rows()).toEqual([]);
    bridge.siteAccount.mockImplementationOnce(() => new Promise(() => {}));
    state.update([{...a,binding:'new'}]);
    expect(state.board.sources()[0].problem).toBe('连接中');
  });

  it('opens the current exact session without another directory read, never a different generation', async () => {
    const link = { workspace_id:'project', generation:1, session_id:'same' };
    const target = {...link, title:'old',updated:5,running:false};
    const index = {site:a, data:{projects:[{...link, name:'project',sessions:[target]}]}};
    results.set(a.id,[{...done,session:link}]);
    const state = app();
    vi.spyOn(state.hub, 'section').mockReturnValue(index);
    state.display();
    await wait(()=>state.board.rows().length === 1);
    await state.board.rows()[0].open!();
    expect(state.hub.open).toHaveBeenCalledWith(a.id,target,undefined,done.execution_id);
    expect(state.hub.refresh).not.toHaveBeenCalled();
    index.data.projects[0].generation++;
    state.display(); await idle(state);
    await state.board.rows()[0].open!();
    expect(state.hub.refresh).toHaveBeenCalledTimes(1);
    expect(state.hub.open).toHaveBeenLastCalledWith(a.id,undefined,undefined,done.execution_id);
  });

  it('opens standalone results directly and ignores clicks on cards removed by a refresh', async () => {
    results.set(a.id,[done]);
    const state = app(); state.display();
    await wait(()=>state.board.rows().length === 1);
    const card=state.board.rows()[0];
    results.set(a.id,[]);
    state.board.refresh(); await idle(state);
    await card.open!();
    expect(state.hub.open).not.toHaveBeenCalled();
    results.set(a.id,[done]);
    state.board.refresh(); await idle(state);
    await state.board.rows()[0].open!();
    expect(state.hub.open).toHaveBeenCalledWith(a.id,undefined,undefined,done.execution_id);
    expect(state.hub.refresh).not.toHaveBeenCalled();
  });


  it('recovers all newly settled jobs on cold open, clicks a private batch safely and never replays it',async()=>{
    results.set(a.id,[run]); results.set(b.id,[run]);
    let state = app([a,b]);
    await wait(() => storage.size === 2);
    expect(bridge.notify).not.toHaveBeenCalled();
    dispose();
    results.set(a.id,batch); results.set(b.id,[done]);
    state = app([a,b]);
    await wait(() => bridge.notify.mock.calls.length === 2);
    const notices = bridge.notify.mock.calls.map(call=>call[0]);
    expect(JSON.stringify(notices)).not.toMatch(/exec-|private|实验室|session-a|https/);
    const group = notices.find(item=>item.title.includes('10 项'));
    expect(group.id).toMatch(/^site-task:[a-f0-9]{64}$/);
    click(group.id);
    await wait(() => state.visible() && state.board.focusSource?.()?.value === 'site:one');
    expect(state.board.rows()).toHaveLength(11);
    expect(state.hub.open).not.toHaveBeenCalled();
    state.board.close();
    state.update([b]);
    click(group.id);
    expect(state.visible()).toBe(false);
    expect(state.board.rows()).toHaveLength(1);
    expect(bridge.dismissTaskNotice).toHaveBeenCalledWith(group.id);
    click(notices.find(item=>item!==group).id);
    await wait(() => state.hub.open.mock.calls.length === 1);
    expect(state.hub.open).toHaveBeenCalledWith('two',undefined,undefined,done.execution_id);
    dispose(); state=app([b]);
    await wait(()=>state.board.rows().length===1);
    expect(bridge.notify).toHaveBeenCalledTimes(2);
  });

  it('keeps a failed dispatch pending and ignores an old request after replacement', async()=>{
    const state = app();
    await wait(()=>storage.size===1);
    results.set(a.id,batch);
    bridge.notify.mockRejectedValueOnce(Error('transport'));
    state.board.refresh(); await idle(state);
    expect(bridge.notify).toHaveBeenCalledOnce();
    state.board.refresh(); await idle(state);
    expect(bridge.notify.mock.calls[1][0]).toEqual(bridge.notify.mock.calls[0][0]);
    state.board.refresh(); await idle(state);
    expect(bridge.notify).toHaveBeenCalledTimes(2);
    let late!: () => void;
    bridge.siteAccount.mockImplementationOnce(()=>new Promise(resolve=>{late=()=>resolve(page(a.id));}));
    state.board.refresh();
    state.update([b]);
    late(); await wait(()=>state.board.rows().length===0);
    expect(bridge.notify).toHaveBeenCalledTimes(2);
    expect(state.board.sources()[0].value).toBe('site:two');
  });

  it.each([1, 10])('offers a scoped in-app action after two OS failures (%i)', async count => {
    const live = new Map<string, TaskReminder>();
    const remove = registerReminders((id, item) => { if (item) live.set(id,item); else live.delete(id); });
    try {
      const state = app();
      await wait(() => storage.size === 1);
      results.set(a.id, count === 1 ? [done] : batch);
      bridge.notify.mockRejectedValue(Error('OS unavailable'));
      const refresh = async () => { state.board.refresh(); await idle(state); };
      await refresh();
      expect(live.size).toBe(0);
      await refresh();
      expect(live.size).toBe(1);
      const reminder = [...live.values()][0];
      expect(reminder.count).toBe(count);
      expect(JSON.stringify(reminder)).not.toMatch(/exec-|private|实验室|session-a|https/);
      await refresh();
      expect(bridge.notify).toHaveBeenCalledTimes(2);
      reminder.open();
      await wait(() => state.visible() && state.board.focusSource?.()?.value === 'site:one');
      if (count === 1) await wait(() => state.hub.open.mock.calls.length === 1);
      else expect(state.hub.open).not.toHaveBeenCalled();
      state.board.close();
      state.update([]);
      expect(live.size).toBe(0);
      reminder.open();
      expect(state.visible()).toBe(false);
    } finally { remove(); }
  });

  it('retires a local fallback on read or logout without redispatching', async () => {
    const reminders = new Map<string, TaskReminder>();
    const remove = registerReminders((id, item) => { if (item) reminders.set(id,item); else reminders.delete(id); });
    const open = vi.fn();
    const local = connectDesktopNotifications('local', () => true, () => ({title:'one', body:'done'}), open);
    const stop = local.subscribe();
    try {
      const row = {id:'first'} as AsyncCompletionEvent;
      bridge.notify.mockRejectedValue(Error('no permission'));
      await local.sync([row]); await local.sync([row]); await local.sync([row]);
      expect(bridge.notify).toHaveBeenCalledTimes(2);
      const reminder = [...reminders.values()][0];
      reminder.open();
      expect(open).toHaveBeenCalledWith(row);
      await local.sync([]);
      expect(reminders.size).toBe(0);
      reminder.open();
      expect(open).toHaveBeenCalledOnce();
    } finally { stop(); remove(); }
  });

  it('caps repeated denial, accepts new batches and clears delay after delivery', () => {
    const retry = notificationRetry();
    const now = vi.spyOn(Date, 'now').mockReturnValue(100);
    try {
      for (const delay of [0, 30, 60, 120, 240, 480, 900, 900]) {
        retry.failed('first');
        expect(retry.due).toBe(100 + delay * 1000);
        expect(retry.ready('second')).toBe(true);
      }
      expect(retry.ready('first')).toBe(false);
      retry.clear();
      expect(retry.ready('first')).toBe(true);
    } finally { now.mockRestore(); }
  });

  it('backs off repeated native failures, keeps updating the board and retries the same receipt', async () => {
    const state = app();
    await wait(() => storage.size === 1);
    const before = [...storage.entries()];
    const refresh = async () => { state.board.refresh(); await idle(state); };
    results.set(a.id, [done]);
    bridge.notify.mockRejectedValueOnce(Error('denied')).mockRejectedValueOnce(Error('denied'));
    await refresh(); await refresh(); await refresh();
    expect(bridge.notify).toHaveBeenCalledTimes(2);
    expect([...storage.entries()]).toEqual(before);
    results.set(a.id, [done, {...run, execution_id:'another'}]);
    await refresh();
    expect(state.board.rows()).toHaveLength(2);
    expect(bridge.notify).toHaveBeenCalledTimes(2);
    const now = vi.spyOn(Date, 'now').mockReturnValue(Date.now() + 31000);
    try {
      await refresh(); await refresh();
      expect(bridge.notify).toHaveBeenCalledTimes(3);
      expect(bridge.notify.mock.calls[2][0]).toEqual(bridge.notify.mock.calls[0][0]);
      expect([...storage.entries()]).not.toEqual(before);
    } finally { now.mockRestore(); }
  });

  it('does not hold another site or a new local batch behind a failed notification', async () => {
    const state = app([a,b]);
    await wait(() => storage.size === 2);
    const refresh = async () => { state.board.refresh(); await idle(state); };
    results.set(a.id, [done]);
    bridge.notify.mockRejectedValueOnce(Error('OS')).mockRejectedValueOnce(Error('OS'));
    await refresh(); await refresh();
    results.set(b.id, [done]);
    await refresh();
    expect(bridge.notify).toHaveBeenCalledTimes(3);
    expect(bridge.notify.mock.calls[2][0].id).not.toBe(bridge.notify.mock.calls[0][0].id);
    const local = connectDesktopNotifications('local', () => true, () => ({title:'one', body:'result'}), vi.fn());
    const stop = local.subscribe();
    const row = {id:'first'} as AsyncCompletionEvent;
    bridge.notify.mockRejectedValueOnce(Error('OS')).mockRejectedValueOnce(Error('OS'));
    await local.sync([row]); await local.sync([row]); await local.sync([row]);
    expect(bridge.notify).toHaveBeenCalledTimes(5);
    const next = {id:'next'} as AsyncCompletionEvent;
    await local.sync([row, next]);
    await local.sync([row, next]);
    expect(bridge.notify).toHaveBeenCalledTimes(6);
    expect(bridge.notify.mock.calls[5][0].title).toContain('2 项本机任务');
    stop();
  });

  it('routes clicks to the original attempt only and distinguishes a later attempt', async()=>{
    const state = app();
    await wait(()=>storage.size===1);
    results.set(a.id,[done]);
    state.board.refresh(); await idle(state);
    const first = bridge.notify.mock.calls[0][0].id;
    results.set(a.id,[{...done,attempt:done.attempt + 1,revision:4}]);
    click(first);
    await wait(()=>bridge.notify.mock.calls.length === 2);
    expect(bridge.dismissTaskNotice).toHaveBeenCalledWith(first);
    expect(state.hub.open).not.toHaveBeenCalled();
    const second = bridge.notify.mock.calls[1][0].id;
    expect(second).not.toBe(first);
    state.board.close(); click(first);
    expect(state.visible()).toBe(false);
    click(second);
    await wait(()=>state.hub.open.mock.calls.length === 1);
  });

  it('retains only opaque local and site markers after a port change and respects mute across restarts', async () => {
    const profile = new Map<string,string>();
    const cache = {
      taskReceipts: async () => Object.fromEntries(profile),
      updateTaskReceipt: async (key:string, value:string|null) => {
        if (value === null) profile.delete(key);
        else profile.set(key,value);
      },
    };
    const listen = (account='account-one') =>
      connectDesktopNotifications(account, () => true, () => ({title:'demo',body:'answer'}),vi.fn());
    const event = (id:string) => ({id} as AsyncCompletionEvent);
    const job = event('job-private');
    const site = 'a'.repeat(64), digest = 'b'.repeat(64);
    storage.set('tcode-desktop-notifications-v1:account-one', '["legacy"]');
    const first = await restoreTaskReceipts(cache);
    try {
      const notices = listen();
      await notices.sync([event('legacy')]);
      expect(bridge.notify).not.toHaveBeenCalled();
      await notices.sync([job]);
      const history = taskHistory(taskStorage());
      history.record(site,digest,2);
      history.checkpoint(site,new Map([[digest,{revision:7,settled:false}]]));
      storage.set('tcode.settings.notify','0');
      storage.set('tcode.settings.inAppNotify','0');
      window.dispatchEvent(new Event('tcode:settings-changed'));
      expect(JSON.stringify([...profile])).not.toMatch(/job-private|account-one|legacy|demo|answer/);
      expect(bridge.notify).toHaveBeenCalledOnce();
    } finally { first?.(); }
    storage.clear();
    const second = await restoreTaskReceipts(cache);
    try {
      const history = taskHistory(taskStorage());
      expect(history.saved(site).get(digest)).toEqual(new Set([2]));
      expect(history.cursors(site)?.get(digest)).toEqual({revision:7,settled:false});
      expect(storage.get('tcode.settings.inAppNotify')).toBe('0');
      const notices = listen();
      await notices.sync([event('fresh')]);
      expect(bridge.notify).toHaveBeenCalledOnce();
      storage.set('tcode.settings.notify','1');
      window.dispatchEvent(new Event('tcode:settings-changed'));
      await notices.sync([job,event('legacy')]);
      expect(bridge.notify).toHaveBeenCalledOnce();
      await notices.sync([job,event('fresh')]);
      await listen('account-two').sync([job]);
      expect(bridge.notify).toHaveBeenCalledTimes(3);
    } finally { second?.(); }
  });

  it('does not deliver a late notification after a newer empty read or unsubscribe',async()=>{
    const local = connectDesktopNotifications('temporary',()=>true,vi.fn(),vi.fn());
    const unsub = local.subscribe();
    const events = [{id:'old'} as AsyncCompletionEvent];
    await Promise.all([local.sync(events),local.sync([])]);
    const stale = local.sync(events);
    unsub();
    await stale;
    expect(bridge.notify).not.toHaveBeenCalled();
  });

  it('aggregates local completions without opening or marking any one receipt read',async()=>{
    const state = app([]);
    const open = vi.fn();
    const local = connectDesktopNotifications('local',()=>true,()=>({title:'one',body:'result'}),open);
    const unsubscribe=local.subscribe();
    const events = batch.map(j=>({id:j.execution_id} as AsyncCompletionEvent));
    await Promise.all([local.sync(events),local.sync(events.slice().reverse())]);
    await local.sync(events.slice().reverse());
    expect(bridge.notify).toHaveBeenCalledOnce();
    const notice = bridge.notify.mock.calls[0][0];
    expect(notice.title).toContain('10 项本机任务');
    click(notice.id);
    expect(state.board.focusSource?.()?.value).toBe('local');
    expect(open).not.toHaveBeenCalled();
    await local.sync([]);
    state.board.close(); click(notice.id);
    expect(state.visible()).toBe(false);
    unsubscribe();
  });
});
