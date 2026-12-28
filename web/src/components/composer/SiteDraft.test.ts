import { createRoot, createSignal } from 'solid-js';
import { afterEach, expect, it, vi } from 'vitest';
import { createSiteDraft } from './SiteDraft';

vi.mock('solid-js', () => vi.importActual('solid-js/dist/solid.js'));
vi.mock('../../siteSession', () => ({ namedSite: true, siteScope: () => 'test' }));

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it('does not reread on frame focus, never restores late drafts, and refreshes explicitly', async () => {
  const page = new EventTarget();
  vi.stubGlobal('window', page);
  const pending: { signal: AbortSignal; finish: (response: Response) => void }[] = [];
  vi.stubGlobal('fetch', vi.fn((_path, init) => new Promise<Response>(finish => {
    expect(JSON.parse(init.body).action).toBe('draft');
    pending.push({signal: init.signal, finish});
  })));
  const now = vi.spyOn(performance, 'now').mockReturnValue(100);
  const [session, setSession] = createSignal('first');
  const write = vi.fn();
  const {draft, dispose} = createRoot(dispose => ({
    draft: createSiteDraft(() => ({session_id: session(), generation: 1, workspace_id: 'same'}),
      () => 'unsent', write),
    dispose,
  }));
  const focus = () => page.dispatchEvent(new Event('focus'));
  const reply = (text: string) => Response.json({result: {text, revision: 4, draft_id: 'sample'}});
  try {
    focus();
    expect(pending).toHaveLength(1);
    setSession('second');
    expect(pending[0].signal.aborted).toBe(true);
    expect(pending).toHaveLength(2);
    pending[1].finish(reply('unsent'));
    await vi.waitFor(() => expect(draft.revision('unsent')).toBe(4));
    pending[0].finish(reply('other'));
    await new Promise(resolve => setTimeout(resolve, 0));
    focus();
    expect(draft.revision('unsent')).toBe(4);
    expect(pending).toHaveLength(2);
    const read = draft.refresh();
    expect(pending).toHaveLength(3);
    pending[2].finish(reply(''));
    await read;
    expect(draft.count()).toBe(0);
    now.mockReturnValue(1700);
    focus();
    expect(pending).toHaveLength(4);
    expect(write).not.toHaveBeenCalled();
  } finally {
    dispose();
  }
  expect(pending[pending.length - 1].signal.aborted).toBe(true);
  focus();
  expect(pending).toHaveLength(4);
});
