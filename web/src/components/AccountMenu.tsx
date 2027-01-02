import { createSignal, onCleanup, onMount, Show } from 'solid-js';
import { dismissDetailsOnOutsideClick } from '../utils/dismissDetails';
import { showFeedback } from './FeedbackDialog';

export default function AccountMenu(props: {
  identity: string;
  location?: string;
  managementLabel: string;
  onManage: () => void;
  onConnections?: () => void;
  onLogout?: () => Promise<void>;
}) {
  let menu!: HTMLDetailsElement;
  let trigger!: HTMLElement;
  onMount(() => onCleanup(dismissDetailsOnOutsideClick(() => menu)));
  function closeMenu() {
    menu.open = false;
    trigger.focus();
  }
  const [loggingOut, setLoggingOut] = createSignal(false);
  async function leave() {
    if (loggingOut()) return;
    closeMenu();
    setLoggingOut(true);
    try {
      await props.onLogout?.();
    } catch {
      await showFeedback('退出失败，请重试');
    } finally {
      setLoggingOut(false);
    }
  }

  return (
    <details ref={menu} class="studio-account-menu"
      onKeyDown={event => {
        if (event.key === 'Escape' && menu.open) { event.stopPropagation(); closeMenu(); }
      }}
      onFocusOut={event => { if (event.relatedTarget && !menu.contains(event.relatedTarget as Node)) menu.open = false; }}>
      <summary ref={trigger} aria-label={`${props.onLogout ? '当前账号' : '当前位置'} · ${props.identity}`} data-hint="">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true">
          <Show when={props.onConnections && !props.onLogout} fallback={
            <><circle cx="12" cy="8" r="3.5"/><path d="M5 20v-2a7 7 0 0 1 14 0v2" stroke-linecap="round"/></>
          }>
            <rect x="2" y="4" width="20" height="13" rx="2"/><path d="M8 21h8m-4-4v4" stroke-linecap="round"/>
          </Show>
        </svg>
        {props.onLogout ? '账号' : props.location ? <bdi class="truncate max-w-32">{props.location}</bdi> : '本机'}
      </summary>
      <div class="studio-account-popup">
        <header><small>{props.onLogout ? '当前账号' : '当前位置'}</small><strong>{props.identity}</strong></header>
        <button onClick={() => { closeMenu(); props.onManage(); }}>{props.managementLabel}</button>
        <Show when={props.onConnections}><button onClick={() => { closeMenu(); props.onConnections?.(); }}>服务器连接</button></Show>
        <Show when={props.onLogout}><button class="studio-account-logout" disabled={loggingOut()} onClick={() => { void leave(); }}>退出登录</button></Show>
      </div>
    </details>
  );
}
