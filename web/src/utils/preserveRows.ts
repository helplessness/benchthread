/** Keep <For> items mounted between polls of the same JSON endpoint. */
export function preserveRows<T extends { id: string }>(previous: T[], incoming: T[]): T[];
export function preserveRows<T>(previous: T[], incoming: T[], key: (item: T) => string): T[];
export function preserveRows<T>(previous: T[], incoming: T[], key?: (item: T) => string): T[] {
  const id = key ?? ((item: T) => (item as { id: string }).id);
  if (!previous.length) return incoming;
  const byId = new Map(previous.map(item => [id(item), item]));
  const entries = incoming.map(item => {
    const known = byId.get(id(item));
    return known && (known === item || JSON.stringify(known) === JSON.stringify(item)) ? known : item;
  });
  return entries.length === previous.length && entries.every((item,i) => previous[i] === item) ? previous : entries;
}
