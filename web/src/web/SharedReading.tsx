import { For, Show, createEffect, createSignal, onCleanup, onMount } from 'solid-js';

type Source = { source_id: string; owner: { name: string; email: string }; workspace_id: string };
type Page = { page_id: string; title: string; content?: string };
type Catalog = { sources: Source[]; version: string };

// Shared pages stay out of the plugin, composer, attachment and search caches.
// Treat the body as text. Never resolve links, embeds or references as the viewer.
export default function SharedReading() {
  const [active, setActive] = createSignal(false);
  const [visible, setVisible] = createSignal(!document.hidden);
  const [sources, setSources] = createSignal<Source[]>([]);
  const [source, setSource] = createSignal('');
  const [offset, setOffset] = createSignal(0);
  const [pages, setPages] = createSignal<Page[]>([]);
  const [total, setTotal] = createSignal(0);
  const [selected, setSelected] = createSignal('');
  const [page, setPage] = createSignal<Page>();
  const [error, setError] = createSignal(false);
  const limit = 20;

  onMount(() => {
    const check = () => setVisible(!document.hidden && navigator.onLine);
    for (const event of ['visibilitychange', 'online', 'offline']) window.addEventListener(event, check, true);
    onCleanup(() => {
      for (const event of ['visibilitychange', 'online', 'offline']) window.removeEventListener(event, check, true);
    });
  });
  createEffect(() => {
    if (!active() || !visible()) return;
    const group = new AbortController();
    let retry: ReturnType<typeof setTimeout>;
    const reset = () => { setPage(undefined); setSources([]); setPages([]); setTotal(0); };
    onCleanup(() => { group.abort(); clearTimeout(retry); reset(); });
    if (error()) {
      retry = setTimeout(() => setError(false), 3000);
      return;
    }
    const chosen = source(), key = selected(), start = offset();
    async function load<T>(path: string): Promise<T> {
      const res = await fetch('/api/paper-wiki/' + path, {
        signal: AbortSignal.any([group.signal, AbortSignal.timeout(14000)]),
      });
      if (!res.ok) throw Error();
      const data = await res.json();
      group.signal.throwIfAborted();
      return data;
    }
    async function watch() {
      let version = '';
      while (!group.signal.aborted) {
        const catalog = await load<Catalog>('shared-sources?since=' + encodeURIComponent(version));
        if (version && version !== catalog.version) reset();
        version = catalog.version;
        setSources(catalog.sources);
        if (!chosen) continue;
        if (!catalog.sources.some(s => s.source_id === chosen)) {
          setSource('');
          return;
        }
        const scope = '?source_id=' + encodeURIComponent(chosen);
        const list = await load<{pages: Page[]; total: number}>('pages' + scope + '&offset=' + start + '&limit=' + limit);
        setPages(list.pages);
        setTotal(list.total);
        if (key && list.pages.some(p => p.page_id === key)) {
          setPage(await load<Page>('pages/' + encodeURIComponent(key) + scope));
        } else if (key) setSelected('');
      }
    }
    void watch().catch(() => { if (!group.signal.aborted) setError(true); });
  });

  return <details class="site-block" onToggle={event => {
    setActive(event.currentTarget.open); setSource(''); setSelected(''); setOffset(0);
  }}>
    <summary>分享给我的 Wiki</summary>
    <small>只能在这里阅读。图片、附件和对话引用均未开放。</small>
    <Show when={visible() && !error()} fallback={<p role="status">暂时无法核对分享授权，恢复后会重新检查。</p>}>
      <select aria-label="共享来源" value={source()} onChange={event => {
        setSource(event.currentTarget.value); setSelected(''); setOffset(0);
      }}>
        <option value="">{sources().length ? '选择共享来源' : '暂无可读的分享'}</option>
        <For each={sources()}>{item => <option value={item.source_id} selected={source() === item.source_id}>
          {item.owner.name || item.owner.email} · {item.workspace_id}
        </option>}</For>
      </select>
      <For each={pages()}>{item => <button onClick={() => setSelected(item.page_id)}>{item.title}</button>}</For>
      <Show when={total() > limit || offset()}>
        <div class="site-row">
          <button disabled={!offset()} onClick={() => { setSelected(''); setOffset(offset()-limit); }}>上一页</button>
          <span>共 {total()} 页</span>
          <button disabled={offset()+limit >= total()} onClick={() => { setSelected(''); setOffset(offset()+limit); }}>下一页</button>
        </div>
      </Show>
      <Show when={page()}>{current => <article class="site-reading">
        <h3>{current().title}</h3><div style={{'white-space': 'pre-wrap'}}>{current().content}</div>
      </article>}</Show>
    </Show>
  </details>;
}
