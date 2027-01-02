import { Show } from 'solid-js';

// Same window as the station's personal-file list.
export const FILE_PAGE_SIZE = 50;

export function filePageLabel(offset: number, count: number, compact = false) {
  if (!count) return '无结果';
  if (count === 1) return `第 ${offset + 1} 项`;
  const range = `${offset + 1}–${offset + count}`;
  return compact ? range : `第 ${range} 项`;
}

export function directoryParams(path: string, offset: number, prefix: string) {
  const params = new URLSearchParams({ path, offset: String(offset), limit: String(FILE_PAGE_SIZE) });
  if (prefix) params.set('name_prefix', prefix);
  return params;
}

export function filePage<T extends { name: string }>(items: T[], offset = 0, prefix = '', next?: number | null) {
  // A missing cursor identifies job manifests and older, unpaged servers.
  if (next === undefined) {
    const matches = prefix ? items.filter(item => item.name.toLowerCase().startsWith(prefix.toLowerCase())) : items;
    const end = offset + FILE_PAGE_SIZE;
    return { items: matches.slice(offset, end), offset, prefix, next: matches.length > end ? end : null };
  }
  return { items: items.slice(0, FILE_PAGE_SIZE), offset, prefix, next };
}

// Previews, approvals and saves use the original manifest member number.
export function manifestPage<T>(files: T[], offset: number) {
  const end = offset + FILE_PAGE_SIZE;
  const items = files.slice(offset, end).map((file, i) => ({ file, member: offset + i }));
  return { items, offset, next: files.length > end ? end : null };
}

export default function FilePageBar(props: {
  label: string; offset: number; next: number | null; count: number; busy: boolean;
  prefix?: string; change: (offset: number, prefix: string) => void;
}) {
  return <Show when={props.offset > 0 || props.next !== null || !!props.prefix}>
    <div class="sticky top-0 z-10 space-y-1 border-b border-[var(--tcode-border)] bg-[var(--tcode-surface)] p-2 text-xs">
      <Show when={props.prefix !== undefined}>
        <form class="flex items-center gap-1" onSubmit={event => {
          event.preventDefault();
          if (!props.busy) props.change(0, String(new FormData(event.currentTarget).get('prefix') || ''));
        }}>
          <input type="search" name="prefix" value={props.prefix} maxLength={255}
            class="min-w-0 flex-1 rounded border border-[var(--tcode-border)] bg-[var(--tcode-surface)] px-2 py-1.5"
            placeholder="名称开头" aria-label="筛选当前文件夹的名称前缀" disabled={props.busy} />
          <button type="submit" class="min-h-8 px-1 text-[var(--tcode-primary)]" disabled={props.busy}>查找</button>
          <Show when={props.prefix}><button type="button" class="min-h-8 px-1" disabled={props.busy}
            onClick={() => props.change(0, '')}>清除</button></Show>
        </form>
      </Show>
      <Show when={props.next !== null || props.offset > 0}>
        <nav aria-label={props.label} class="flex items-center justify-between gap-1 tabular-nums">
          <button type="button" disabled={props.busy || !props.offset} class="min-h-8 disabled:opacity-40"
            onClick={() => props.change(Math.max(0, props.offset - FILE_PAGE_SIZE), props.prefix || '')}>上一页</button>
          <span role="status">{filePageLabel(props.offset, props.count, true)}</span>
          <button type="button" disabled={props.busy || props.next === null} class="min-h-8 disabled:opacity-40"
            onClick={() => props.next !== null && props.change(props.next, props.prefix || '')}>下一页</button>
        </nav>
      </Show>
    </div>
  </Show>;
}
