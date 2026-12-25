import type { Project, ProjectRef, Summary } from './workbench';
import type { WorkspaceListPreferences } from '../utils/sessionWorkspaces';

export const flat = 'flat';
export const projectKey = (item: ProjectRef) => JSON.stringify([item.workspace_id, item.generation]);

function comparator(order: string[], pins: string[]) {
  const rank = new Map(order.map((id, index) => [id, index]));
  const pinned = new Set(pins);
  return (a: string, b: string) => Number(pinned.has(b)) - Number(pinned.has(a))
    || (rank.get(a) ?? rank.size) - (rank.get(b) ?? rank.size);
}

// Grouping and filtering only affect presentation. Keep the complete order so
// a drag or keyboard move while searching leaves hidden entries in their slots.
export function stationFolders(projects: Project[], view: WorkspaceListPreferences,
  pins: string[], orders: Map<string, string[]>, filter: string, query: string, site: string[]) {
  const matches = (text: string) => text.toLocaleLowerCase().includes(query);
  const all = !query || site.some(matches);
  const compare = comparator(view.order, view.pinned);
  const sorted = [...projects].sort((a, b) => compare(projectKey(a), projectKey(b)));
  const names = new Map<string, string>();
  const rows = new Map<string, Map<string, Summary>>();
  const full = new Map<string, string[]>();
  const visible = new Set<string>();
  function collect(key: string, items: Summary[]) {
    const rank = comparator(orders.get(key) || [], pins);
    const sorted = [...items].sort((a, b) => rank(a.session_id, b.session_id)
      || b.updated - a.updated || a.session_id.localeCompare(b.session_id));
    const sessions = new Map(sorted.filter(s => visible.has(s.session_id)).map(s => [s.session_id, s]));
    full.set(key, sorted.map(s => s.session_id));
    if (sessions.size || (view.grouped && !query && filter === 'all')) rows.set(key, sessions);
  }
  for (const p of sorted) {
    const key = projectKey(p);
    const name = view.names[key] || p.name;
    names.set(key, name);
    const whole = all || matches(name) || matches(p.name);
    for (const item of p.sessions) {
      if ((whole || matches(item.title)) && (filter === 'all' ||
        (filter === 'active' ? item.running : item.state === filter))) visible.add(item.session_id);
    }
    if (view.grouped) collect(key, p.sessions);
  }
  if (!view.grouped) collect(flat, sorted.flatMap(p => p.sessions));
  return { rows, names, full };
}
