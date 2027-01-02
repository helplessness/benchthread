import { For, Show, createEffect, createMemo, createSignal, on, onMount, type JSX } from 'solid-js';
import { loadHighlightJs } from '../../utils/highlight';
import { languageFor, parseDiff, sideBySide, type DiffLine } from './diff';
import { Tool, Icon } from './ReviewIcons';
import './DiffViewer.css';

type Highlight = Awaited<ReturnType<typeof loadHighlightJs>>;
export default function DiffViewer(props: {
  path: string; diff: string; label: string; notice?: string; loading?: boolean;
  full?: boolean; onFull?: () => void; tools?: JSX.Element; split?: boolean;
  onSplit?: (value: boolean) => void;
}) {
  const [localSplit, setLocalSplit] = createSignal(false);
  const [highlighter, setHighlighter] = createSignal<Highlight>();
  const [compact, setCompact] = createSignal(false);
  const [collapsed, setCollapsed] = createSignal(new Set<number>());
  const [limit, setLimit] = createSignal(600);
  const split = () => props.split ?? localSplit();
  const parsed = createMemo(() => parseDiff(props.diff));
  const total = createMemo(() => parsed().hunks.reduce((sum, hunk) => sum + hunk.lines.length, 0));
  let scroller: HTMLDivElement | undefined;

  onMount(() => { void loadHighlightJs().then(api => setHighlighter(() => api)).catch(() => {}); });
  createEffect(on(() => props.diff, () => {
    setLimit(600); setCollapsed(new Set<number>());
    if (scroller) scroller.scrollTo(0, 0);
  }));
  const hunks = createMemo(() => {
    let remaining = limit();
    return parsed().hunks.flatMap((hunk, index) => {
      if (remaining <= 0) return [];
      const lines = hunk.lines.slice(0, remaining);
      remaining -= lines.length;
      return [{ index, heading: hunk.heading, lines }];
    });
  });
  const colorize = createMemo(() => {
    const hljs = highlighter(), language = languageFor(props.path);
    if (!hljs?.getLanguage(language)) return () => undefined;
    const cache = new Map<string, string>();
    return (text: string) => {
      if (!text || text.length > 1500) return;
      if (!cache.has(text)) {
        // highlight.js escapes the source. Never render a raw patch as HTML.
        try { cache.set(text, hljs.highlight(text, { language, ignoreIllegals: true }).value); }
        catch { return; }
      }
      return cache.get(text);
    };
  });
  function Cell(cell: { line?: DiffLine; side?: 'left' | 'right' }) {
    const mark = () => cell.line?.kind === 'add' ? '+' : cell.line?.kind === 'remove' ? '−' : '';
    const html = createMemo(() => cell.line && cell.line.kind !== 'note' && colorize()(cell.line.text));
    return <div class="cr-line" data-kind={cell.line?.kind ?? 'gap'}>
      <Show when={cell.side !== 'right'}><span class="cr-number" aria-hidden="true">{cell.line?.before}</span></Show>
      <Show when={cell.side !== 'left'}><span class="cr-number" aria-hidden="true">{cell.line?.after}</span></Show>
      <span class="cr-mark" aria-hidden="true">{mark()}</span>
      <Show when={html()} fallback={<code>{cell.line?.text}</code>}>{value => <code innerHTML={value()}/>}</Show>
    </div>;
  }
  return <div class="cr-diff">
    <div class="cr-diff-bar">
      <Tool name={split() ? 'split' : 'unified'} label={split() ? '上下对比' : '左右对比'} pressed={split()}
        onClick={() => props.onSplit ? props.onSplit(!split()) : setLocalSplit(!split())}/>
      <span class="cr-direction" title={props.label}>{props.label}</span>
      <Show when={props.onFull}>
        <Tool name={props.full ? 'fold' : 'unfold'} label={props.full ? '收起未修改代码' : '展开完整上下文'}
          pressed={props.full} disabled={props.loading} onClick={() => { setCompact(false); props.onFull?.(); }}/>
      </Show>
      <Tool name="range" label="只看改动行" pressed={compact()} onClick={() => setCompact(!compact())}/>
      {props.tools}
    </div>
    <div class="cr-scroll" ref={scroller} tabIndex={0} role="region" aria-label="代码差异" data-split={split()}>
      <Show when={props.loading}><p class="cr-diff-note" role="status">正在读取差异…</p></Show>
      <Show when={props.notice}><p class="cr-diff-note" role="status">{props.notice}</p></Show>
      <Show when={!props.loading && !props.notice && !parsed().hunks.length && !parsed().metadata.length}>
        <p class="cr-diff-note">没有可显示的文本差异。</p>
      </Show>
      <For each={parsed().metadata}>{line => <div class="cr-meta">{line}</div>}</For>
      <For each={hunks()}>{hunk =>
        <div class="cr-hunk">
          <button class="cr-hunk-title" aria-expanded={!collapsed().has(hunk.index)} onClick={() => {
            const next = new Set(collapsed());
            if (!next.delete(hunk.index)) next.add(hunk.index);
            setCollapsed(next);
          }}><Icon name={collapsed().has(hunk.index) ? 'next' : 'down'} size={14}/><span>{hunk.heading}</span></button>
          <Show when={!collapsed().has(hunk.index)}>
            <Show when={split()} fallback={<For each={compact() ? hunk.lines.filter(row => row.kind !== 'same') : hunk.lines}>
              {line => <Cell line={line}/>}
            </For>}>
              <For each={sideBySide(hunk.lines).filter(pair => !compact() || pair.left?.kind !== 'same')}>{pair => <div class="cr-pair">
                <Cell line={pair.left} side="left"/><Cell line={pair.right} side="right"/>
              </div>}</For>
            </Show>
          </Show>
        </div>
      }</For>
      <Show when={total() > limit()}>
        <button class="cr-load-more" onClick={() => setLimit(v => v + 600)}>继续显示差异 · 还有 {total() - limit()} 行</button>
      </Show>
    </div>
  </div>;
}
