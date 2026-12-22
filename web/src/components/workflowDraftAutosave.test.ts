import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { WorkflowDraftAutosave } from './workflowDraftAutosave';

describe('temporary draft autosave', () => {
  beforeEach(() => { vi.useFakeTimers(); });
  afterEach(() => { vi.useRealTimers(); });

  it('coalesces typing per draft and saves continuous edits within four seconds', async () => {
    const queue = new WorkflowDraftAutosave();
    const saved: string[] = [];
    const save = (value: string) => async () => { saved.push(value); };
    queue.schedule('a',save('first'));
    queue.schedule('b',save('another'));
    for (let i = 0; i < 8; ++i) {
      queue.schedule('a',save(String(i)));
      await vi.advanceTimersByTimeAsync(500);
    }
    expect(saved).toEqual(['another','7']);
    expect(queue.pending).toBe(false);
  });

  it('waits for the previous reply before sending the newest input even on exit', async () => {
    const queue = new WorkflowDraftAutosave();
    let release!: () => void;
    const order: string[] = [];
    queue.schedule('a',async () => {
      order.push('started');
      await new Promise<void>(resolve => { release = resolve; });
      order.push('saved');
    });
    await vi.advanceTimersByTimeAsync(900);
    queue.schedule('a',async () => {order.push('obsolete');});
    queue.schedule('a',async () => {order.push('latest');});
    const p = queue.flushAll();
    expect(order).toEqual(['started']);
    release();
    expect(await p).toBe(true);
    await vi.advanceTimersByTimeAsync(2000);
    expect(order).toEqual(['started','saved','latest']);
  });

  it('lets manual updates supersede timers and keeps edits after validation fails', async () => {
    const queue = new WorkflowDraftAutosave();
    const save = vi.fn(async () => {});
    queue.schedule('a',save);
    await queue.pause('a');
    queue.forget('a');
    queue.resume('a');
    await vi.advanceTimersByTimeAsync(2000);
    expect(save).not.toHaveBeenCalled();
    queue.schedule('a',save);
    await queue.pause('a');
    queue.resume('a');
    await vi.advanceTimersByTimeAsync(800);
    expect(save).toHaveBeenCalledTimes(1);
  });

  it('does not keep retrying failed requests or revive a discarded edit', async () => {
    const queue = new WorkflowDraftAutosave();
    const save = vi.fn().mockRejectedValueOnce(new Error('offline')).mockResolvedValue(undefined);
    queue.schedule('a',save);
    await vi.advanceTimersByTimeAsync(12000);
    expect(queue.pending).toBe(true);
    expect(save).toHaveBeenCalledTimes(1);
    await queue.flush('a');
    expect(queue.pending).toBe(false);
    queue.schedule('a',save);
    queue.forget('a');
    await vi.advanceTimersByTimeAsync(1500);
    expect(save).toHaveBeenCalledTimes(2);
  });
});
