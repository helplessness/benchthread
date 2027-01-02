import { createEffect, createMemo, createSignal, on, onCleanup } from 'solid-js';
import { issue, type PhoneGroup, type PhoneJob, type PhoneLink, type PhoneView } from './connection';

export const complete = (job: PhoneJob) => ['completed', 'done', 'failed', 'cancelled', 'blocked', 'timed_out', 'timeout', 'terminated'].includes(job.status);
export const notify = (job: PhoneJob) => job.delivery_status === 'delivered' || job.delivery_status === 'stored'
  || (complete(job) && !job.sync_pending && !!job.accepted_at);

export interface PhoneRecord {
  key: string; session: string; workspace: string; focus: string; time: number;
  job?: PhoneJob; approval?: boolean;
}

// Only the open conversation carries live actions. The index is a projection of
// desktop job records. Never send commands to another conversation from here.
export function createInbox(link: PhoneLink, view: () => PhoneView, seen: Set<string>, changed?:()=>void) {
  const [groups, setGroups] = createSignal<PhoneGroup[]>([]);
  const [loading, setLoading] = createSignal(false);
  const [error, setError] = createSignal('');
  const [revision, setRevision] = createSignal(0);
  const multi = () => !!view().options && view().options?.scope !== 'session';
  let disposed = false;
  async function refresh() {
    if (!multi() || loading() || link.phase() !== 'connected') return;
    setLoading(true); setError('');
    try {
      const response = await link.resource<{groups:PhoneGroup[]}>('library');
      if (!disposed) setGroups(response.groups);
    } catch (e) { if (!disposed) setError(issue(e, '暂时无法更新项目列表')); }
    finally { setLoading(false); }
  }
  createEffect(on(() => link.phase(), phase => {
    if (phase !== 'connected' || !multi()) return;
    void refresh();
    const timer = window.setInterval(refresh, 15000);
    onCleanup(() => clearInterval(timer));
  }));
  onCleanup(() => { disposed = true; });
  const records = createMemo(() => {
    const current = view(), here = current.focus || current.session;
    const rows: PhoneRecord[] = [];
    function add(focus: string, workspace: string, session: string, tasks: PhoneJob[], approval: boolean, stamp: number) {
      const base = {focus, session, workspace};
      if (approval) rows.push({ ...base, approval: true, time: stamp, key: focus + ':approval' });
      for (const job of tasks) rows.push({ ...base, job, time: job.updated_at || 0,
        key: [focus, job.identifier, job.status, job.updated_at || ''].join(':') });
    }
    add(here, current.workspace_name || current.workspace, current.title, current.tasks,
      !!current.approval, current.messages[current.messages.length - 1]?.time || 0);
    for (const g of groups()) for (const s of g.sessions) {
      if (s.key !== here) add(s.key, g.title, s.title, s.tasks, s.approval, s.time);
    }
    return rows.sort((a,b) => Number(!!b.approval) - Number(!!a.approval) || b.time - a.time);
  });
  const notices = createMemo(() => records().filter(r => r.approval || r.job && notify(r.job)));
  const incomplete = () => view().incomplete || groups().some(g => g.sessions.some(s => s.incomplete));
  const unread = (row: PhoneRecord) => { revision(); return row.approval || !seen.has(row.key); };
  const count = createMemo(() => notices().filter(unread).length);
  function read(rows: PhoneRecord[]) {
    for (const row of rows) if (!row.approval) seen.add(row.key);
    changed?.();
    setRevision(i => i + 1);
  }
  return { groups, loading, error, refresh, records, multi, incomplete, notices, count, unread, read };
}
export type Inbox = ReturnType<typeof createInbox>;
