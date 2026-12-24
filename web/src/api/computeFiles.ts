import type { Target } from './compute';
export type Property = { 'x-file-extensions'?: string[]; title?: string; type?: string };

// These are candidate file types only. The server checks the precise version,
// required fields, ambiguity and authorization again at turn admission.
export function inputTypes(targets: Target[]) {
  const extensions = new Set<string>();
  for (const t of targets) {
    for (const field of t.files || []) {
      if (field.kind !== 'file' || !field.pointer.startsWith('/')) continue;
      const property = t.input_schema.properties?.[field.pointer.slice(1)];
      const names = property?.['x-file-extensions'];
      if (Array.isArray(names)) for (const ext of names) {
        if (typeof ext === 'string' && /^\.[a-z0-9.]+$/i.test(ext)) extensions.add(ext.toLowerCase());
      }
    }
  }
  return [...extensions];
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
