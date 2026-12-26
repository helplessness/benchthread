import { describe, expect, it } from 'vitest';
import { companionKey, includeCompanion, isCompanionView, parseCompanionState, restoreSideChatTabs, settingsOnlyCompanionState, workspaceCompanions } from './companionState';

describe('companion tab state', () => {
  it('keeps tabs on restore and never reopens a retired generation in a same-name project', () => {
    const state = JSON.stringify({tabs:['preview:ester.sdf'], active:'preview:ester.sdf', closed:['preview:report.xml']});
    const stored = new Map([[companionKey('owner', 'lab', 3), state]]);
    const restored = (g: number) => parseCompanionState(stored.get(companionKey('owner', 'lab', g)) ?? null);
    expect(restored(3)).toMatchObject({ active:'preview:ester.sdf', closed:['preview:report.xml'] });
    expect(restored(4)).toEqual({tabs:['collaboration'], active:'collaboration', closed:[]});
    expect(companionKey('owner', 'lab', undefined)).toBe('');
    expect(companionKey('owner', 'lab', 1)).toBe('tcode-companion-tabs-v1:owner:lab');
    expect(companionKey('owner', 'lab', 3)).not.toBe(companionKey('other', 'lab', 3));
  });
  it('scopes message previews to the original chat without dropping project files or unrelated tabs', () => {
    const message = 'preview:ester.sdf#' + encodeURIComponent(JSON.stringify({message_id:'m1'}));
    const shared = 'preview:ester.sdf#' + encodeURIComponent(JSON.stringify({ref:{version:'one'}}));
    const saved = parseCompanionState(JSON.stringify({tabs:['assets', shared, message, 'sidechat:s1'], active:message,
      closed:[message.replace('ester.sdf', 'ring.pdb'), 'preview:lab%23a.sdf','sidechat:s2']}));
    expect(workspaceCompanions(saved)).toEqual({tabs:['assets', shared], active:shared, closed:['preview:lab%23a.sdf']});
    expect(saved.active).toBe(message);
  });
  it('keeps distinct previews in order when opening, reselecting and restoring tabs', () => {
    const first = includeCompanion(['assets'], 'preview:a%2Fdata.csv');
    const both = includeCompanion(first, 'preview:b%2Fdata.csv');
    expect(both).toEqual(['assets','preview:a%2Fdata.csv','preview:b%2Fdata.csv']);
    expect(includeCompanion(both, 'preview:a%2Fdata.csv')).toBe(both);
    const stored = {tabs:both, active:both[1], closed:[]};
    expect(restoreSideChatTabs(parseCompanionState(JSON.stringify(stored)), [])).toEqual(stored);
  });
  it('does not restore a browser tab without its live desktop session', () => {
    expect(parseCompanionState(JSON.stringify({tabs:['collaboration','browser:manual-browser-test'],active:'browser:manual-browser-test',closed:[]})))
      .toEqual({tabs:['collaboration'],active:'collaboration',closed:[]});
  });
  it('restores valid tabs and discards stale values', () => {
    expect(parseCompanionState(JSON.stringify({
      tabs: ['collaboration', 'preview:outputs%2Fone.pdb', 'page:review', 'page:missing'],
      active: 'preview:outputs%2Fone.pdb', closed: ['assets', 'page:missing'],
    }))).toEqual({
      tabs: ['collaboration', 'preview:outputs%2Fone.pdb', 'page:review'],
      active: 'preview:outputs%2Fone.pdb', closed: ['assets'],
    });
  });

  it('falls back safely for corrupt state', () => {
    expect(parseCompanionState('{')).toEqual({ tabs: ['collaboration'], active: 'collaboration', closed: [] });
    expect(isCompanionView('changes')).toBe(true);
    expect(isCompanionView('preview:%E0%A4%A')).toBe(false);
  });

  it('drops tabs that are unavailable on the current surface', () => {
    const allowed = (page: string) => !['mcp', 'settings'].includes(page);
    expect(parseCompanionState(JSON.stringify({
      tabs: ['collaboration', 'page:mcp', 'page:settings', 'page:plugins'],
      active: 'page:settings', closed: ['page:mcp', 'assets'],
    }), allowed)).toEqual({
      tabs: ['collaboration', 'page:plugins'], active: 'page:plugins', closed: ['assets'],
    });
  });

  it('merges legacy Web settings tabs and preserves the active tab', () => {
    const migrated = parseCompanionState(JSON.stringify({
      tabs: ['assets', 'page:mcp', 'page:settings', 'page:plugins'],
      active: 'page:mcp', closed: ['page:mcp', 'changes'],
    }));
    expect(migrated).toEqual({
      tabs: ['assets', 'page:settings', 'page:plugins'], active: 'page:settings', closed: ['changes'],
      settingsSection: 'mcp',
    });
    expect(parseCompanionState(JSON.stringify(restoreSideChatTabs(migrated, [])))).toEqual(migrated);
    expect(parseCompanionState(JSON.stringify({
      tabs: ['assets'], active: 'assets', closed: ['page:mcp'],
    }))).toEqual({tabs: ['assets'], active: 'assets', closed: ['page:settings'], settingsSection: 'mcp'});
  });

  it('keeps ordinary settings active when a separate legacy MCP tab was also present', () => {
    const saved = {tabs: ['page:settings', 'page:mcp'], active: 'page:settings', closed: []};
    expect(parseCompanionState(JSON.stringify(saved)).settingsSection).toBeUndefined();
    expect(parseCompanionState(JSON.stringify({...saved, settingsSection: 'models'})).settingsSection).toBe('models');
    expect(parseCompanionState(JSON.stringify({...saved, settingsSection: 'invalid'})).settingsSection).toBeUndefined();
    expect(parseCompanionState(JSON.stringify({...saved, settingsSection: 'mcp'}), page => page !== 'settings').settingsSection).toBeUndefined();
  });

  it('restores independent paper preview tabs', () => {
    const paper = `paper:${encodeURIComponent(JSON.stringify({id:'paper-123',title:'Example paper'}))}`;
    expect(isCompanionView(paper)).toBe(true);
    expect(parseCompanionState(JSON.stringify({tabs:['page:library',paper],active:paper,closed:[]}))).toEqual({
      tabs:['page:library',paper],active:paper,closed:[],
    });
  });

  it('persists only open Web settings when there is no workspace', () => {
    const saved = settingsOnlyCompanionState({
      tabs: ['preview:private.txt', 'sidechat:old', 'page:settings'],
      active: 'page:settings', closed: ['page:jobs'], settingsSection: 'models',
    });
    expect(parseCompanionState(JSON.stringify(saved))).toEqual({
      tabs: ['collaboration', 'page:settings'], active: 'page:settings', closed: [], settingsSection: 'models',
    });
    expect(settingsOnlyCompanionState({...saved, active: 'preview:private.txt'}).active).toBe('collaboration');
    expect(settingsOnlyCompanionState({...saved, tabs: ['preview:private.txt'], closed: ['page:settings']})).toEqual({
      tabs: ['collaboration'], active: 'collaboration', closed: [],
    });
  });
});
