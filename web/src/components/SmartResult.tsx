import { createContext, createSignal, Show, Suspense, useContext, type JSX } from 'solid-js';
import { StudioGlyph } from './StudioGlyph';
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

// The same full-size tools also appear outside chat (e.g. imported research).
// Only chat opens them on demand, and keeps local selections when dismissed.
export default function SmartResult(props: {
  kind: keyof typeof types;
  title: string;
  count?: number;
  children: JSX.Element;
}) {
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
