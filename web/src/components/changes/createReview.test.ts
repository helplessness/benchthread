import { createRoot } from 'solid-js';
import { afterEach, expect, it, vi } from 'vitest';
import { createReview } from './createReview';
import type { Preview, Task } from './review';

vi.mock('solid-js', () => vi.importActual('solid-js/dist/solid.js'));
const client = vi.hoisted(() => ({ task: vi.fn(), git: vi.fn() }));
vi.mock('./review', async original => ({
  ...await original<typeof import('./review')>(), reviewClient: () => client,
}));

let dispose: () => void;
afterEach(() => { dispose(); vi.resetAllMocks(); });
function mount(desktop: boolean) {
  return createRoot(stop => {
    dispose = stop;
    return createReview({ workspaceId: 'project', sessionId: 'task', isolated: false, active: true, desktop });
  });
}

it('keeps web task review pending until the receipt list resolves and never requests local Git', async () => {
  let finish!: (value: Task) => void;
  client.task.mockReturnValue(new Promise<Task>(resolve => { finish = resolve; }));
  const review = mount(false);
  expect(review.loading()).toBe(true);
  finish({ files: [{ path: 'task.txt', receipt: 1, status: 'A' }] });
  await vi.waitFor(() => expect(review.loading()).toBe(false));
  expect(review.current()?.path).toBe('task.txt');
  expect(client.git).not.toHaveBeenCalled();
});

it('ignores a late diff after selecting a symlink and retains selection and draft after a failed commit', async () => {
  let finish!: (value: Preview) => void;
  const diff = new Promise<Preview>(resolve => { finish = resolve; });
  client.task.mockResolvedValue({ files: [] });
  client.git.mockImplementation(async (action: string) => {
    if (action === 'repos') return { repos: [{ id: 'one', name: 'app', writable: true }] };
    if (action === 'status') return {
      branch: 'main', version: 'version',
      staged: [{ path: 'first.ts', status: 'M' }, { path: 'second.ts', status: 'M' }],
      work: [{ path: 'link', status: 'T', token: '' }],
    };
    if (action === 'diff') return diff;
    if (action === 'commit') throw new Error('rejected');
    throw new Error(action);
  });
  const review = mount(true);
  await vi.waitFor(() => expect(review.loading()).toBe(false));
  review.select(review.staged()[0]);
  expect(review.reading()).toBe(true);
  review.select(review.work()[0]);
  expect(review.reading()).toBe(false);
  expect(review.preview()?.notice).toBeTruthy();
  finish({ diff: 'old content' });
  await new Promise(resolve => setTimeout(resolve, 0));
  expect(review.preview()?.diff).toBe('');

  review.include([review.staged()[1]], false);
  review.setDraft('keep me');
  review.commit();
  expect(review.confirmation()?.paths).toEqual(['first.ts']);
  expect(client.git.mock.calls.some(([action]) => action === 'commit')).toBe(false);
  review.confirmation()!.accept();
  await vi.waitFor(() => expect(review.busy()).toBe(false));
  expect(client.git).toHaveBeenCalledWith('commit', {
    repo: 'one', version: 'version', paths: ['first.ts'], message: 'keep me',
  });
  expect(review.failedCommit()).toBe('rejected');
  expect(review.draft()).toBe('keep me');
  expect(review.paths()).toEqual(['first.ts']);
});
