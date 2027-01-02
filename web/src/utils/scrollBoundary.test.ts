import { afterEach, expect, it, vi } from 'vitest';
import { followsChatBottom, passVerticalScrollToParent } from './scrollBoundary';

afterEach(() => vi.unstubAllGlobals());

it('keeps following when a queued turn grows before the last automatic scroll event', () => {
  const pane = { scrollTop: 59, clientHeight: 783, scrollHeight: 842 };
  const followedTop = pane.scrollTop;
  expect(followsChatBottom(pane)).toBe(true);
  pane.scrollHeight = 1055;
  expect(followsChatBottom(pane, followedTop)).toBe(true);
  expect(followsChatBottom(pane)).toBe(false);
});

it('leaves a reader in place after a small upward scroll and resumes at the bottom', () => {
  const pane = { scrollTop: 52, clientHeight: 783, scrollHeight: 842 };
  expect(followsChatBottom(pane, 59)).toBe(false);
  pane.scrollTop = 58.5;
  expect(followsChatBottom(pane)).toBe(true);
});

it('keeps the tail when removing the running dock clamps scroll before the final row grows', () => {
  // Chromium delivers a single scroll event after both layout changes.
  const pane = { scrollTop: 2300, clientHeight: 783, scrollHeight: 3083 };
  const autoBottom = pane.scrollTop;
  pane.scrollTop -= 60;
  pane.scrollHeight -= 60;
  pane.scrollHeight += 96;
  expect(followsChatBottom(pane, autoBottom)).toBe(true);
  // A wheel, pointer, keyboard, or search action revokes the auto position.
  expect(followsChatBottom(pane)).toBe(false);
  pane.scrollHeight -= 36;
  expect(followsChatBottom(pane, autoBottom)).toBe(false);
});

it('hands off at both edges, preserves nested scrolling, zoom and wheel units', () => {
  const outer = { parentElement: null, scrollTop: 100, clientHeight: 200, scrollHeight: 900, scrollBy: vi.fn() };
  const viewport = { parentElement: outer, scrollTop: 0, clientHeight: 100, scrollHeight: 300 };
  const inner = { parentElement: viewport, scrollTop: 40, clientHeight: 50, scrollHeight: 200 };
  vi.stubGlobal('window', { getComputedStyle: () => ({ overflowY: 'auto' }) });
  const wheel = (changes = {}) => ({ target: viewport, currentTarget: viewport, deltaY: -20, deltaX: 0, deltaMode: 0,
    ctrlKey: false, metaKey: false, defaultPrevented: false, preventDefault: vi.fn(), ...changes } as unknown as WheelEvent);
  const up = wheel(); passVerticalScrollToParent(up);
  expect(up.preventDefault).toHaveBeenCalled();
  expect(outer.scrollBy).toHaveBeenLastCalledWith({ top: -20, behavior: 'instant' });
  outer.scrollBy.mockClear();
  passVerticalScrollToParent(wheel({ target: inner }));
  passVerticalScrollToParent(wheel({ ctrlKey: true }));
  passVerticalScrollToParent(wheel({ deltaX: 40 }));
  viewport.scrollTop = 100; passVerticalScrollToParent(wheel());
  expect(outer.scrollBy).not.toHaveBeenCalled();
  viewport.scrollTop = 200; passVerticalScrollToParent(wheel({ deltaY: 2, deltaMode: 1 }));
  expect(outer.scrollBy).toHaveBeenLastCalledWith({ top: 32, behavior: 'instant' });
  outer.scrollTop = 700; outer.scrollBy.mockClear();
  const bottom = wheel({ deltaY: 20 }); passVerticalScrollToParent(bottom);
  expect(bottom.preventDefault).not.toHaveBeenCalled();
  expect(outer.scrollBy).not.toHaveBeenCalled();
});
