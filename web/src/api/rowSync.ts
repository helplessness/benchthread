/** One cursor per mounted reader. Never persist chat payloads or share them across users. */
type Base = { url: string; cursor: string; rows: unknown[] };
export function rowReader(field: 'sessions' | 'messages') {
  let base: Base | undefined;
  let generation = 0;
  return async (url: string, signal?: AbortSignal) => {
    const call = ++generation;
    const prior = base?.url === url ? base : undefined;
    const request = async (cursor?: string) => {
      const response = await fetch(url, {
        signal,
        cache: 'no-store',
        headers: cursor ? { 'X-TCode-Row-Cursor': cursor } : {},
      });
      const data = response.ok ? await response.json() : null;
      return { response, data };
    };
    const result = await request(prior?.cursor || 'start');
    const { data } = result;
    if (call === generation) base = undefined;
    if (!data?.sync) return result;
    const { cursor, order, base: token } = data.sync;
    delete data.sync;
    const rows = data[field];
    if (!Array.isArray(rows) || typeof cursor !== 'string' || !cursor) return request();
    if (token !== undefined || order !== undefined) {
      if (!prior || token !== prior.cursor || !Array.isArray(order) || order.length > 4096) return request();
      let index = 0;
      const merged = [];
      for (const position of order) {
        if (position === null && index < rows.length) merged.push(rows[index++]);
        else if (Number.isInteger(position) && position >= 0 && position < prior.rows.length)
          merged.push(prior.rows[position]);
        else return request();
      }
      if (index !== rows.length) return request();
      data[field] = merged;
    }
    // Consumers may decorate rows or merge optimistic updates in place.
    if (call === generation && !signal?.aborted) base = { url, cursor, rows: structuredClone(data[field]) };
    return result;
  };
}
export type RowReader = ReturnType<typeof rowReader>;

// The foreground socket and its poller share only the mounted chat's base.
let mounted: { session: string; reader: RowReader } | undefined;
export function mountHistory(session: string, reader: RowReader) {
  mounted = { session, reader };
  return () => {
    if (mounted?.reader === reader) mounted = undefined;
  };
}
export function activeHistory(session: string) {
  return mounted?.session === session ? mounted.reader : undefined;
}
