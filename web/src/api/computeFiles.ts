import type { Target } from './compute';
import type { Entry, Station, fileSession } from './space';
export const MAX_STATION_ATTACHMENTS = 64;

// Only the station references are offered to compute tools. Pin a mixed
// selection to the exact draft and versions, never to the number of chips.
export function mixedAttachmentSelection(draft: string, files: readonly {
  id: string; name: string; siteRef?: unknown; path?: string;
}[]) {
  const inputs = files.filter(f => f.siteRef);
  if (!inputs.length || inputs.length === files.length) return;
  return {
    key: JSON.stringify([draft, files.map(f => [f.id, f.name, f.path, f.siteRef])]),
    label: `仅将 ${inputs.length === 1 ? inputs[0].name : inputs.length + ' 个本站附件'} 用于计算，其余 ${files.length - inputs.length} 项仅作参考`,
  };
}
export type Property = { items?: Property; 'x-file-extensions'?: string[]; title?: string; type?: string };

// These are candidate file types only. The server checks the precise version,
// required fields, ambiguity and authorization again at turn admission.
export function inputTypes(targets: Target[]) {
  const extensions = new Set<string>();
  for (const t of targets) {
    for (const field of t.files || []) {
      if (!['file', 'file_or_directory'].includes(field.kind) || !field.pointer.startsWith('/')) continue;
      const property = t.input_schema.properties?.[field.pointer.slice(1)];
      const names = property?.['x-file-extensions'] ?? property?.items?.['x-file-extensions'];
      if (Array.isArray(names)) for (const ext of names) {
        if (typeof ext === 'string' && /^\.[a-z0-9.]+$/i.test(ext)) extensions.add(ext.toLowerCase());
      }
    }
  }
  return [...extensions];
}

// Keep ordinary files in the project by default when extensions are unknown.
export function acceptsGenericFile(targets: Target[]) {
  return targets.some(t => t.files.some(field => {
    if (!['file', 'file_or_directory'].includes(field.kind)) return false;
    const key = field.pointer.slice(1);
    const p = t.input_schema.properties?.[key];
    return !!p && !(p['x-file-extensions'] || p.items?.['x-file-extensions']);
  }));
}

export type UploadDestination = 'project' | 'personal' | 'auto';

// Never promote a generic project file to a personal artifact without an explicit choice.
// The first choice describes what the existing per-extension defaults actually do.
export function uploadDestinations(personal: number, project: number, generic: boolean): UploadDestination[] {
  if (!project) return ['personal', 'project'];
  if (!personal) return generic ? ['project', 'personal'] : ['project'];
  return generic ? ['auto', 'project', 'personal'] : ['auto', 'project'];
}

// Keep the original manifest name as the lookup key and title.
export function siteFileLabel(name: string, kind?: string) {
  return kind === 'artifact_bundle' && /^exec-[a-f0-9]{32}$/.test(name)
    ? '计算结果 · ' + name.slice(5,13) : name;
}

export function sameSiteObject(a?: Record<string,string>, b?: Record<string,string>) {
  return !!a && !!b && a.kind === b.kind && a.service_id === b.service_id && a.space_id === b.space_id &&
    a.artifact_id === b.artifact_id && a.bundle_id === b.bundle_id && !!a.version && a.version === b.version;
}

// Opening a job reads only its pinned version. A failed result lookup must
// never fall back to listing unrelated files or a same-name replacement.
export async function openFileView(client: ReturnType<typeof fileSession>, ref?: Entry['ref']) {
  const space = await client.open();
  client.signal.throwIfAborted();
  const bundle = ref ? await client.info(ref) : undefined;
  const page = ref ? undefined : await client.list();
  client.signal.throwIfAborted();
  if (ref && !sameSiteObject(bundle?.ref, ref)) throw Error('结果版本已变化，请返回任务重新核对。');
  return {space, bundle, page};
}

// Personal Files saves run in the trusted desktop renderer, outside the site's
// browser-download path. Share the verified receipt only inside that renderer.
type SavedMember = Pick<Station, 'site' | 'binding' | 'origin'> & {
  job: string; version: string; member: number;
};
const saveListeners = new Set<(member: SavedMember) => void>();

export function onResultSaved(listener: (member: SavedMember) => void) {
  saveListeners.add(listener);
  return () => saveListeners.delete(listener);
}

export function noteResultSaved(station: Station, item: Entry, member: number,
  result: {ref: Entry['ref']; state: string}) {
  if (result.state !== 'delivered' || item.ref.kind !== 'artifact_bundle' ||
      !sameSiteObject(item.ref, result.ref) || !/^exec-[a-f0-9]{32}$/.test(item.name) ||
      !Number.isSafeInteger(member) || member < 0 || member >= item.count) return;
  const {site, binding, origin} = station;
  for (const listener of saveListeners)
    listener({site, binding, origin, job: item.name, member, version: item.ref.version});
}

// Preserve compound extensions and never offer another selected file's name.
export function copyName(name: string, taken: string[]) {
  const dot = name.indexOf('.');
  const base = dot > 0 ? name.slice(0, dot) : name;
  const ext = name.slice(base.length);
  const match = /^(.*)-(\d{1,6})$/.exec(base);
  const occupied = new Set(taken.map(n => n.toLowerCase()));
  const stem = Array.from(match?.[1] || base);
  const utf8 = new TextEncoder();
  for (let n = match ? Number(match[2]) + 1 : 2; ; n++) {
    const suffix = '-' + n + ext;
    while (stem.length && utf8.encode(stem.join('') + suffix).length > 255) stem.pop();
    if (!stem.length) throw Error('文件名过长，请缩短名称后再选择。');
    const candidate = stem.join('') + suffix;
    if (!occupied.has(candidate.toLowerCase())) return candidate;
  }
}
