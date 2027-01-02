import { createContext, createSignal, ErrorBoundary, onCleanup, onMount, Show, Suspense, useContext, type JSX } from 'solid-js';
import { StudioGlyph } from './StudioGlyph';
import { useClientPlatform } from '../clientPlatform';
import { saveDownload } from '../utils/saveGif';
import './SmartResult.css';

const types = {
  page: ['layout', '交互页面'],
  comparison: ['table', '候选比较'],
  diagram: ['layers', '交互图解'],
} as const;

const Viewer = createContext<{
  open: () => boolean;
  close: () => void;
  toChat: () => void;
}>();
export const useSmartViewer = () => useContext(Viewer);

const Inline = createContext<() => boolean>();
export const useInlineResult = () => useContext(Inline);

type ResultProps = {
  kind: keyof typeof types;
  inline?: boolean;
  variant?: string;
  title: string;
  count?: number;
  children: JSX.Element;
};

// Start loading near the viewport, then keep the same component mounted.
// Moving an iframe into a dialog would reset its local controls.
function InlineResult(props: ResultProps) {
  let root!: HTMLDivElement;
  const [visited, setVisited] = createSignal(false);
  const [near, setNear] = createSignal(true);
  onMount(() => {
    if (typeof IntersectionObserver === 'undefined') { setVisited(true); return; }
    const observer = new IntersectionObserver(entries => {
      const visible = entries[entries.length - 1].isIntersecting;
      setNear(visible);
      if (visible) setVisited(true);
    }, { rootMargin: '400px' });
    observer.observe(root);
    onCleanup(() => observer.disconnect());
  });
  const loading = () => <div class="inline-visualization-loading" role="status">正在加载 · {props.title}</div>;
  return <div ref={root} data-inline-visualization={props.variant || props.kind}>
    <Show when={visited()} fallback={loading()}>
      <Inline.Provider value={near}>
        <ErrorBoundary fallback={(_, reset) => <div role="alert">暂时无法展示{props.title}。<button type="button" onClick={reset}>重试</button></div>}>
          <Suspense fallback={loading()}>{props.children}</Suspense>
        </ErrorBoundary>
      </Inline.Provider>
    </Show>
  </div>;
}

export function createResultView() {
  const near = useInlineResult();
  const [enlarged, setEnlarged] = createSignal(false);
  const [collapsed, setCollapsed] = createSignal(false);
  let root!: HTMLElement;
  let slot: HTMLElement | null;
  const ref = (element: HTMLElement) => {
    root = element;
    const unpin = () => { slot?.style.removeProperty('min-height'); slot = null; };
    const changed = (event: Event) => {
      if (event.target !== root) return;
      const open = root.matches(':popover-open');
      setEnlarged(open);
      if (!open) { root.removeAttribute('popover'); unpin(); }
    };
    root.addEventListener('toggle', changed);
    onCleanup(() => { root.removeEventListener('toggle', changed); unpin(); });
  };
  const exit = () => { if (enlarged()) root.hidePopover(); };
  const enlarge = () => {
    if (enlarged()) return exit();
    setCollapsed(false);
    // A top-layer popover leaves normal flow. Hold its space so opening the
    // last reply cannot clamp the timeline's scroll position to a new bottom.
    slot = root.closest<HTMLElement>('[data-inline-visualization]');
    if (slot) slot.style.minHeight = slot.getBoundingClientRect().height + 'px';
    root.setAttribute('popover', 'auto');
    root.showPopover();
    root.scrollTop = 0;
    setEnlarged(true);
  };
  const active = () => !collapsed() && (!near || near() || enlarged());
  return { ref, inline: !!near, enlarged, enlarge, exit, collapsed, setCollapsed, active };
}

export function ResultButtons(props: { view: ReturnType<typeof createResultView>; contentId: string; label: string }) {
  const action = () => props.view.enlarged() ? '退出放大' : '放大查看';
  const fold = () => (props.view.collapsed() ? '展开' : '收起') + props.label;
  return <>
    <button type="button" aria-pressed={props.view.enlarged()} onClick={props.view.enlarge} aria-label={action()} title={action()}>
      <StudioGlyph name={props.view.enlarged() ? 'close' : 'expand'}/>
    </button>
    <Show when={!props.view.enlarged()}>
      <button type="button" aria-expanded={!props.view.collapsed()} aria-controls={props.contentId}
        aria-label={fold()} title={fold()} onClick={() => props.view.setCollapsed(v => !v)}>
        <StudioGlyph name={props.view.collapsed() ? 'next' : 'down'}/>
      </button>
    </Show>
  </>;
}

// Export only the selected view's data. Never save active HTML or run a script.
export function ResultExport(props: { title: string; data: unknown }) {
  const { onDownloadResult } = useClientPlatform();
  const [busy, setBusy] = createSignal(false);
  const [error, setError] = createSignal(false);
  const download = async () => {
    setBusy(true); setError(false);
    try {
      const file = new Blob([JSON.stringify(props.data, null, 2)], { type: 'application/json' });
      await saveDownload(file, props.title, 'json', onDownloadResult);
    } catch { setError(true); }
    finally { setBusy(false); }
  };
  return <button type="button" disabled={busy()} onClick={download}>
    {error() ? '保存失败，重试导出' : '导出 JSON'}
  </button>;
}

export default function SmartResult(props: ResultProps) {
  return <Show when={props.inline} fallback={<CompactResult {...props}/>}>
    <InlineResult {...props}/>
  </Show>;
}

function CompactResult(props: ResultProps) {
  const [visited, setVisited] = createSignal(false);
  const [open, setOpen] = createSignal(false);
  let dialog!: HTMLDialogElement;
  let opener!: HTMLButtonElement;
  let backdrop = false;
  const title = () => props.title.trim() || types[props.kind][1];
  const show = () => {
    setVisited(true);
    setOpen(true);
    dialog.showModal();
  };
  const close = () => {
    if (!dialog?.open) return;
    dialog.close();
    setOpen(false);
    opener.focus({ preventScroll: true });
  };
  const toChat = () => {
    if (!dialog?.open) return;
    close();
    window.dispatchEvent(new CustomEvent('tcode-focus-composer'));
  };
  const outside = (e: MouseEvent) => {
    if (e.target !== dialog) return false;
    const rect = dialog.getBoundingClientRect();
    return e.clientX < rect.left || e.clientX > rect.right || e.clientY < rect.top || e.clientY > rect.bottom;
  };
  return <div class="smart-result" data-kind={props.kind}>
    <button ref={opener} type="button" class="smart-result-open" aria-haspopup="dialog" title={title()} onClick={show}>
      <StudioGlyph name={types[props.kind][0]} size={18}/>
      <span class="smart-result-title">{title()}</span>
      <span class="smart-result-meta">
        <Show when={title() !== types[props.kind][1]}>{types[props.kind][1]}</Show>
        <Show when={(props.count || 0) > 1}> · {props.count} 份</Show>
      </span>
      <StudioGlyph name="next" size={15}/>
    </button>
    <Show when={visited()}>
      <dialog ref={dialog} class="smart-result-viewer" aria-label={title()}
        onCancel={e => { e.preventDefault(); close(); }}
        onPointerDown={e => { backdrop = outside(e); }}
        onClick={e => { if (backdrop && outside(e)) close(); backdrop = false; }}>
        <Viewer.Provider value={{ open, close, toChat }}>
          <Suspense fallback={<div class="smart-result-loading"><span role="status">正在打开{types[props.kind][1]}…</span><button type="button" onClick={close}>返回对话</button></div>}>
            {props.children}
          </Suspense>
        </Viewer.Provider>
      </dialog>
    </Show>
  </div>;
}
