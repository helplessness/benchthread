import { createEffect, createMemo, createSignal, For, Show, type JSX } from 'solid-js';
import { StudioGlyph } from './StudioGlyph';
import { preserveRows } from '../utils/preserveRows';

// Both workspace alerts and account receipts use the same bounded list.
// Only the visible page mounts; changing pages never acknowledges an item.
export default function NoticeList<T>(props: {
  label: string;
  items: T[];
  keyOf: (item: T) => string;
  searchText: (item: T) => string;
  children: (item: T) => JSX.Element;
  tools?: JSX.Element;
  empty?: string;
  searchPlaceholder?: string;
}) {
  const size = 5;
  const [query, setQuery] = createSignal('');
  const [requested, setRequested] = createSignal(1);
  let list!: HTMLDivElement;
  let search!: HTMLInputElement;
  const filtered = createMemo(() => {
    const term = query().trim().toLowerCase();
    return term ? props.items.filter(item => props.searchText(item).toLowerCase().includes(term)) : props.items;
  });
  const total = () => Math.max(1, Math.ceil(filtered().length / size));
  const page = () => Math.min(requested(), total());
  const rows = createMemo<T[]>(previous => {
    const start = (page() - 1) * size;
    return preserveRows(previous, filtered().slice(start, start + size), props.keyOf);
  }, []);
  const filter = (value: string) => { setQuery(value); setRequested(1); };
  createEffect(() => {
    const current = page();
    if (current !== requested()) setRequested(current);
    query();
    list.scrollTop = 0;
  });
  return <div class="notice-queue">
    <Show when={props.items.length > size || query()}>
      <label class="notice-filter">
        <StudioGlyph name="search" size={15}/>
        <input ref={search} name="notice-search" autocomplete="off" spellcheck={false}
          placeholder={props.searchPlaceholder || '搜索任务名称或编号…'} aria-label={'搜索' + props.label}
          value={query()} onInput={e => filter(e.currentTarget.value)} onKeyDown={e => {
            if (e.key === 'Escape' && !e.isComposing && query()) { e.preventDefault(); e.stopPropagation(); filter(''); }
          }}/>
        <Show when={query()}>
          <button type="button" aria-label="清除提醒搜索" onClick={() => { filter(''); search.focus(); }}><StudioGlyph name="close" size={14}/></button>
        </Show>
      </label>
    </Show>
    <div class="notice-rows" ref={list} role="list" aria-label={props.label}>
      <For each={rows()} fallback={<p class="notice-empty" role="status">{query() ? '没有匹配的提醒' : props.empty || '暂无提醒'}</p>}>
        {item => <div class="notice-row" role="listitem">{props.children(item)}</div>}
      </For>
    </div>
    <footer class="notice-footer">
      <span role="status" aria-atomic="true">{query() ? '搜索结果' : props.label} · {filtered().length} 条</span>
      <Show when={!query()}>{props.tools}</Show>
      <Show when={total() > 1}>
        <div class="notice-pages">
          <button type="button" disabled={page() <= 1} aria-label="上一页提醒" onClick={() => setRequested(page()-1)}><StudioGlyph name="next" size={15}/></button>
          <span aria-live="polite">{page()} / {total()}</span>
          <button type="button" disabled={page() >= total()} aria-label="下一页提醒" onClick={() => setRequested(page()+1)}><StudioGlyph name="next" size={15}/></button>
        </div>
      </Show>
    </footer>
  </div>;
}
