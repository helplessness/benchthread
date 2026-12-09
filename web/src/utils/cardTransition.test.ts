import { afterEach, expect, it, vi } from 'vitest';
import { openCardDetail } from './cardTransition';

afterEach(() => vi.unstubAllGlobals());

it.each(['true', 'false'])('uses native snapshots on both surfaces and respects reduced motion (desktop=%s)', async desktop => {
  const source = { style: { viewTransitionName: '' }, dataset: {} } as HTMLElement;
  const target = { style: { viewTransitionName: '' }, dataset: {} } as HTMLElement;
  const open = vi.fn();
  const start = vi.fn((update: () => void) => {
    expect(source.style.viewTransitionName).toBe('tcode-card-detail');
    update();
    expect(target.style.viewTransitionName).toBe('tcode-card-detail');
    return { finished: Promise.resolve() };
  });
  const root = { dataset: { desktop }, classList: { add: vi.fn(), remove: vi.fn() } };
  vi.stubGlobal('document', { documentElement: root, querySelector: (selector: string) => selector === '.detail' ? target : null, startViewTransition: start });
  vi.stubGlobal('window', { matchMedia: () => ({ matches: false }) });
  openCardDetail(source, '.detail', open);
  await Promise.resolve();
  await Promise.resolve();
  expect(open).toHaveBeenCalledTimes(1);
  expect(source.style.viewTransitionName).toBe('');
  expect(target.style.viewTransitionName).toBe('');
  vi.stubGlobal('window', { matchMedia: () => ({ matches: true }) });
  openCardDetail(source, '.detail', open);
  expect(start).toHaveBeenCalledTimes(1);
  expect(open).toHaveBeenCalledTimes(2);
});
