import { createMemo, createSignal, For, Show } from 'solid-js';
import { sessionStore } from '../stores/session';
import type { ToolCall } from '../stores/session';
import { filePageLabel } from './FilePageBar';

type Entry = { path: string; kind: 'file' | 'directory'; artifact_id?: string; size?: number; importable?: boolean; browsable?: boolean };
export type ArtifactDirectoryPage = {
  service_id: string; service_name?: string; directory: string; entries: Entry[];
  offset?: number; next_offset: number | null; name_prefix?: string;
};
const PAGE_SIZE = 10;

// Old receipts may contain up to 100 entries. Keep them readable offline, but
// never put the entire receipt into the DOM.
export function directoryWindow(page: ArtifactDirectoryPage, position: number) {
  const start = page.offset ?? 0;
  const entries = page.entries.slice(position, position + PAGE_SIZE);
  const first = start + position;
  const last = first + entries.length;
  return {
    entries, first, last,
    previous: first ? Math.max(0, first - PAGE_SIZE) : null,
    next: position + entries.length < page.entries.length ? last : page.next_offset,
  };
}

// Request one overlapping entry when moving between offset-based pages. Check
// its identity before displaying the new page: uploads can move the boundary
// and different uploads can legitimately have the very same name.
export function directoryStep(view: ReturnType<typeof directoryWindow>, target: number) {
  const back = target < view.first;
  const anchor = back ? view.entries[0] : view.entries[view.entries.length - 1];
  const extra = anchor ? 1 : 0;
  return {
    back, anchor, offset: back ? target : target - extra,
    limit: (back ? view.first - target : PAGE_SIZE) + extra,
  };
}

export function adjacentDirectoryPage(page: ArtifactDirectoryPage, step: ReturnType<typeof directoryStep>) {
  const { anchor, back, offset, limit } = step;
  if (!anchor) return { ...page, offset };
  const edge = page.entries[back ? limit - 1 : 0];
  if (!edge || edge.kind !== anchor.kind || edge.path !== anchor.path ||
      edge.artifact_id !== anchor.artifact_id || page.entries.length < 2) return;
  return {
    ...page, offset: back ? offset : offset + 1,
    entries: back ? page.entries.slice(0, -1) : page.entries.slice(1),
    next_offset: back ? offset + limit - 1 : page.next_offset,
  };
}

function sameNameLabel(entries: Entry[], entry: Entry) {
  const matches = entries.filter(other => other.kind === entry.kind && other.path === entry.path);
  return matches.length > 1 ? `同名文件 ${matches.indexOf(entry) + 1}/${matches.length}` : '';
}

export function parseDirectoryPage(output: string): ArtifactDirectoryPage | undefined {
  try {
    const data = JSON.parse(output);
    if (!data || typeof data.service_id !== 'string' || !data.service_id || typeof data.directory !== 'string'
      || (data.service_name !== undefined && typeof data.service_name !== 'string')
      || (data.offset !== undefined && (!Number.isSafeInteger(data.offset) || data.offset < 0))
      || (data.name_prefix !== undefined && typeof data.name_prefix !== 'string')
      || !Array.isArray(data.entries) || data.entries.length > 100
      || (data.next_offset !== null && (!Number.isSafeInteger(data.next_offset) || data.next_offset <= (data.offset ?? 0)))) return;
    if (!data.entries.every((entry: Entry) => entry && typeof entry.path === 'string'
      && (entry.kind === 'file' || entry.kind === 'directory'))) return;
    return data;
  } catch { return; }
}

export function directoryFromTool(tool: ToolCall): ArtifactDirectoryPage | undefined {
  if (tool.tool_name !== 'artifact_browse' || tool.error || !tool.output) return;
  const page = parseDirectoryPage(tool.output);
  const offset = tool.arguments?.offset;
  if (page && page.offset === undefined && typeof offset === 'number' && Number.isSafeInteger(offset) && offset > 0)
    page.offset = offset;
  return page;
}

export function withoutDirectoryEcho(text: string, pages: ArtifactDirectoryPage[]) {
  if (!pages.length) return text;
  const start = text.indexOf('{'), end = text.lastIndexOf('}');
  if (start < 0 || end < start) return text;
  const echoed = parseDirectoryPage(text.slice(start, end + 1));
  if (!echoed || !pages.some(page => page.service_id === echoed.service_id && page.directory === echoed.directory
    && page.entries.length === echoed.entries.length
    && page.entries.every((entry, index) => entry.path === echoed.entries[index].path && entry.kind === echoed.entries[index].kind))) return text;
  return [text.slice(0, start).replace(/```(?:json)?\s*$/i, '').trim(), text.slice(end + 1).replace(/^\s*```/, '').trim()]
    .filter(Boolean).join('\n\n');
}

const button = 'cursor-pointer rounded-md px-2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--tcode-primary)] enabled:hover:bg-[var(--tcode-surface-hover,var(--tcode-surface-muted))] disabled:cursor-default disabled:opacity-50';
const fileName = (path: string) => path.slice(path.lastIndexOf('/') + 1) || path;
const formatSize = (size: number) => size < 1024 ? `${size} B` : size < 1024 ** 2 ? `${(size / 1024).toFixed(1)} KB` : `${(size / 1024 ** 2).toFixed(1)} MB`;

const iconPaths = {
  server: 'M4 4h16v6H4zM4 14h16v6H4zM8 7h.01M8 17h.01',
  directory: 'M3 6a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z',
  file: 'M6 3h8l4 4v14H6zM14 3v5h4M9 13h6M9 17h4',
  download: 'M12 3v12m-4-4 4 4 4-4M5 16v4h14v-4',
  chevron: 'm9 6 6 6-6 6',
};

function FileIcon(props: { kind: keyof typeof iconPaths }) {
  return <svg aria-hidden="true" width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor"
    stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" class="shrink-0"><path d={iconPaths[props.kind]} /></svg>;
}

type DirectoryReceipt = { page: ArtifactDirectoryPage; sessionId: string; receiptId?: string };

// ChatView reparses receipts when new messages arrive. Preserve the open page
// for the same receipt, but never reuse a directory view across sessions or files.
export function sameDirectoryReceipt(a: DirectoryReceipt | undefined, b: DirectoryReceipt) {
  return a?.sessionId === b.sessionId && a.receiptId === b.receiptId
    && (a.page === b.page || JSON.stringify(a.page) === JSON.stringify(b.page));
}

function directoryState(page: ArtifactDirectoryPage) {
  return {
    current: createSignal<ArtifactDirectoryPage>(),
    open: createSignal(Boolean(page.directory) && page.entries.length <= 4 && page.next_offset === null),
    position: createSignal(0), query: createSignal(page.name_prefix || ''),
    busy: createSignal(''), error: createSignal(''), downloaded: createSignal(''),
  };
}

// A tool receipt can move from the live process to the final answer. Keep the
// user's last few interacted-with cards in the owning chat, never in storage.
export function createDirectoryViews() {
  const saved = new Map<string, { receipt: DirectoryReceipt; state: ReturnType<typeof directoryState> }>();
  return (receipt: DirectoryReceipt) => {
    const key = receipt.receiptId;
    const cached = key ? saved.get(key) : undefined;
    const reuse = cached && sameDirectoryReceipt(cached.receipt, receipt);
    if (key && cached && !reuse) saved.delete(key);
    const state = reuse ? cached.state : directoryState(receipt.page);
    return { ...state, remember() {
      if (!key) return;
      saved.delete(key);
      saved.set(key, { receipt, state });
      if (saved.size > 12) saved.delete(saved.keys().next().value!);
    }};
  };
}

type DirectoryProps = DirectoryReceipt & { views?: ReturnType<typeof createDirectoryViews>; isCurrent?: () => boolean };

export default function ArtifactDirectoryCard(props: DirectoryProps) {
  const receipt = createMemo(() => ({ sessionId: props.sessionId, page: props.page, receiptId: props.receiptId }),
    undefined, { equals: sameDirectoryReceipt });
  return <Show when={receipt()} keyed>{source => <DirectoryView {...source} views={props.views} isCurrent={props.isCurrent} />}</Show>;
}

function DirectoryView(props: DirectoryProps) {
  const {
    current: [current, setCurrent], open: [open, setOpen], position: [position, setPosition],
    query: [query, setQuery], busy: [busy, setBusy], error: [error, setError],
    downloaded: [downloaded, setDownloaded], remember,
  } = (props.views || createDirectoryViews())({
    sessionId: props.sessionId, page: props.page, receiptId: props.receiptId,
  });
  const page = () => current() || props.page;
  const view = createMemo(() => directoryWindow(page(), position()));
  let list: HTMLUListElement | undefined;
  let breadcrumb: HTMLElement | undefined;
  const crumbs = createMemo(() => page().directory ? page().directory.split('/') : []);
  const currentChat = () => props.isCurrent ? props.isCurrent() : props.sessionId === sessionStore.currentSessionId();
  const enabled = () => Boolean(props.sessionId) && currentChat() && !busy();

  async function action(kind: 'browse' | 'import', args: Record<string, string | number>,
                        step?: ReturnType<typeof directoryStep>) {
    if (!enabled()) return;
    remember();
    const before = page(), sessionId = props.sessionId;
    setBusy(kind); setError(''); setDownloaded('');
    try {
      const response = await fetch(`/api/artifact-services/chat/${kind}`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...args, service_id: before.service_id, session_id: sessionId }),
      });
      const text = await response.text();
      if (sessionId !== props.sessionId || !currentChat() || page() !== before) return;
      if (!response.ok) {
        let detail: unknown;
        try { detail = JSON.parse(text).detail; } catch { /* no structured error */ }
        throw new Error(typeof detail === 'string' ? detail : '文件服务操作失败，请重试');
      }
      if (kind === 'import') {
        const path = JSON.parse(text).path;
        if (typeof path !== 'string' || !path) throw new Error('服务器未返回下载路径');
        setDownloaded(path);
      } else {
        const next = parseDirectoryPage(text);
        if (!next || next.service_id !== before.service_id || next.directory !== args.directory ||
            next.entries.length > Number(args.limit) || (next.offset ?? args.offset) !== args.offset ||
            (next.name_prefix || '') !== (args.name_prefix || '')) throw new Error('文件服务未返回所请求的目录页');
        const target = step ? adjacentDirectoryPage(next, step) : { ...next, offset: Number(args.offset) };
        if (!target) throw new Error('目录内容已变化，请刷新后继续翻页。');
        setPosition(0);
        setCurrent(target);
        setQuery(target.name_prefix || '');
        if (list) list.scrollTop = 0;
        if (before.directory !== next.directory) breadcrumb?.focus();
      }
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : '文件服务操作失败，请重试');
    } finally { setBusy(''); }
  }

  const browse = (directory: string, offset = 0, prefix = '', step?: ReturnType<typeof directoryStep>) =>
    action('browse', { directory, offset, limit: step?.limit ?? PAGE_SIZE, ...(prefix ? {name_prefix: prefix} : {}) }, step);
  const toggle = () => {
    remember();
    setOpen(v => !v);
    // Only the user's first explicit expansion reads a fresh page. A remount,
    // chat update or re-opening a filtered page must never trigger a reset.
    if (open() && !current() && !position() && (page().next_offset !== null || page().offset)) {
      void browse(page().directory, page().offset, page().name_prefix);
    }
  };
  const turnPage = (offset: number | null) => {
    if (offset === null || !enabled()) return;
    remember();
    const start = page().offset ?? 0;
    if (offset >= start && offset < start + page().entries.length) {
      setPosition(offset - start);
      setError(''); setDownloaded('');
      if (list) list.scrollTop = 0;
      return;
    }
    const step = directoryStep(view(), offset);
    void browse(page().directory, step.offset, page().name_prefix, step);
  };
  return <section aria-label="远端文件目录" aria-busy={Boolean(busy())} class="mt-2 min-w-0 rounded-xl border border-[var(--tcode-border)] bg-[var(--tcode-surface)] text-sm text-[var(--tcode-text)]">
    <button type="button" aria-expanded={open()} onClick={toggle}
      class={`${button} flex w-full min-w-0 items-center gap-2.5 rounded-xl py-2.5 text-left`}>
      <span class="shrink-0 text-[var(--tcode-primary)]"><FileIcon kind="directory" /></span>
      <span class="min-w-0 flex-1">
        <span class="block truncate font-medium" title={page().directory || '根目录'}>{page().directory || '根目录'}</span>
        <span class="block truncate text-xs text-[var(--tcode-text-muted)]">{page().service_name || '远端文件服务'}
          {page().name_prefix ? ` · 名称以「${page().name_prefix}」开头` : ''}
        </span>
      </span>
      <span class="shrink-0 text-xs tabular-nums text-[var(--tcode-text-muted)]">
        {page().entries.length > PAGE_SIZE ? `每页 ${PAGE_SIZE} 项` : page().offset
          ? `从第 ${page().offset! + 1} 项起` : `已返回 ${page().entries.length} 项`}{view().next !== null ? ' · 还有更多' : ''}
      </span>
      <span class="shrink-0 text-xs font-medium text-[var(--tcode-primary)]">{open() ? '收起' : '展开'}</span>
    </button>
    <Show when={open()}>
    <header class="border-y border-[var(--tcode-border)] px-3 py-2">
      <nav ref={breadcrumb} tabindex={-1} aria-label="远端文件路径" class="flex flex-wrap items-center gap-x-1 rounded-md text-xs text-[var(--tcode-text-muted)] focus-visible:outline focus-visible:outline-2 focus-visible:outline-[var(--tcode-primary)] [overflow-wrap:anywhere]">
        <Show when={crumbs().length} fallback={<span class="px-2 py-2 font-medium text-[var(--tcode-text)]" aria-current="location">根目录</span>}>
          <button type="button" class={`${button} min-h-8`} disabled={!enabled()} onClick={() => void browse('')}>根目录</button>
          <For each={crumbs()}>{(crumb, i) => <><span aria-hidden="true">/</span><Show when={i() < crumbs().length - 1} fallback={<span class="px-2 py-1 font-medium text-[var(--tcode-text)]" aria-current="location">{crumb}</span>}>
            <button type="button" class={`${button} min-h-8 max-w-full text-left`} disabled={!enabled()} onClick={() => void browse(crumbs().slice(0, i() + 1).join('/'))}>{crumb}</button>
          </Show></>}</For>
        </Show>
      </nav>
      <form class="flex min-w-0 items-center gap-1" onSubmit={event => {
        event.preventDefault();
        void browse(page().directory, 0, query());
      }}>
        <input type="search" aria-label="按名称前缀查找" placeholder="输入文件或目录名称的开头" maxLength={255}
          class="min-w-0 flex-1 rounded-md border border-[var(--tcode-border)] bg-[var(--tcode-surface)] px-2 py-1.5 text-xs"
          value={query()} onInput={event => { remember(); setQuery(event.currentTarget.value); }} disabled={!enabled()} />
        <button type="submit" class={`${button} min-h-8 text-xs text-[var(--tcode-primary)]`} disabled={!enabled()}>查找</button>
        <Show when={page().name_prefix}><button type="button" class={`${button} min-h-8 text-xs`} disabled={!enabled()}
          onClick={() => void browse(page().directory)}>清除筛选</button></Show>
      </form>
    </header>
    <Show when={view().entries.length} fallback={<p class="px-4 py-4 text-xs text-[var(--tcode-text-muted)]">
      {page().offset ? '本页没有更多条目。' : page().name_prefix ? '当前目录没有名称匹配的条目。' : '该目录没有文件或子目录。'}
    </p>}>
      <ul ref={list} class="tcode-scrollbar max-h-[min(44vh,24rem)] divide-y divide-[var(--tcode-border)] overflow-y-auto overscroll-contain px-2">
        <For each={view().entries}>{entry => {
          const version = () => sameNameLabel(view().entries, entry);
          return <li class="min-w-0 py-0.5">
          <Show when={entry.kind === 'directory' && entry.browsable !== false} fallback={
            <div class="flex min-h-11 flex-wrap items-center gap-x-3 gap-y-1 px-2">
              <div class="flex min-w-0 flex-[1_1_10rem] items-center gap-2.5 font-medium [overflow-wrap:anywhere]">
                <span class="shrink-0 text-[var(--tcode-text-muted)]"><FileIcon kind={entry.kind} /></span>
                <span class="sr-only">{entry.kind === 'directory' ? '目录：' : '文件：'}</span>{fileName(entry.path)}
              </div>
              <Show when={version()}>{label => <small class="text-[var(--tcode-text-muted)]">{label()}</small>}</Show>
              <Show when={entry.kind === 'file' && typeof entry.size === 'number'}><span class="text-xs tabular-nums text-[var(--tcode-text-muted)]">{formatSize(entry.size!)}</span></Show>
              <Show when={entry.kind === 'file' && entry.importable !== false && entry.artifact_id}>
                <button type="button" class={`${button} flex min-h-9 items-center gap-1.5 whitespace-nowrap text-xs font-medium text-[var(--tcode-primary)]`} disabled={!enabled()} aria-label={`下载 ${fileName(entry.path)} 到工作区${version() ? '（' + version() + '）' : ''}`} onClick={() => void action('import', { path: entry.path, artifact_id: entry.artifact_id! })}><FileIcon kind="download" />下载到工作区</button>
              </Show>
              <Show when={entry.importable === false || entry.browsable === false}><small class="text-xs text-[var(--tcode-text-muted)]">旧文件名，不支持按路径操作</small></Show>
            </div>
          }>
            <button type="button" class={`${button} flex min-h-11 w-full min-w-0 items-center gap-2.5 py-1 text-left font-medium`} disabled={!enabled()} onClick={() => void browse(entry.path)} aria-label={`打开目录 ${fileName(entry.path)}`}>
              <span class="shrink-0 text-[var(--tcode-accent)]"><FileIcon kind="directory" /></span>
              <span class="min-w-0 flex-1 [overflow-wrap:anywhere]">{fileName(entry.path)}</span>
              <span class="shrink-0 text-[var(--tcode-text-muted)]"><FileIcon kind="chevron" /></span>
            </button>
          </Show>
        </li>}}</For>
      </ul>
    </Show>
    <Show when={view().previous !== null || view().next !== null || busy() || error() || downloaded()}>
      <footer class="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 border-t border-[var(--tcode-border)] px-3 py-2 text-xs">
        <Show when={busy()}><div role="status" class="text-[var(--tcode-text-muted)]">{busy() === 'browse' ? '正在读取目录…' : '正在下载到工作区…'}</div></Show>
        <Show when={error()}>
          <div role="alert" class="text-[var(--tcode-danger)]">{error()}</div>
          <button type="button" class={`${button} min-h-8 text-[var(--tcode-primary)]`} disabled={!enabled()}
            onClick={() => void browse(page().directory, 0, page().name_prefix)}>刷新到首页</button>
        </Show>
        <Show when={downloaded()}><div role="status" class="min-w-0 text-[var(--tcode-success)] [overflow-wrap:anywhere]">已下载到 {downloaded()}</div></Show>
        <Show when={view().previous !== null || view().next !== null}>
          <div class="flex w-full items-center justify-between gap-1">
            <button type="button" class={`${button} min-h-8 text-[var(--tcode-primary)]`} disabled={!enabled() || view().previous === null} onClick={() => turnPage(view().previous)}>上一页</button>
            <span role="status" class="tabular-nums text-[var(--tcode-text-muted)]">{filePageLabel(view().first, view().entries.length)}</span>
            <button type="button" class={`${button} min-h-8 text-[var(--tcode-primary)]`} disabled={!enabled() || view().next === null} onClick={() => turnPage(view().next)}>下一页</button>
          </div>
        </Show>
      </footer>
    </Show>
    </Show>
  </section>;
}
