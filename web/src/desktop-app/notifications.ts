import type { ConnectNotifications } from '../clientPlatform';
import { desktop } from './bridge';
import { browserStorage, marker, taskStorage } from './taskHistory';

export const LOCAL_BATCH = 'tcode:local-task-batch';

// If the OS rejects two attempts, the mounted shell can acknowledge a
// generic in-app reminder. Only its existing owner-checked action can open it.
export type TaskReminder = { id: string; count: number; remote: boolean; open: () => void };
type ReminderSink = (id: string, reminder?: TaskReminder) => void;
let sink: ReminderSink | undefined;
export function registerReminders(render: ReminderSink) {
  sink = render;
  return () => { if (sink === render) sink = undefined; };
}
export const removeReminder = (id: string) => sink?.(id);

export function completionBanner(count: number, remote: boolean) {
  const subject = remote ? '站点任务' : '本机任务';
  return {title: count === 1 ? '异步任务' : `${count} 项${subject}已结束`,
    body: count === 1 ? `有一项${subject}已结束，点击查看。` : '打开全部任务查看结果'};
}

// One retry schedule per current site binding (or local account), not per
// job. A different batch can notify immediately. No delayed callbacks survive
// logout, and every retry re-reads the current authorized unread set.
export function notificationRetry() {
  const delays = [0, 30_000, 60_000, 120_000, 240_000, 480_000, 900_000];
  let previous = '', failures = 0, due = 0;
  return {
    get due() { return due; },
    ready: (id: string) => id !== previous || Date.now() >= due,
    failed(id: string) {
      failures = id === previous ? failures + 1 : 1;
      previous = id;
      // Retry once on the next read before backing off sustained OS refusal.
      due = Date.now() + delays[Math.min(failures, delays.length) - 1];
    },
    remind(id: string, count: number, remote: boolean, open: () => void) {
      if (previous !== id || failures < 2 || !sink) return false;
      sink(id, { id, count, remote, open });
      return true;
    },
    clear() { previous = ''; failures = due = 0; },
  };
}

/** Keep OS banners independent of unread state; reading remains an explicit action. */
export function desktopNotificationLedger(identity: string, storage: Pick<Storage, 'getItem' | 'setItem'>) {
  const key = `tcode-desktop-notifications-v1:${identity}`;
  let seen: Set<string>;
  try {
    const saved: unknown = JSON.parse(storage.getItem(key) || '[]');
    seen = new Set(Array.isArray(saved) ? saved.filter((id): id is string => typeof id === 'string').slice(-1000) : []);
  } catch { seen = new Set(); }
  return {
    has: (id: string) => seen.has(id),
    remember(...ids: string[]) {
      for (const id of ids) seen.add(id);
      while (seen.size > 1000) seen.delete(seen.values().next().value!);
      try { storage.setItem(key, JSON.stringify([...seen])); } catch { /* In-memory dedupe still works. */ }
    },
  };
}

export const connectDesktopNotifications: ConnectNotifications = (identity, isCurrent, format, open) => {
  const storage = taskStorage();
  const legacy = desktopNotificationLedger(identity, browserStorage());
  const owner = marker(JSON.stringify(['local', identity]));
  const history = owner.then(key => desktopNotificationLedger(key, storage));
  let sequence = 0;
  type Receipt = Parameters<typeof open>[0];
  const events = new Map<string, Receipt | Receipt[]>();
  const pending = new Set<string>();
  const retry = notificationRetry();
  const activate = (id: string) => {
    const event = events.get(id);
    if (!event || !isCurrent()) return;
    if (Array.isArray(event)) window.dispatchEvent(new Event(LOCAL_BATCH));
    else open(event);
  };
  return {
    subscribe() {
      const unsubscribe = desktop!.onNotification(activate);
      return () => {
        sequence++;
        unsubscribe();
        for (const id of events.keys()) removeReminder(id);
        events.clear();
      };
    },
    async sync(unread) {
      const turn = ++sequence;
      const visible = new Set(unread.map(event => event.id));
      for (const [id, value] of events) {
        const items = Array.isArray(value) ? value : [value];
        if (items.every(item => !visible.has(item.id))) { events.delete(id); removeReminder(id); }
      }
      if (!unread.length || !isCurrent() || storage.getItem('tcode.settings.notify') === '0') return;
      const ledger = await history;
      const scope = await owner;
      const keys = new Map(await Promise.all(unread.map(async ({id}) =>
        [id, await marker(JSON.stringify([scope, id]))] as const)));
      if (turn !== sequence || !isCurrent() || storage.getItem('tcode.settings.notify') === '0') return;
      const migrated = unread.filter(({id}) => legacy.has(id) && !ledger.has(keys.get(id)!));
      if (migrated.length) ledger.remember(...migrated.map(({id}) => keys.get(id)!));
      const fresh = unread.filter(({id}) => !pending.has(id) && !ledger.has(keys.get(id)!));
      if (!fresh.length) return;
      const ids = fresh.map(event => event.id).sort();
      const delivered = () => ledger.remember(...ids.map(key => keys.get(key)!));
      ids.forEach(id => pending.add(id));
      let id: string | undefined;
      try {
        id = 'local-task:' + await marker(JSON.stringify([identity, ids]));
        if (turn !== sequence || !isCurrent() || !retry.ready(id)) return;
        events.set(id, fresh.length === 1 ? fresh[0] : fresh);
        const banner = fresh.length === 1 ? format(fresh[0]) : completionBanner(fresh.length, false);
        if (!await desktop!.notify({id, ...banner})) events.delete(id);
        retry.clear();
        if (isCurrent()) delivered();
      } catch {
        if (id) {
          retry.failed(id);
          const key = id;
          if (isCurrent() && events.has(id) && retry.remind(id, fresh.length, false, () => activate(key))) {
            retry.clear();
            delivered();
          } else events.delete(id);
        }
      } finally {
        ids.forEach(item => pending.delete(item));
      }
    },
  };
};
