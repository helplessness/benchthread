import { createUniqueId, onCleanup, onMount } from 'solid-js';

/** One hint for the whole workbench, outside clipped tab strips and scroll panes.
 * An empty data-hint reuses the control's accessible name. */
export default function WorkbenchHint() {
  const id = createUniqueId();
  let hint!: HTMLDivElement;
  onMount(() => {
    const shell = hint.parentElement!;
    let target: HTMLElement | undefined;
    let timer: number | undefined;
    const hide = () => {
      window.clearTimeout(timer);
      if (target?.getAttribute('aria-describedby') === id) target.removeAttribute('aria-describedby');
      hint.hidden = true;
      hint.textContent = '';
      target = undefined;
    };
    const show = (event: PointerEvent | FocusEvent) => {
      if ('pointerType' in event && (event.pointerType === 'touch' || event.buttons)) return;
      const control = event.target instanceof Element && event.target.closest<HTMLElement>('[data-hint]');
      if (!control || !shell.contains(control)) return;
      if (control === target) return;
      if (event.type === 'focusin' && !control.matches(':focus-visible')) return;
      // Live task status refreshes may replace the row below a stationary pointer.
      const replaced = target && !target.isConnected &&
        target.getAttribute('aria-label') === control.getAttribute('aria-label');
      hide();
      target = control;
      timer = window.setTimeout(() => {
        if (!control.isConnected || !control.getClientRects().length ||
            control.matches('details[open] > summary, [aria-expanded=true][aria-haspopup], [aria-expanded=true][aria-controls="computer-use-controls"], [aria-controls="companion-new-menu"]')) return;
        const text = control.dataset.hint || control.getAttribute('aria-label');
        const label = control.hasAttribute('data-hint-overflow') && control.querySelector('span');
        if (label && label.scrollWidth <= label.clientWidth) return;
        if (!text || (control.tagName === 'H1' && control.scrollWidth <= control.clientWidth)) return;
        if (text !== control.getAttribute('aria-label') && !control.hasAttribute('aria-describedby')) {
          control.setAttribute('aria-describedby', id);
        }
        hint.textContent = text;
        hint.hidden = false;
        const box = control.getBoundingClientRect();
        const { width, height } = hint.getBoundingClientRect();
        const above = box.top >= height + 8 &&
          (box.bottom + height + 12 > innerHeight || control.closest('.companion-tabs,.desktop-browser-panel'));
        const left = Math.min(box.left + (box.width - width) / 2, innerWidth - width - 8);
        hint.style.left = `${Math.max(8, left)}px`;
        hint.style.top = `${above ? box.top - height - 6 : box.bottom + 6}px`;
      }, replaced ? 0 : event.type === 'focusin' ? 80 : 280);
    };
    const leave = (event: PointerEvent | FocusEvent) => {
      // A composer or a refreshed list item can blur while the pointer is
      // already resting on a different control.
      if (!target || !(event.target instanceof Node) || !target.contains(event.target)) return;
      if (event.relatedTarget instanceof Node && target.contains(event.relatedTarget)) return;
      hide();
    };
    const controller = new AbortController();
    const options = { signal: controller.signal, capture: true };
    shell.addEventListener('pointerover', show, options);
    shell.addEventListener('pointermove', event => { if (!target) show(event); }, options);
    shell.addEventListener('pointerout', leave, options);
    shell.addEventListener('focusin', show, options);
    shell.addEventListener('focusout', leave, options);
    window.addEventListener('scroll', event => {
      if (target && event.target instanceof Node && event.target.contains(target)) hide();
    }, options);
    // Capture would also receive every descendant's (non-bubbling) blur.
    window.addEventListener('blur', hide, { signal: controller.signal });
    for (const event of ['resize', 'pointerdown', 'keydown']) {
      window.addEventListener(event, hide, options);
    }
    onCleanup(() => { controller.abort(); hide(); });
  });
  return <div ref={hint} id={id} hidden role="tooltip" class="workbench-hint"/>;
}
