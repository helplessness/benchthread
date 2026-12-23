import type { Target } from './compute';
import type { Entry } from './space';

export type Property = { 'x-file-extensions'?: string[]; title?: string; type?: string; items?: { type?: string }; maxItems?: number };
export type FileField = {
  pointer: string;
  kind: string;
  label: string;
  optional: boolean;
  multiple: boolean;
  limit: number;
  alternative?: FileField;
};

function matches(kind: string, entry: Entry) {
  if (entry.ref.kind === 'artifact') return kind === 'file' || kind === 'file_or_directory';
  if (entry.ref.kind === 'artifact_bundle') return kind === 'directory' || kind === 'file_or_directory';
  return false;
}

export function accepts(field: FileField, file: Entry) {
  return matches(field.kind, file) || (field.alternative && matches(field.alternative.kind, file));
}

// An exclusive "one object or a list" contract uses one picker. The object
// stays a scalar until the user chooses a second file.
export function resolveField(field: FileField, entries: Entry[]) {
  if (!entries.length) throw Error('请选择文件或目录');
  const alt = field.alternative;
  const use = alt && (entries.length > 1 || !matches(field.kind, entries[0])) ? alt : field;
  if (entries.length > use.limit || !entries.every((e) => matches(use.kind, e)))
    throw Error('请核对所选文件的数量和类型');
  return use;
}

export function fileForm(item?: Target): FileField[] {
  if (!item?.files?.length) return [];
  const schema = item.input_schema;
  const required = schema?.required ?? [];
  if (!schema?.properties || !Array.isArray(required) || item.files.length > 64) return [];
  const fields: FileField[] = [];
  for (const field of item.files) {
    if (
      !['file', 'directory', 'file_or_directory'].includes(field.kind) ||
      !/^\/[a-zA-Z][a-zA-Z0-9_]{0,100}$/.test(field.pointer) ||
      fields.some((f) => f.pointer === field.pointer)
    )
      return [];
    const key = field.pointer.slice(1);
    const prop = schema.properties[key];
    if (!prop || (prop.type && !['array', 'object'].includes(prop.type))) return [];
    const multiple = prop.type === 'array';
    const title = typeof prop.title === 'string' && prop.title.trim().length <= 40 ? prop.title.trim() : '';
    fields.push({
      ...field,
      label: item.files.length === 1 ? '站点文件' : title || key,
      optional: !required.includes(key),
      multiple,
      limit: multiple ? Math.min(64, prop.maxItems ?? 64) : 1,
    });
  }
  if (required.some((name) => !fields.some((f) => f.pointer.slice(1) === name))) return [];
  const choices = schema.oneOf ?? schema.anyOf;
  if (choices) {
    if (
      fields.length !== 2 ||
      required.length ||
      !Array.isArray(choices) ||
      choices.length !== 2 ||
      !fields.every((f) =>
        choices.some((c) => c?.required?.length === 1 && c.required[0] === f.pointer.slice(1))
      )
    )
      return [];
    const [first, second] = fields[0].multiple ? [fields[1], fields[0]] : fields;
    if (
      first.multiple ||
      (second.multiple
        ? first.kind !== second.kind
        : new Set([first.kind, second.kind]).size !== 2 ||
          [first, second].some((f) => f.kind === 'file_or_directory'))
    )
      return [];
    return [{ ...first, label: '站点文件', optional: false, alternative: second }];
  }
  if (fields.length === 1) fields[0].optional = false;
  return fields;
}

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
