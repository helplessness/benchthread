import { StudioGlyph, type GlyphName } from './StudioGlyph';
import { For, Show, createSignal, onMount, onCleanup } from 'solid-js';
import { isSideChatView, type CompanionView } from '../utils/companionState';
import TabIndicator from './TabIndicator';

export interface CompanionBarProps {
  tabs: CompanionView[];
  active: CompanionView;
  label: (view: CompanionView) => string;
  title: (view: CompanionView) => string;
  merged: boolean;
  mainActive: boolean;
  lastClosed?: CompanionView;
  plugins: {title: string; open: () => void}[];
  canCreateChat: boolean;
  creatingChat: boolean;
  closePending: (view: CompanionView) => boolean;
  onMain: () => void;
  onSelect: (view: CompanionView) => void;
  onClose: (view: CompanionView) => void;
  onCreateChat: () => void;
  onReopen: () => void;
  onSplit: () => void;
}

export function tabGlyph(view: CompanionView): GlyphName {
  if (view.startsWith('sidechat:')) return 'chat';
  if (view.startsWith('browser:')) return '浏览器';
  if (view.startsWith('plugin:')) return 'plugins';
  if (view.startsWith('page:')) return view.slice(5) as GlyphName;
  if (view === 'collaboration') return 'subagents';
  if (view === 'structure' || view === 'assets' || view === 'changes') return view;
  return 'file';
}

export function CompanionTabList(props: CompanionBarProps) {
  let strip!: HTMLElement;
  function move(event: KeyboardEvent) {
    if (event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
    const current = event.target instanceof Element && event.target.closest('.companion-tab');
    if (!current) return;
    const items = [...strip.querySelectorAll('.companion-tab')];
    const index = items.indexOf(current);
    const next = { ArrowLeft: index - 1, ArrowRight: index + 1, Home: 0, End: items.length - 1 }[event.key];
    if (next === undefined) return;
    event.preventDefault();
    const target = items[(next + items.length) % items.length];
    target.querySelector('button')?.focus({preventScroll:true});
    const bounds = strip.getBoundingClientRect();
    const tab = target.getBoundingClientRect();
    if (tab.left < bounds.left) strip.scrollLeft += tab.left - bounds.left;
    else if (tab.right > bounds.right) strip.scrollLeft += tab.right - bounds.right;
  }
  onMount(() => {
    const wheel = (event: WheelEvent) => {
      if (event.ctrlKey || event.shiftKey || event.deltaX || strip.scrollWidth <= strip.clientWidth) return;
      const before = strip.scrollLeft;
      strip.scrollLeft += event.deltaY * (event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? strip.clientWidth : 1);
      if (strip.scrollLeft !== before) event.preventDefault();
    };
    strip.addEventListener('wheel', wheel, {passive:false});
    onCleanup(() => strip.removeEventListener('wheel', wheel));
  });
  return (
    <nav ref={strip} class="companion-tab-list elastic-tabs" aria-label="侧边标签" onKeyDown={move}>
      <TabIndicator active={props.merged&&props.mainActive?'main':props.active} selector=".companion-tab[data-active=true]" revealActive/>
      <Show when={props.merged}><div class="companion-tab" data-active={props.mainActive}><button aria-pressed={props.mainActive} onClick={props.onMain}><StudioGlyph name="chat" size={15}/>主界面</button></div></Show>
      <For each={props.tabs}>{tab => <div class="companion-tab" data-active={props.active===tab&&!(props.merged&&props.mainActive)}>
        <button data-hint={props.title(tab)} data-hint-overflow={props.title(tab) === props.label(tab) ? '' : undefined} aria-pressed={props.active===tab&&!(props.merged&&props.mainActive)} onClick={()=>props.onSelect(tab)}><StudioGlyph name={tabGlyph(tab)} size={15}/><span>{props.label(tab)}</span></button>
        <button type="button" class="companion-tab-close" data-delete={isSideChatView(tab)}
          aria-label={isSideChatView(tab) ? `删除侧聊：${props.label(tab)}` : `关闭${props.label(tab)}标签`}
          data-hint={isSideChatView(tab) ? '删除侧聊（需确认）' : '关闭标签'} disabled={isSideChatView(tab) && props.closePending(tab)}
          onClick={event => {
            const keyboard = event.detail === 0;
            props.onClose(tab);
            if (keyboard && !isSideChatView(tab)) queueMicrotask(() => {
              if (document.activeElement !== document.body) return;
              const target = strip.querySelector<HTMLButtonElement>('.companion-tab[data-active=true] button');
              (target || document.querySelector<HTMLButtonElement>('.studio-right-toggle'))?.focus();
            });
          }}><StudioGlyph name="close" size={14}/></button>
      </div>}</For>
    </nav>
  );
}

export function CompanionActions(props: CompanionBarProps & {onExpand?: () => void; extraAction?: {label: string; run: () => void}}) {
  const [showCompanionMenu, setShowCompanionMenu] = createSignal(false);
  let companionMenuElement: HTMLDivElement | undefined;
  onMount(() => {
    const dismiss = (event: PointerEvent) => {
      if (!companionMenuElement?.contains(event.target as Node)) setShowCompanionMenu(false);
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || !showCompanionMenu()) return;
      event.preventDefault();
      event.stopPropagation();
      if (companionMenuElement?.contains(document.activeElement)) {
        companionMenuElement.querySelector('button')?.focus();
      }
      setShowCompanionMenu(false);
    };
    document.addEventListener('pointerdown',dismiss); document.addEventListener('keydown',escape);
    onCleanup(()=>{document.removeEventListener('pointerdown',dismiss);document.removeEventListener('keydown',escape);});
  });
  return (
    <div class="companion-actions" role="group" aria-label="侧边面板操作">
      <Show when={props.lastClosed}>{tab => (
        <button type="button" class="companion-action" aria-label={`重开标签：${props.label(tab())}`} data-hint="" onClick={props.onReopen}>
          <StudioGlyph name="reopen"/>
          <span>重开标签</span>
        </button>
      )}</Show>
      <div ref={companionMenuElement} class="companion-new"
        onFocusOut={event => {
          if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget as Node)) setShowCompanionMenu(false);
        }}
        onKeyDown={event => {
          if (event.metaKey || event.altKey || event.ctrlKey || event.isComposing) return;
          if (!['ArrowDown','ArrowUp','Home','End'].includes(event.key)) return;
          if (!showCompanionMenu() && !event.key.startsWith('Arrow')) return;
          event.preventDefault();
          setShowCompanionMenu(true);
          const options = [...event.currentTarget.querySelectorAll<HTMLButtonElement>('.companion-new-menu button:enabled')];
          if (!options.length) return;
          const index = options.indexOf(event.target as HTMLButtonElement);
          const next = event.key === 'Home' ? 0 : event.key === 'End' ? options.length - 1 :
            event.key === 'ArrowUp' ? (index <= 0 ? options.length - 1 : index - 1) : (index + 1) % options.length;
          options[next].focus();
        }}>
        <button type="button" class="companion-action companion-action--add" aria-label="打开新标签" data-hint="" aria-expanded={showCompanionMenu()} aria-controls={showCompanionMenu() ? "companion-new-menu" : undefined} onClick={()=>setShowCompanionMenu(value=>!value)}>
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14M5 12h14"/></svg>
          <span>打开标签</span>
        </button>
        <Show when={showCompanionMenu()}><div class="companion-new-menu" id="companion-new-menu" role="group" aria-label="选择标签类型">
          <For each={props.plugins}>{panel => <button type="button" onClick={() => {setShowCompanionMenu(false);panel.open();}}>{panel.title}</button>}</For>
          <Show when={props.extraAction}>{action => <button type="button" onClick={() => {setShowCompanionMenu(false); action().run();}}>{action().label}</button>}</Show>
          <button type="button" disabled={!props.canCreateChat || props.creatingChat} onClick={()=>{setShowCompanionMenu(false);props.onCreateChat();}}>{props.creatingChat ? '创建中…' : '新建侧边聊天'}</button>
        </div></Show>
      </div>
      <Show when={!props.merged && props.onExpand}>
        <button type="button" class="companion-action" aria-label="展开为完整界面" data-hint="" onClick={props.onExpand}>
          <StudioGlyph name="expand"/>
        </button>
      </Show>
      <Show when={props.merged}><button type="button" class="companion-action" aria-label="恢复独立分栏" data-hint="" onClick={props.onSplit}><svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="3"/><path d="M14 4v16"/></svg></button></Show>
    </div>
  );
}
