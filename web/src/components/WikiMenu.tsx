import { createSignal, createUniqueId, onCleanup, type JSX } from 'solid-js';

// The native top layer keeps menus clear of scroll panes and sticky toolbars.
export default function WikiMenu(props: {
  label: string; compact?: boolean; children: JSX.Element;
}) {
  let trigger!: HTMLButtonElement;
  let panel!: HTMLDivElement;
  const id = createUniqueId();
  const [open, setOpen] = createSignal(false);
  const choices = () => Array.from(panel.querySelectorAll<HTMLButtonElement>('button:not(:disabled)'));
  const hide = () => { if (panel.matches(':popover-open')) panel.hidePopover(); };
  const closeOnScroll = (event: Event) => {
    if (!panel.contains(event.target as Node)) hide();
  };
  const release = () => {
    window.removeEventListener('resize', hide);
    document.removeEventListener('scroll', closeOnScroll, true);
  };
  onCleanup(release);
  const show = (last = false) => {
    panel.showPopover();
    const box = trigger.getBoundingClientRect();
    const gap = 6;
    const above = box.top > innerHeight - box.bottom && box.bottom + panel.scrollHeight + 16 > innerHeight;
    panel.style.maxHeight = Math.min(440, (above ? box.top : innerHeight - box.bottom) - 2 * gap) + 'px';
    panel.style.left = Math.max(gap, Math.min(innerWidth - panel.offsetWidth - gap, box.right - panel.offsetWidth)) + 'px';
    panel.style.top = (above ? box.top - gap - panel.offsetHeight : box.bottom + gap) + 'px';
    window.addEventListener('resize', hide);
    document.addEventListener('scroll', closeOnScroll, true);
    const buttons = choices();
    buttons[last ? buttons.length - 1 : 0]?.focus({preventScroll:true});
  };
  return <>
    <button type="button" class="wk-trigger" classList={{'wk-compact':props.compact}} ref={trigger}
      aria-label={props.label} data-hint={open()?undefined:props.label} aria-controls={id} aria-expanded={open()}
      popovertarget={id}
      onMouseDown={e => { if (panel.matches(':popover-open')) e.preventDefault(); }}
      onClick={e => {
        e.preventDefault();
        if (panel.matches(':popover-open')) {
          hide();
          trigger.focus({ preventScroll: true });
        } else show();
      }}
      onKeyDown={e => {
        if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
          e.preventDefault();
          show(e.key === 'ArrowUp');
        }
      }}>{props.compact ? '⋯' : props.label}</button>
    <div ref={panel} id={id} popover="auto" role="group" aria-label={props.label} class="wk-pop"
      onToggle={e => {
        const visible = e.newState === 'open';
        setOpen(visible);
        if (!visible) release();
      }}
      onFocusOut={e => { if (e.relatedTarget && !panel.contains(e.relatedTarget as Node)) hide(); }}
      onClick={e => {
        if ((e.target as HTMLElement).closest('button:not(:disabled)')) {
          const restore = panel.contains(document.activeElement);
          hide();
          if (restore) trigger.focus({ preventScroll: true });
        }
      }}
      onKeyDown={e => {
        if (e.key === 'Escape') {
          e.preventDefault(); e.stopPropagation(); hide(); trigger.focus({preventScroll:true}); return;
        }
        if (!['ArrowUp','ArrowDown','Home','End'].includes(e.key)) return;
        e.preventDefault();
        const items = choices();
        const index = items.indexOf(document.activeElement as HTMLButtonElement);
        const delta = e.key === 'ArrowUp' ? -1 : 1;
        items[e.key === 'Home' ? 0 : e.key === 'End' ? items.length - 1 :
          (index + delta + items.length) % items.length]?.focus();
      }}>{props.children}</div>
  </>;
}
