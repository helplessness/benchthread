import type { Target } from './compute';
export const MAX_STATION_ATTACHMENTS = 64;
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
    const required = t.input_schema.required || [];
    return !!p && (!required.length || required.includes(key)) &&
      !(p['x-file-extensions'] || p.items?.['x-file-extensions']);
  }));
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
