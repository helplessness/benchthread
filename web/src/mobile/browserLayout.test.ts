import { describe, expect, it, vi } from 'vitest';
import { availableSettingsSections } from '../utils/settingsSections';
import { isHandset } from './browserLayout';
import { takeInvitation } from './connection';

describe('mobile surfaces', () => {
  it('uses touch and a constrained viewport without taking over narrow desktop windows', () => {
    expect(isHandset(390, 844, false)).toBe(false);
    expect(isHandset(320, 568, true)).toBe(true);
    expect(isHandset(844, 390, true)).toBe(true);
    expect(isHandset(1280, 560, true)).toBe(false);
    expect(isHandset(1024, 768, true)).toBe(false);
  });

  it('keeps device management off ordinary Web and site settings', () => {
    for (const arg of [false, true]) {
      expect(availableSettingsSections(arg, arg).some(s => s.id === 'mobile')).toBe(false);
      expect(availableSettingsSections(arg, arg, true).some(s => s.id === 'mobile')).toBe(true);
    }
  });

  it('accepts just an exact fragment, never a query parameter or a second token', () => {
    const proof = 'Z_-'.repeat(14) + 'x';
    for (const hash of ['#invite=' + proof, '#invite=' + proof + '&key=1', '#invite=short', '#', '']) {
      const replaceState = vi.fn();
      const token = takeInvitation({ hash, search: '?invite=ignored' } as Location, { replaceState } as unknown as History);
      expect(token).toBe(hash === '#invite=' + proof ? proof : undefined);
      expect(replaceState).toHaveBeenCalledExactlyOnceWith(null, '', '/');
    }
    const replaceState = vi.fn();
    expect(takeInvitation({ hash: '', search: '' } as Location, { replaceState } as unknown as History)).toBeUndefined();
    expect(replaceState).not.toHaveBeenCalled();
  });
});
