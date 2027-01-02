import { Show, onCleanup, onMount, type JSX } from 'solid-js';
import { Portal } from 'solid-js/web';
import { StudioGlyph } from './StudioGlyph';
import { mobileBack } from '../mobile/browserLayout';
import './QueueDialog.css';

/** Keep queues and their details above the workbench. The native modal owns
 * focus, restores it on close and dismisses only the top layer on Escape. */
export function QueueDialog(props: {
  label: string; empty?: boolean; detail?: boolean; onClose: () => void; children: JSX.Element;
}) {
  let panel!: HTMLDialogElement;
  mobileBack(() => true, () => props.onClose());
  let trigger: HTMLElement | null;
  onMount(() => {
    trigger = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    queueMicrotask(() => { if (panel?.isConnected && !panel.open) panel.showModal(); });
  });
  onCleanup(() => {
    panel?.close();
    if (trigger?.isConnected && document.activeElement === document.body) trigger.focus({preventScroll:true});
  });
  return <Portal>
    <dialog ref={panel} class="bench-queue-dialog" aria-label={props.label} aria-modal="true"
      data-empty={!!props.empty} data-detail={!!props.detail}
      onKeyDown={event => {
        event.stopPropagation();
        // Multiple native dialogs opened from the same interaction can share
        // a close request. Handle Escape once before Chromium issues it.
        if (event.key !== 'Escape' || event.defaultPrevented || event.isComposing) return;
        event.preventDefault();
        if (!event.repeat) props.onClose();
      }}
      onCancel={event => { event.preventDefault(); props.onClose(); }}
      onClick={event => { if (event.target === panel) props.onClose(); }}>
      <div class="bench-queue-content">{props.children}</div>
    </dialog>
  </Portal>;
}

/** Compact shared actions; loading and polling still belong to each tool. */
export function RefreshButton(props: {loading?: boolean; label: string; onClick: () => void}) {
  return <button type="button" class="bench-action bench-refresh" disabled={props.loading}
    aria-label={props.loading ? '正在刷新' : props.label} aria-busy={!!props.loading} data-hint=""
    onClick={props.onClick}><StudioGlyph name="refresh" size={16}/></button>;
}

export function QueueToolbar(props: {
  title: string; status: JSX.Element; loading: boolean; auto: boolean;
  onToggle: () => void; onRefresh: () => void; onOpen: () => void; count?: string; openLabel?: string;
}) {
  return <div class="bench-panel-head">
    <div class="bench-title-line"><h2>{props.title}</h2>{props.status}
      <Show when={props.count}><span class="bench-count">{props.count}</span></Show>
    </div>
    <div class="bench-panel-actions">
      <button type="button" class="bench-action bench-auto" aria-pressed={props.auto} onClick={props.onToggle}>
        <i aria-hidden="true"/>自动刷新
      </button>
      <RefreshButton loading={props.loading} label={`刷新${props.title}`} onClick={props.onRefresh}/>
      <button type="button" class="bench-action bench-primary" aria-haspopup="dialog" onClick={props.onOpen}>{props.openLabel || '打开列表'}</button>
    </div>
  </div>;
}
