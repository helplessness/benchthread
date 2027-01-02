// JSON is the entire interface of a custom visualization. No DOM nodes,
// session identifiers, credentials, host objects or callable functions cross it.
export type Interaction = {
  event: { type: 'init' | 'input' | 'click' | 'change'; id: string };
  values: Record<string, string | boolean>;
};
export type ControlChoice = { id: string; title: string; label: string };
export type ChoiceReader = () => Promise<ControlChoice[]>;
export type ViewUpdate = {
  text?: Record<string, string | number>;
  hidden?: Record<string, boolean>;
  attrs?: Record<string, Record<string, string | number>>;
  state?: Record<string, unknown>;
};

const id = /^[A-Za-z][A-Za-z0-9_-]{0,95}$/;
const numeric = /^(x|y|x1|x2|y1|y2|cx|cy|width|height|r|rx|ry|opacity|stroke-width)$/;
const color = /^(none|currentColor|#[a-f0-9]{3,8}|var\(--ui-(accent|text|muted|border|surface|bg)\))$/i;
const object = (x: unknown): x is Record<string, unknown> => !!x && typeof x === 'object' && !Array.isArray(x);
function attributeAllowed(key: string, value: unknown) {
  if (numeric.test(key)) return typeof value === 'number' && Number.isFinite(value) && Math.abs(value) <= 1e6;
  if (typeof value !== 'string' || value.length > 12000) return false;
  if (key === 'fill' || key === 'stroke') return color.test(value);
  if (key === 'aria-pressed' || key === 'aria-expanded') return /^(true|false)$/.test(value);
  if (key === 'points') return /^[\d.,eE+\s-]+$/.test(value);
  if (key === 'd') return /^[MmZzLlHhVvCcSsQqTtAa\d.,eE+\s-]+$/.test(value);
  return key === 'transform' && /^((translate|rotate|scale|matrix)\([\d.eE,+\s-]+\)\s*)+$/.test(value);
}

export function validChoices(value: unknown): value is ControlChoice[] {
  return Array.isArray(value) && value.length <= 30 &&
    value.every(c => object(c) && typeof c.id === 'string' && id.test(c.id)
      && typeof c.title === 'string' && c.title.length <= 100
      && typeof c.label === 'string' && c.label.length <= 200);
}

export function validInteraction(value: unknown): value is Interaction {
  if (!object(value) || !object(value.event) || !object(value.values)) return false;
  const event = value.event;
  return typeof event.type === 'string' && ['init','input','click','change'].includes(event.type)
    && typeof event.id === 'string' && (event.type === 'init' ? event.id === '' : id.test(event.id))
    && Object.keys(value.values).length <= 128 && Object.entries(value.values).every(([key,v]) =>
      id.test(key) && (typeof v === 'boolean' || (typeof v === 'string' && v.length <= 1024)));
}

export function parseViewUpdate(json: unknown): ViewUpdate {
  const bad = () => Error('invalid_visualization_update');
  if (typeof json !== 'string' || json.length > 65536) throw bad();
  const update: unknown = JSON.parse(json);
  if (!object(update)) throw bad();
  for (const [group, entries] of Object.entries(update)) {
    if (!object(entries) || Object.keys(entries).length > 256) throw bad();
    if (group === 'state') {
      if (JSON.stringify(entries).length > 16384) throw bad();
      continue;
    }
    if (group !== 'text' && group !== 'hidden' && group !== 'attrs') throw bad();
    for (const [key, value] of Object.entries(entries)) {
      if (!id.test(key)) throw bad();
      if (group === 'text' && !(typeof value === 'string' && value.length <= 4096 || typeof value === 'number' && Number.isFinite(value))) throw bad();
      if (group === 'hidden' && typeof value !== 'boolean') throw bad();
      if (group === 'attrs' && (!object(value) || !Object.entries(value).every(([k,v]) => attributeAllowed(k, v)))) throw bad();
    }
  }
  return update as ViewUpdate;
}
