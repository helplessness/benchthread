import { leavingSite } from '../siteSession';

// Serialize writes per editor. An input arriving during a write waits for the
// returned revision. Never automatically retry a conflict or an uncertain save.
type Job = {
  write: () => Promise<void>;
  timer?: ReturnType<typeof setTimeout>;
  running?: Promise<void>;
  pending: boolean;
  paused: boolean;
  first?: number;
};

export class WorkflowDraftAutosave {
  private jobs = new Map<string, Job>();

  schedule(key: string, write: () => Promise<void>) {
    const job: Job = this.jobs.get(key) ?? { write, pending: false, paused: false };
    this.jobs.set(key, job);
    job.write = write;
    job.pending = true;
    job.first ??= Date.now();
    clearTimeout(job.timer);
    if (!job.paused) job.timer = setTimeout(() => void this.flush(key).catch(() => {}),
      Math.min(800, Math.max(0, job.first + 4000 - Date.now())));
  }

  dirty(key: string) {
    const job = this.jobs.get(key);
    return !!job && (job.pending || !!job.running);
  }

  async flush(key: string): Promise<void> {
    const job = this.jobs.get(key);
    if (!job || job.paused) return;
    clearTimeout(job.timer);
    while (job.running) await job.running;
    if (job !== this.jobs.get(key) || !job.pending || job.paused) return;
    job.pending = false;
    job.first = undefined;
    job.running = job.write().catch(error => {
      clearTimeout(job.timer);
      job.pending = true;
      throw error;
    }).finally(() => {
      job.running = undefined;
      if (!job.pending && !job.paused && this.jobs.get(key) === job) this.jobs.delete(key);
    });
    await job.running;
  }

  // An explicit save/confirm takes over any unsent edits and waits for the
  // request already on the wire before reading the revision.
  async pause(key: string) {
    const job = this.jobs.get(key);
    if (!job) return;
    job.paused = true;
    clearTimeout(job.timer);
    try { await job.running; }
    catch (cause) { job.paused = false; throw cause; }
  }

  resume(key: string) {
    const job = this.jobs.get(key);
    if (!job?.paused) return;
    job.paused = false;
    if (job.pending) this.schedule(key, job.write);
    else this.jobs.delete(key);
  }

  forget(key: string) {
    clearTimeout(this.jobs.get(key)?.timer);
    this.jobs.delete(key);
  }

  get pending() {
    return Array.from(this.jobs.keys()).some(key => this.dirty(key));
  }

  async flushAll() {
    const results = await Promise.allSettled(Array.from(this.jobs.keys(), key => this.flush(key)));
    return results.every(r => r.status === 'fulfilled') && !this.pending;
  }
}

export function registerWorkflowAutosave(autosave: WorkflowDraftAutosave) {
  const flush = () => { void autosave.flushAll(); };
  const guard = (event: BeforeUnloadEvent) => {
    if (autosave.pending && !leavingSite()) {
      flush();
      event.preventDefault();
      event.returnValue = '';
    }
  };
  const prepare = (event: Event) => {
    (event as CustomEvent<Promise<boolean>[]>).detail.push(autosave.flushAll());
  };
  const hide = () => { if (document.hidden) flush(); };
  window.addEventListener('beforeunload', guard);
  window.addEventListener('tcode-workflow-flush', prepare);
  document.addEventListener('visibilitychange', hide);
  return () => {
    window.removeEventListener('beforeunload', guard);
    window.removeEventListener('tcode-workflow-flush', prepare);
    document.removeEventListener('visibilitychange', hide);
    flush();
  };
}
