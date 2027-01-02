import { createEffect, createSignal, onCleanup, onMount } from 'solid-js';
import { workspaceStorage } from '../siteSession';
import type { Session } from '../stores/session';

export type Snooze = {
  until: number | null;
  reply?: string;
  unread: number;
  wakeOnFinish: boolean;
};
function requiresAction(s: Session) {
  return (
    !!s.pending_permission_id ||
    !!s.pending_question_ids?.length ||
    [
      'failed',
      'error',
      'blocked',
      'waiting_data',
      'waiting_answer',
      'waiting_review',
      'needs_input',
      'budget_exhausted',
    ].some((state) => state === s.status || state === s.goal_status || state === s.goal_terminal_status)
  );
}

type Observation = { running: boolean; reply?: string; unread: number };

function observe(row: Session, running: boolean): Observation {
  return { running, reply: row.completed_reply_id, unread: row.async_completion_unread_count || 0 };
}

export function shouldWake(
  s: Session,
  saved: Snooze,
  now: number,
  running: boolean,
  attention: boolean,
  previous?: Observation
) {
  return (
    (saved.until !== null && saved.until <= now) ||
    attention ||
    requiresAction(s) ||
    (saved.wakeOnFinish &&
      ((!running && !!previous?.running) ||
        (!running &&
          !!s.completed_reply_id &&
          s.completed_reply_id !== saved.reply &&
          s.completed_reply_id !== previous?.reply) ||
        (s.async_completion_unread_count || 0) > Math.max(saved.unread, previous?.unread || 0)))
  );
}

// Device preference only. Never modify a run, its scheduled work or its notifications.
export function createSnooze(
  key: string,
  rows: () => Session[],
  running: (s: Session) => boolean,
  attention: (s: Session) => unknown,
  warn: () => void
) {
  const read = (): Record<string, Snooze> => {
    try {
      return Object.fromEntries(
        Object.entries(JSON.parse(workspaceStorage().getItem(key) || '{}')).filter(([, v]) => {
          const until = (v as Snooze)?.until;
          return until === null || (Number.isFinite(until) && until > Date.now());
        })
      ) as Record<string, Snooze>;
    } catch {
      return {};
    }
  };
  // Only preferences are shared. A second tab may still show the idle
  // snapshot preceding a turn started here. It has not seen that turn finish.
  const observed = new Map<string, Observation>();
  const [saved, setSaved] = createSignal(read());
  const [now, setNow] = createSignal(Date.now());
  function save(value: Record<string, Snooze>) {
    setSaved(value);
    try {
      workspaceStorage().setItem(key, JSON.stringify(value));
    } catch {
      warn();
    }
  }
  function change(id: string, duration: number | 'attention' | 'tomorrow', wakeOnFinish = false) {
    const next = { ...saved() },
      row = rows().find((s) => s.session_id === id);
    if (!duration) {
      delete next[id];
      observed.delete(id);
    } else if (row) {
      if (attention(row) || requiresAction(row)) return false;
      const tomorrow = new Date();
      tomorrow.setDate(tomorrow.getDate() + 1);
      tomorrow.setHours(9, 0, 0, 0);
      const until =
        duration === 'attention'
          ? null
          : duration === 'tomorrow'
            ? tomorrow.getTime()
            : Date.now() + duration;
      observed.set(id, observe(row, running(row)));
      next[id] = {
        until,
        wakeOnFinish,
        reply: row.completed_reply_id,
        unread: row.async_completion_unread_count || 0,
      };
    }
    save(next);
    return true;
  }
  createEffect(() => {
    const current = saved();
    if (!Object.keys(current).length) return;
    let next: Record<string, Snooze> | undefined;
    for (const row of rows()) {
      const item = current[row.session_id];
      if (!item) continue;
      const state = observe(row, running(row));
      const previous = observed.get(row.session_id);
      observed.set(row.session_id, state);
      if (row.is_archived || shouldWake(row, item, now(), state.running, !!attention(row), previous)) {
        observed.delete(row.session_id);
        next ||= { ...current };
        delete next[row.session_id];
      }
    }
    if (next) save(next);
  });
  onMount(() => {
    const timer = setInterval(() => setNow(Date.now()), 15000);
    const refresh = (event: StorageEvent) => {
      if (event.key && !event.key.endsWith(key)) return;
      const incoming = read();
      // Rebase on this tab's visible state, including a possibly older reply
      // and unread count. Later transitions, expiry and requests still wake it.
      observed.clear();
      for (const row of rows()) {
        if (incoming[row.session_id]) observed.set(row.session_id, observe(row, running(row)));
      }
      setSaved(incoming);
      setNow(Date.now());
    };
    window.addEventListener('storage', refresh);
    onCleanup(() => {
      clearInterval(timer);
      window.removeEventListener('storage', refresh);
    });
  });
  return { change, get: (id: string) => saved()[id] };
}
