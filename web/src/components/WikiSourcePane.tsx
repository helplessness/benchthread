import { createEffect, createMemo, createSignal, createUniqueId, onCleanup, onMount, Show, type JSX } from 'solid-js';
import { readWidth, saveWidth, sourceLayout, sourceWidth, type ReadingSize } from '../utils/wikiReader';

type Props = {
  anchor: HTMLElement;
  fontSize: ReadingSize;
  pdf: boolean;
  library?: boolean;
  onClose: () => void;
  children: JSX.Element;
};

export default function WikiSourcePane(props: Props) {
  const id = createUniqueId();
  const measure = () => sourceLayout(innerWidth, props.anchor.getBoundingClientRect());
  const [layout, setLayout] = createSignal(measure());
  const [preference, setPreference] = createSignal(readWidth());
  const width = createMemo(() => sourceWidth(layout(), preference()));
  const [dragging, setDragging] = createSignal(false);
  let drag: { pointer: number; x: number; width: number; preference: number } | undefined;
  let frame = 0;
  let panel!: HTMLElement;
  let close!: HTMLButtonElement;
  const opener = document.activeElement;
  createEffect(() => {
    if (props.pdf) close.focus({ preventScroll: true });
  });
  onMount(() => {
    const position = () => setLayout(measure());
    const observer = new ResizeObserver(position);
    observer.observe(props.anchor);
    window.addEventListener('resize', position);
    close.focus({ preventScroll: true });
    onCleanup(() => {
      cancelAnimationFrame(frame);
      observer.disconnect();
      window.removeEventListener('resize', position);
      if (opener instanceof HTMLElement && opener.isConnected && panel.contains(document.activeElement)) {
        opener.focus({ preventScroll: true });
      }
    });
  });

  const commit = (px: number) => {
    const value = px === 0 ? 0 : sourceWidth(layout(), px);
    setPreference(value);
    saveWidth(value);
  };
  const sign = () => layout().side === 'left' ? 1 : -1;
  const start: JSX.EventHandler<HTMLDivElement, PointerEvent> = event => {
    if (event.button !== 0 || !event.isPrimary || drag) return;
    event.preventDefault();
    event.currentTarget.setPointerCapture(event.pointerId);
    drag = { pointer: event.pointerId, x: event.clientX, width: width(), preference: preference() };
    setDragging(true);
  };
  const dragWidth = (x: number) => drag ? sourceWidth(layout(), drag.width + sign() * (x - drag.x)) : width();
  const move = (event: PointerEvent) => {
    if (drag?.pointer !== event.pointerId) return;
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(() => setPreference(dragWidth(event.clientX)));
  };
  const end = (event?: PointerEvent) => {
    if (!drag || (event && drag.pointer !== event.pointerId)) return;
    cancelAnimationFrame(frame);
    if (event?.type === 'pointerup' && Math.abs(event.clientX - drag.x) >= 2) commit(dragWidth(event.clientX));
    else setPreference(drag.preference);
    drag = undefined;
    setDragging(false);
  };
  const keys = (event: KeyboardEvent) => {
    const step = event.shiftKey ? 64 : 16;
    switch (event.key) {
      case 'ArrowLeft': commit(width() - sign() * step); break;
      case 'ArrowRight': commit(width() + sign() * step); break;
      case 'Home': commit(layout().min); break;
      case 'End': commit(layout().max); break;
      case 'Enter': commit(0); break;
      default: return;
    }
    event.preventDefault();
  };

  return <aside ref={panel} aria-label="来源预览" class="wiki-source-pane" data-side={layout().side}
    data-wiki-size={props.fontSize} data-resizing={dragging() ? '' : undefined}
    style={{width: width() + 'px', top: layout().top + 'px'}}
    onKeyDown={event => {
      if (event.key !== 'Escape' || event.defaultPrevented) return;
      event.stopPropagation();
      if (drag) end(); else props.onClose();
    }}>
    <Show when={layout().max > layout().min}>
      <div class="wk-resizer" role="separator" tabIndex={0} aria-orientation="vertical"
        aria-label="调整来源预览宽度" aria-controls={id} title="拖动或用左右键调整宽度，双击恢复自动宽度"
        aria-valuemin={layout().min} aria-valuemax={layout().max} aria-valuenow={width()}
        aria-valuetext={width() + ' 像素'} onPointerDown={start} onPointerMove={move}
        onPointerUp={end} onPointerCancel={end} onLostPointerCapture={end} onDblClick={() => commit(0)} onKeyDown={keys} />
    </Show>
    <header class="wk-source-header">
      <h2>{props.pdf ? '原文 PDF' : props.library ? '证据详情' : '结论证据'}</h2>
      <Show when={layout().max > layout().min}>
        <select aria-label="预览宽度" title={'当前宽度 ' + width() + ' 像素'} onChange={event => {
          const control = event.currentTarget;
          const value = control.value;
          control.value = '';
          if (value === 'auto') commit(0);
          if (value === 'less') commit(width() - 80);
          if (value === 'more') commit(width() + 80);
          if (value === 'max') commit(layout().max);
        }}>
          <option value="" disabled selected>宽度</option>
          <option value="less" disabled={width() <= layout().min}>缩小</option>
          <option value="more" disabled={width() >= layout().max}>放大</option>
          <option value="max">最大宽度</option>
          <option value="auto">自动宽度</option>
        </select>
      </Show>
      <button ref={close} type="button" class="wiki-source-close" onClick={props.onClose}>
        {props.pdf ? '关闭预览' : '关闭证据'}
      </button>
    </header>
    <div id={id} class="wk-source-body">{props.children}</div>
  </aside>;
}
