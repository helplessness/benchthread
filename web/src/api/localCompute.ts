import { type Job, type Location, type Target, supportedForm } from './compute';
import { fileForm } from './computeFiles';

export type Context = { workspace_id: string; session_id: string };
type Binding = Pick<Location, 'site' | 'binding'>;
export type Link = { reference: string; target: Binding | null };
export type Focus = Context & { reference: string; target: Binding };
export type Card = {
  job: Job;
  reference: string;
  later: boolean;
  continuation?: 'ready' | 'continued' | 'save' | 'review';
  proof?: string;
  saved?: number;
};

async function invoke<T>(action: string, context: Context, signal: AbortSignal, link?: Link): Promise<T> {
  const response = await fetch('/api/desktop/compute', {
    method: 'POST',
    signal,
    redirect: 'error',
    cache: 'no-store',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      action,
      workspace_id: context.workspace_id,
      session_id: context.session_id,
      key: link?.reference,
      target: link?.target,
    }),
  });
  const value = await response.json();
  signal.throwIfAborted();
  if (!response.ok) throw Error('暂时无法确认，请按原号核实');
  return value;
}

export const connections = (context: Context, signal: AbortSignal) =>
  invoke<{ links: Link[] }>('links', context, signal);

export const original = (link: Link, signal: AbortSignal) =>
  invoke<{ session: string; workspace: string }>(
    'origin',
    { workspace_id: '', session_id: '' },
    signal,
    link
  );

export const unlink = (context: Context, link: Link, signal: AbortSignal) =>
  invoke<{ detached: boolean }>('unlink', context, signal, link);

export function matches(previous: Job, next: Job) {
  return (
    previous.instance_id === next.instance_id &&
    previous.execution_id === next.execution_id &&
    previous.request_id === next.request_id &&
    previous.request_digest === next.request_digest &&
    previous.attempt === next.attempt &&
    previous.target_id === next.target_id &&
    next.revision >= previous.revision &&
    (!['failed', 'cancelled', 'succeeded'].includes(previous.execution_state) ||
      previous.execution_state === next.execution_state)
  );
}

export async function readLink(context: Context, link: Link, signal: AbortSignal, previous?: Job) {
  if (!link.target) throw Error('请用原账号登录');
  const row = await invoke<Card>('linked', context, signal, link);
  if (
    !row?.job ||
    row.reference !== link.reference ||
    !row.job.execution_id ||
    (previous && !matches(previous, row.job))
  )
    throw Error('请重新核对原任务');
  return row;
}

export const host = (s: Location) => new URL(s.origin).host;
export const live = (row: Job) =>
  row.publication_state === 'pending' || !['failed', 'succeeded', 'cancelled'].includes(row.execution_state);

export function fileTargets(items: Target[]) {
  return items.filter((t) => {
    if (!supportedForm(t) || t.output.contract !== 'artifact-bundle-v1') return false;
    const fields = fileForm(t).filter((field) => !field.optional);
    return fields.length && fields.length <= 8 && fields.every((f) => f.kind !== 'directory');
  });
}

// Only preselect an unambiguous catalog match. A suggestion cannot upload or submit anything.
export function suggest(text: string, list: Target[]) {
  const norm = (s: string) => s.normalize('NFKC').toLowerCase().trim();
  const prompt = norm(text);
  const found = list.filter((t) =>
    [t.target_id, t.label, t.tool].some(
      (id) => typeof id === 'string' && norm(id).length >= 2 && prompt.includes(norm(id))
    )
  );
  return found.length === 1 ? found[0].target_id : list.length === 1 ? list[0].target_id : '';
}

export function localPath(input: string) {
  const value = input.replace(/^\/workspace\//, '');
  if (
    !value ||
    /[\u0000-\u001f\\]/.test(value) ||
    value.split('/').some((p) => !p || p === '.' || p === '..')
  )
    throw Error('请从本机项目重新选择文件');
  return value;
}

export function deadline(row: Job) {
  const limits = [row.time_limits?.total_deadline_ms, row.run_deadline_ms];
  if (row.execution_state === 'queued') limits.push(row.time_limits?.queue_deadline_ms);
  const candidates = limits.filter(
    (n): n is number => !!n && Number.isSafeInteger(n) && n > 0 && n < 8.64e15
  );
  return candidates.length ? Math.min(...candidates) : undefined;
}
