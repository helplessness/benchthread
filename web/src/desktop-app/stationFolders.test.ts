import { describe, expect, it } from 'vitest';
import { folderCommand, siteFolderPreferences, workspaceListDefaults } from '../utils/sessionWorkspaces';
import { reorderSessions } from '../utils/sessionReorder';
import { projectKey, stationFolders } from './stationFolders';

const item = (project: string, id: string, updated: number, running = false) => ({
  workspace_id: project, generation: 1, session_id: id, title: 'task ' + id, updated, running,
});
const a = { workspace_id: 'A', name: 'alpha', generation: 1, sessions: [item('A', 'a', 1), item('A', 'b', 4, true)] };
const b = { workspace_id: 'B', name: 'beta', generation: 1, sessions: [item('B', 'c', 3, true)] };
const c = { workspace_id: 'C', name: 'gamma', generation: 1, sessions: [] };
const folders = [a, b, c];
const [ka, kb, kc] = folders.map(projectKey);
const view = { ...workspaceListDefaults(), grouped: true, names: { [ka]: 'Saved' }, pinned: [kb] };

describe('per-site folder and flat session views', () => {
  it('reads aliases, pins and order from this account index on both surfaces', () => {
    const rows = [
      { ...a, folder: { alias: '临时名', rank: 1, pinned: false } },
      { ...b, folder: { alias: '', rank: 0, pinned: true } },
      { ...c, folder: { alias: '', rank: -1, pinned: false } },
    ];
    const local = { ...view, collapsed: [ka], names: { [kc]: 'old' } };
    const site = siteFolderPreferences(rows, projectKey, local);
    const web = siteFolderPreferences(rows, p => 'id:' + p.workspace_id, local);
    expect(site).toEqual({ grouped: true, collapsed: [ka], pinned: [kb], names: { [ka]: '临时名' }, order: [kb, ka, kc] });
    expect(web.order).toEqual(['id:B', 'id:A', 'id:C']);
    expect(web.names).toEqual({ 'id:A': '临时名' });
    expect([...stationFolders(rows, site, [], new Map(), 'all', '临时名', []).rows.keys()]).toEqual([ka]);
    expect(folderCommand('rename', [rows[0]], 'name')).toEqual({ action: 'organize',
      operation: 'rename', projects: [{ workspace_id: 'A', generation: 1 }], label: 'name' });
    expect(siteFolderPreferences([{ ...a, generation: 2, folder: undefined }], projectKey, site).names).toEqual({});
  });

  it('keeps empty folders, both names searchable and restores each order independently', () => {
    const orders = new Map([[ka, ['a', 'b']], ['flat', ['b', 'a', 'c']]]);
    for (const label of ['alpha', 'saved', '']) {
      const result = stationFolders(folders, view, [], orders, 'all', label, ['lab']);
      expect([...result.rows.keys()]).toEqual(label ? [ka] : [kb, ka, kc]);
      expect([...result.rows.get(ka)!.keys()]).toEqual(['a', 'b']);
    }
    const flat = stationFolders(folders, { ...view, grouped: false }, ['c'], orders, 'all', 'lab', ['lab']);
    expect([...flat.rows.get('flat')!.keys()]).toEqual(['c', 'b', 'a']);
    expect(flat.names.get(projectKey(flat.rows.get('flat')!.get('a')!))).toBe('Saved');
    expect(a.sessions[0].workspace_id).toBe('A');
  });
  it('sorts recent sessions across projects and never moves filtered-out rows', () => {
    const now = workspaceListDefaults();
    const result = stationFolders(folders, now, [], new Map(), 'active', '', []);
    expect(result.full.get('flat')).toEqual(['b', 'c', 'a']);
    expect([...result.rows.get('flat')!.keys()]).toEqual(['b', 'c']);
    const filtered = stationFolders(folders, now, [], new Map([['flat', ['c', 'a', 'b']]]), 'active', '', []);
    expect(reorderSessions(filtered.full.get('flat')!, [...filtered.rows.get('flat')!.keys()], 'b', 'c'))
      .toEqual(['b', 'a', 'c']);
  });
  it('never inherits display preferences from a previous generation', () => {
    const result = stationFolders([{ ...a, generation: 2 }], view, [], new Map(), 'all', '', []);
    expect([...result.names.values()]).toEqual(['alpha']);
    expect(result.rows.has(ka)).toBe(false);
  });
});
