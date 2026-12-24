/** Store opaque progress markers only. They cannot select an account, fetch a job or save a file. */
export async function marker(value: string) {
  const data = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(value));
  return [...new Uint8Array(data)].map(b => b.toString(16).padStart(2, '0')).join('');
}

type StorageLike = Pick<Storage, 'getItem' | 'setItem' | 'removeItem'>;
const path = (scope: string, slot: string) => 'tcode.tasks.v1.' + scope + '.' + slot;

export function taskHistory(storage: StorageLike) {
  function read(key: string): Record<string, unknown> {
    try {
      const obj = JSON.parse(storage.getItem(key) || '{}');
      if (obj && typeof obj === 'object' && !Array.isArray(obj)) return obj;
    } catch { /* Unavailable and malformed caches both require a fresh read. */ }
    return {};
  }
  function write(key: string, value: unknown) {
    try {
      const data = JSON.stringify(value);
      if (data === '{}') storage.removeItem(key);
      else if (data !== storage.getItem(key)) storage.setItem(key, data);
    } catch { /* The live account index remains usable without a persistent cache. */ }
  }
  return {
    running(scope: string) {
      return new Map(Object.entries(read(path(scope, 'active'))).filter((e): e is [string, number] =>
        /^[a-f0-9]{64}$/.test(e[0]) && typeof e[1] === 'number' && Number.isSafeInteger(e[1]) && e[1] >= 1));
    },
    remember(scope: string, active: Map<string, number>) {
      write(path(scope, 'active'), Object.fromEntries(active));
    },
    saved(scope: string) {
      const entries = new Map<string, Set<number>>();
      for (const [k, value] of Object.entries(read(path(scope, 'saved')))) {
        if (/^[a-f0-9]{64}$/.test(k) && Array.isArray(value))
          entries.set(k, new Set(value.filter(n => Number.isSafeInteger(n) && n >= 0 && n < 100000)));
      }
      return entries;
    },
    record(scope: string, delivery: string, member: number) {
      const entries = this.saved(scope);
      const previous = entries.get(delivery) || new Set<number>();
      entries.delete(delivery);
      entries.set(delivery, previous.add(member));
      write(path(scope, 'saved'), Object.fromEntries([...entries].slice(-1000).map(([key, files]) => [key, [...files]])));
    },
    clear(scope: string) {
      write(path(scope, 'active'), {});
      write(path(scope, 'saved'), {});
    },
  };
}
