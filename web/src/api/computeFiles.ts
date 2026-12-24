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
