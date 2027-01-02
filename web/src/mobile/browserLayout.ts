import { createContext, createEffect, createMemo, createSignal, onCleanup, onMount, useContext } from 'solid-js';

// Width only controls layout. Electron keeps its own navigation even on a touch display.
export function isHandset(width: number, height: number, touch: boolean) {
  return touch && (width <= 780 || (width > height && height <= 560 && width <= 1024));
}
export const isPhoneWeb = () => typeof document !== 'undefined' && !!document.documentElement?.dataset?.phoneWeb;

export type PhonePanel = 'chat' | 'notices' | 'me' | 'more';

export const PhoneLayoutContext = createContext<{
  phone: () => boolean; offline: () => boolean;
}>({ phone: () => false, offline: () => false });
export const usePhoneLayout = () => useContext(PhoneLayoutContext);

// Keep browser Back local to the visible sheet. Never write a session, token or draft to history.
export function mobileBack(active: () => boolean, close: () => void) {
  const visible = createMemo(active);
  createEffect(() => {
    if (!visible() || !isPhoneWeb()) return;
    const key = Math.random().toString(36).slice(2);
    const original = location.href;
    const previous = history.state;
    history.pushState({ ...previous, phoneLayer: key }, '', original);
    function back(event: PopStateEvent) {
      if (event.state?.phoneLayer === previous?.phoneLayer) close();
    }
    window.addEventListener('popstate', back);
    onCleanup(() => {
      window.removeEventListener('popstate', back);
      if (location.href === original && history.state?.phoneLayer === key) history.back();
    });
  });
}

export function createBrowserLayout(eligible: boolean) {
  const [phone, setPhone] = createSignal(false);
  const [panel, setPanel] = createSignal<PhonePanel>('chat');
  const [keyboard, setKeyboard] = createSignal(false);
  const [notifications, setNotifications] = createSignal(0);
  const [unreachable, setUnreachable] = createSignal(false);
  const offline = () => phone() && unreachable();
  const close = () => setPanel('chat');

  onMount(() => {
    if (!eligible || !window.matchMedia) return;
    const html = document.documentElement;
    const pointer = matchMedia('(any-pointer: coarse)');
    const vv = window.visualViewport;
    const network = () => setUnreachable(navigator.onLine === false);
    let frame = 0;
    let stableHeight = innerHeight, previousWidth = innerWidth;
    function measure() {
      const height = Math.round(vv?.height || innerHeight);
      const editing = !!document.activeElement?.matches('textarea, input, [contenteditable=true]');
      if (previousWidth !== innerWidth || !editing) {
        previousWidth = innerWidth;
        stableHeight = innerHeight;
      }
      setPhone(isHandset(innerWidth, stableHeight, pointer.matches));
      if (!phone()) {
        close(); setKeyboard(false);
        html.style.removeProperty('--phone-height');
        html.style.removeProperty('--phone-top');
        return;
      }
      if (vv && Math.abs(vv.scale - 1) > .02) return;
      const small = editing && Math.max(stableHeight, innerHeight) - height > 95;
      setKeyboard(small);
      html.style.setProperty('--phone-height', height + 'px');
      html.style.setProperty('--phone-top', Math.max(0, vv?.offsetTop || 0) + 'px');
    }
    function schedule() {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(measure);
    }
    measure(); network();
    window.addEventListener('online', network);
    window.addEventListener('offline', network);
    window.addEventListener('pageshow', network);
    pointer.addEventListener?.('change', schedule);
    window.addEventListener('resize', schedule);
    document.addEventListener('focusin', schedule);
    document.addEventListener('focusout', schedule);
    vv?.addEventListener('resize', schedule);
    vv?.addEventListener('scroll', schedule);
    onCleanup(() => {
      cancelAnimationFrame(frame);
      window.removeEventListener('online', network);
      window.removeEventListener('offline', network);
      window.removeEventListener('pageshow', network);
      window.removeEventListener('resize', schedule);
      document.removeEventListener('focusin', schedule);
      document.removeEventListener('focusout', schedule);
      pointer.removeEventListener?.('change', schedule);
      vv?.removeEventListener('resize', schedule);
      vv?.removeEventListener('scroll', schedule);
      delete html.dataset.phoneWeb;
      delete html.dataset.phoneKeyboard;
      html.style.removeProperty('--phone-height');
      html.style.removeProperty('--phone-top');
    });
  });
  createEffect(() => {
    if (!eligible || typeof document === 'undefined') return;
    const data = document.documentElement.dataset;
    if (phone()) data.phoneWeb = panel();
    else delete data.phoneWeb;
    if (keyboard()) data.phoneKeyboard = 'open';
    else delete data.phoneKeyboard;
  });

  return { phone, panel, setPanel, close, keyboard, notifications, setNotifications, offline };
}
