import { describe, expect, it, vi } from 'vitest';
import { browserLiveStore } from './browserLive';

describe('browser live store', () => {
  it('waits for a new browser event before showing a previous turn again', () => {
    const parentSessionId = 'new-turn-parent';
    const browserSessionId = 'reused-browser';
    const update = { parentSessionId, browserSessionId, status: 'ready' };
    const active = () => browserLiveStore.activeForParent(parentSessionId, item => !item.previousTurn);
    browserLiveStore.upsert(update);
    expect(active()?.browserSessionId).toBe(browserSessionId);

    browserLiveStore.beginObservationTurn(parentSessionId);
    browserLiveStore.upsert({ ...update, frameSeq: 8 }, true);
    expect(active()).toBeNull();
    expect(browserLiveStore.activeForParent(parentSessionId)?.browserSessionId).toBe(browserSessionId);

    browserLiveStore.upsert(update);
    expect(active()?.browserSessionId).toBe(browserSessionId);
  });

  it('routes a browser event to its parent session and preserves viewer state', () => {
    const suffix = Date.now().toString(36);
    const parentSessionId = `parent-${suffix}`;
    const browserSessionId = `browser-${suffix}`;

    browserLiveStore.upsertFromAgentEvent({
      parent_session_id: parentSessionId,
      session_id: `agent-${suffix}`,
      browser_session_id: browserSessionId,
      workspace_id: 'workspace-1',
      status: 'ready',
      action: 'open',
      url: 'https://example.com',
      title: 'Example Domain',
      frame_seq: 2,
    }, 'fallback-parent');

    const active = browserLiveStore.activeForParent(parentSessionId);
    expect(active?.browserSessionId).toBe(browserSessionId);
    expect(active?.title).toBe('Example Domain');
    expect(active?.frameSeq).toBe(2);

    browserLiveStore.setHidden(active!.key, true);
    expect(browserLiveStore.activeForParent(parentSessionId)?.hidden).toBe(true);

    browserLiveStore.upsert({
      parentSessionId,
      browserSessionId,
      status: 'running',
      frameSeq: 3,
    });
    expect(browserLiveStore.activeForParent(parentSessionId)?.hidden).toBe(true);
    expect(browserLiveStore.activeForParent(parentSessionId)?.frameSeq).toBe(3);

    const childBrowserId = `${browserSessionId}-child`;
    browserLiveStore.upsert({ parentSessionId, browserSessionId: childBrowserId, status: 'ready' });
    const child = browserLiveStore.sessions().find((item) => item.browserSessionId === childBrowserId)!;
    expect(child.hidden).toBe(true);
    browserLiveStore.setHidden(child.key, false);
    expect(browserLiveStore.sessions().filter((item) => item.parentSessionId === parentSessionId)
      .every((item) => !item.hidden)).toBe(true);
  });

  it('clears sensitive preview metadata when a browser session ends', () => {
    const suffix = Date.now().toString(36);
    const parentSessionId = `terminal-parent-${suffix}`;
    const browserSessionId = `terminal-browser-${suffix}`;

    browserLiveStore.upsert({
      parentSessionId,
      browserSessionId,
      status: 'ready',
      url: 'https://private.example/account',
      title: 'Private account',
      frameSeq: 9,
      error: 'page details',
    });
    browserLiveStore.upsert({
      parentSessionId,
      browserSessionId,
      status: 'closed',
      url: 'https://private.example/account',
      title: 'Private account',
      frameSeq: 9,
      error: 'page details',
    });

    const active = browserLiveStore.activeForParent(parentSessionId);
    expect(active?.status).toBe('closed');
    expect(active?.url).toBe('');
    expect(active?.title).toBe('');
    expect(active?.frameSeq).toBe(0);
    expect(active?.error).toBe('');
  });

  it('batches frame writes and restores the latest session after pagehide', async () => {
    vi.useFakeTimers();
    const page = new EventTarget();
    let saved: string | null = null;
    const setItem = vi.fn((_key: string, value: string) => { saved = value; });
    vi.stubGlobal('window', page);
    vi.stubGlobal('sessionStorage', { getItem: () => saved, setItem });
    try {
      vi.resetModules();
      const { browserLiveStore: store } = await import('./browserLive');
      const frame = { parentSessionId: 'parent', browserSessionId: 'first', workspaceId: 'fixture', status: 'ready' };
      const sibling = { ...frame, browserSessionId: 'second' };
      store.upsert(frame);
      store.setHidden('parent:first', true);
      store.upsert(sibling);
      expect(store.activeForParent('parent')?.browserSessionId).toBe('first');
      expect(store.activeForParent('parent', item => item.browserSessionId === 'second')?.browserSessionId).toBe('second');
      store.beginObservationTurn('parent');
      vi.advanceTimersByTime(1);
      setItem.mockClear();

      for (let frameSeq = 1; frameSeq <= 200; frameSeq++) {
        store.upsert({ ...frame, frameSeq, title: 'Private title', url: 'https://private.example' }, true);
      }
      expect(store.sessions()[0].frameSeq).toBe(200);
      expect(setItem).not.toHaveBeenCalled();
      vi.advanceTimersByTime(1_000);
      expect(setItem).toHaveBeenCalledTimes(1);
      expect(JSON.parse(saved!)[0]).toMatchObject({ frameSeq: 200, hidden: true, previousTurn: true, title: '', url: '', error: '' });

      store.upsert({ ...sibling, frameSeq: 201 }, true);
      page.dispatchEvent(new Event('pagehide'));
      expect(setItem).toHaveBeenCalledTimes(2);
      vi.resetModules();
      const { browserLiveStore: restored } = await import('./browserLive');
      expect(restored.activeForParent('parent')).toMatchObject({ browserSessionId: 'second', frameSeq: 201, hidden: true, previousTurn: true });

      restored.upsert({ ...sibling, frameSeq: 202 }, true);
      restored.upsert({ ...sibling, status: 'closed' }, true);
      expect(JSON.parse(saved!)[1]).toMatchObject({ status: 'closed', frameSeq: 0 });
      vi.advanceTimersByTime(1_000);
      expect(setItem).toHaveBeenCalledTimes(3);
    } finally {
      vi.useRealTimers();
      vi.unstubAllGlobals();
    }
  });
});
