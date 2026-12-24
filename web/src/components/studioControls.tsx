import { installedOwner, workspaceStorage } from '../siteSession';
import NoticeList from './NoticeList';
import { BenchThreadMark, StudioGlyph } from './StudioGlyph';
import { For, Show, createEffect, createMemo, createSignal, on, onCleanup, onMount, type JSX } from 'solid-js';
import { defaultStudioLayout, parseStudioLayout, studioDimensions, inspectorAnchors, snapInspector, splitInspectorLimit, splitChatMinimum, rubberWidth, drawerSpringStep, studioPages, studioPanels, type StudioPage, type StudioPanel, type ResizablePanel } from '../utils/studioLayout';
import type { RuntimeNotice } from '../utils/sessionRuntimeNotices';
import { tabGlyph, type CompanionBarProps } from './CompanionTabs';
import type { CompanionView } from '../utils/companionState';
export type StudioShellProps = {
  inspectorScope: string;
  companionBar: CompanionBarProps;
  page: StudioPage; onNavigate: (page: StudioPage)=>void; identity: string;
  onOpenLocalSession?: (id: string) => void;
  onOpenTaskBoard?: () => void;
  workspace: string; workspaceLabel?: string; sessionTitle: string; status: string;
  sidebar: JSX.Element; inspector: JSX.Element; dock: JSX.Element; children: JSX.Element;
  chatHeader: JSX.Element;
  remoteActive?: boolean;
  remotePages?: {
    current: () => StudioPage;
    unavailable: (page: StudioPage) => string;
    open: (page: StudioPage) => void;
    skills: () => void;
  };
  actions: JSX.Element; sidebarRequest: number; sidebarCloseRequest?: number; onNewSession: () => void; onCommandPalette: () => void;
  pluginNavigation?: JSX.Element;
  onOpenSkillCenter: () => void; skillCount: number; subagentCount: number;
  onOpenServiceSettings: (section: 'mcp' | 'desktop') => void;
  browserActive?: boolean;
  inspectorTabs?: ReadonlyArray<{ id: CompanionView; label: string; title?: string }>;
  activeInspectorTab?: string;
  onInspectorTabSelect?: (id: string) => void;
  inspectorRequest?: number; inspectorCloseRequest?: number; inspectorTitle?: string; onInspectorVisibility?: (visible: boolean) => void;
  completionNotices?: (onCount: (count: number) => void, close: () => void, isOpen: () => boolean) => JSX.Element;
  notices: RuntimeNotice[]; onNoticeSelect: (notice: RuntimeNotice) => void;
  noticeCounts: Record<'jobs' | 'review' | 'workflow', number>;
  contextTabs?: ReadonlyArray<{id: string; label: string}>;
  activeContextTab?: string;
  relatedSessionCount?: number;
  onRelatedSessions?: () => void;
  onContextTabSelect?: (id: string) => void;
  mergedMainActive?: boolean;
  onMergedChange?: (merged: boolean) => void;
  splitRequest?: number;
};

interface PanelSizing {
  storagePrefix: string;
  treeShare: number;
  railWidth: number;
  mainMinimum: (width: number) => number;
  treeReserve: (inspectorWidth: number, inspectorVisible: boolean) => number;
  shrinkInspectorOnTreeResize: boolean;
}

export function createStudioControls(props: StudioShellProps, sizing: PanelSizing, pages: typeof studioPages[number][]) {
  const noticeStorageKey = 'tcode.hidden-runtime-notices.v1';
  const [hiddenNotices, setHiddenNotices] = createSignal<string[]>( (() => {
    try { const value = JSON.parse(workspaceStorage().getItem(noticeStorageKey) || '[]'); return Array.isArray(value) ? value.filter(item => typeof item === 'string') : []; } catch { return []; }
  })());
  const noticeKey = (notice: RuntimeNotice) => JSON.stringify([props.identity, props.workspace, notice.runtimeId, notice.revision || '']);
  const hiddenKeys = createMemo(() => new Set(hiddenNotices()));
  const visibleNotices = createMemo(() => props.notices.filter(notice => !hiddenKeys().has(noticeKey(notice))));
  const hiddenCount = () => props.notices.length - visibleNotices().length;
  const saveHidden = (keys: string[]) => {
    setHiddenNotices(keys);
    try { workspaceStorage().setItem(noticeStorageKey, JSON.stringify(keys)); } catch { /* 本次会话仍生效。 */ }
  };
  const hideNotice = (notice: RuntimeNotice) => saveHidden([...hiddenNotices(), noticeKey(notice)].slice(-200));
  const restoreNotices = () => {
    const current = new Set(props.notices.map(noticeKey));
    saveHidden(hiddenNotices().filter(key => !current.has(key)));
  };
  const defaults=()=>{const value=defaultStudioLayout();value.hidden={rail:false,tree:false,inspector:true,dock:true,tabs:true};value.sizes.tree=sizing.treeShare;value.sizes.inspector=.36;return value;};
  const [layout,setLayout]=createSignal(defaults());
  const [focused,setFocused]=createSignal(false);
  const [dark, setDark] = createSignal(false);
  const themeKey = () => `benchthread.theme:${props.identity}`;
  createEffect(on(themeKey, key => {
    try { setDark(workspaceStorage().getItem(key) === 'dark'); } catch { setDark(false); }
  }));
  const toggleTheme = () => {
    const next = !dark();
    setDark(next);
    try { workspaceStorage().setItem(themeKey(), next ? 'dark' : 'light'); } catch { /* Session only. */ }
  };
  const [viewport,setViewport]=createSignal({width:1440,height:900});
  // Narrow windows keep the navigation collapsed independently of the
  // desktop split. The sidebar remains mounted for shortcuts and dialogs.
  const narrow = createMemo(() => viewport().width <= 780);
  const [navigationOpen, setNavigationOpen] = createSignal(false);
  const [compactInspector, setCompactInspector] = createSignal(false);
  createEffect(on([narrow, () => props.sidebarCloseRequest, () => props.identity], () => setCompactInspector(false), {defer:true}));
  const closeNavigation = () => setNavigationOpen(false);
  createEffect(on([narrow, () => props.sidebarCloseRequest, () => props.inspectorScope, () => props.page], closeNavigation));
  const [drawerLiveWidth,setDrawerLiveWidth]=createSignal<number|null>(null);
  const [layoutMotion,setLayoutMotion]=createSignal(false);
  let springFrame=0;
  let motionFrame=0;
  let transitionAnimations:Animation[]=[];
  const [opened,setOpened]=createSignal<StudioPage[]>(['console']);
  const [localActivity,setActivity]=createSignal<'任务'|'研究库'|'自动化'|'扩展'|'设置'>('任务');
  // Navigation chrome is shared. Keep the local tab and selection while
  // browsing a site, and never fall through to a local page on missing data.
  const [siteGroup, selectSiteGroup] = createSignal<ReturnType<typeof localActivity>>('任务');
  const activity = () => props.remoteActive ? siteGroup() : localActivity();
  const unavailable = (page: StudioPage) => props.remoteActive
    ? (props.remotePages?.unavailable(page) ?? '当前站点不可用') : '';
  createEffect(on(() => props.remoteActive, () => selectSiteGroup('任务')));
  const settingsMode=()=>props.page==='settings';
  let previousWorkspace = '';
  let root!: HTMLDivElement;
  let menu!: HTMLDetailsElement;
  let noticeMenu!: HTMLDetailsElement;
  let dragging: {id:ResizablePanel;start:number;size:number;prior:number;priorInspector:number;handle:HTMLElement;pointerId:number;raw:number;velocity:number;time:number}|undefined;
  const storageKey=()=>`${sizing.storagePrefix}:${props.identity}`;
  const hidden=(id:StudioPanel)=> (!!installedOwner && (id==='tree' || id==='rail')) || focused() || settingsMode() ||
    (narrow() && (id==='tree' || id==='rail') ? !navigationOpen() :
      narrow() && id === 'inspector' ? navigationOpen() || !compactInspector() : layout().hidden[id]);
  const mainMinimum=()=>sizing.mainMinimum(viewport().width);
  const dimensions=createMemo(()=>studioDimensions({...layout(),sizes:{...layout().sizes,inspector:Math.min(.38,layout().sizes.inspector)}},viewport().width,viewport().height,focused(),sizing.railWidth,mainMinimum()));
  const leftBoundary=()=>dimensions().rail+(hidden('tree')?0:dimensions().tree);
  const anchors=()=>inspectorAnchors(viewport().width,leftBoundary());
  const merged = () => !hidden('inspector') && !narrow() && layout().inspectorMerged;
  const maxWidth = () => viewport().width - leftBoundary();
  const splitLimit = () => splitInspectorLimit(maxWidth());
  // A full-page tab owns no split width. Older layouts stored the maximized width
  // as well, so use the default when that value cannot describe a split.
  const splitWidth = () => {
    const preferred = viewport().width * layout().sizes.inspector;
    const width = preferred > maxWidth() * .75 ? viewport().width * .36 : preferred;
    return Math.max(anchors()[0], Math.min(width, splitLimit()));
  };
  const drawerWidth = () => drawerLiveWidth() ?? (merged() ? maxWidth() : splitWidth());
  const reservedWidth = () => hidden('inspector') || merged() ? 0 : Math.max(0, Math.min(drawerWidth(), maxWidth() - splitChatMinimum));
  const selectedFeature = () => {
    if (props.remoteActive) return props.remotePages?.current();
    const tab = !hidden('inspector') && props.activeInspectorTab;
    if (!tab) return props.page;
    if (tab === 'collaboration') return 'subagents';
    return tab.startsWith('page:') ? tab.slice(5) : tab;
  };
  createEffect(()=>props.onMergedChange?.(merged()));
  createEffect(on(() => props.splitRequest, request => {
    if (request && merged()) settleDrawer(splitWidth());
  }, {defer: true}));
  const reducedMotion=()=>document.documentElement.dataset.reduceMotion==='true'||window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  function stopSpring(){cancelAnimationFrame(springFrame);cancelAnimationFrame(motionFrame);springFrame=0;motionFrame=0;transitionAnimations.forEach(animation=>animation.cancel());transitionAnimations=[];setLayoutMotion(false);}
  function settleDrawer(target:number,velocity=0){
    const start=drawerWidth(),wasMerged=merged();
    stopSpring();const max=anchors()[anchors().length-1];
    if (target !== max) target = Math.min(target, splitLimit());
    const changingMode=wasMerged!==(target===max),fromMain=wasMerged&&props.mergedMainActive;
    setLayoutMotion(changingMode&&!reducedMotion());
    if (target === max && !wasMerged) props.companionBar.onSelect(props.companionBar.active);
    setLayout(previous => ({
      ...previous, inspectorMerged: target === max,
      sizes: target === max ? previous.sizes : {...previous.sizes, inspector: target / viewport().width},
    }));
    save();
    if(reducedMotion()){setDrawerLiveWidth(null);return;}
    if(changingMode)motionFrame=requestAnimationFrame(()=>{
      motionFrame=0;
      if(!layoutMotion())return;
      const content=root.querySelector<HTMLElement>(target===max?'.companion-tabs':'.studio-work');
      if(content)transitionAnimations.push(content.animate([{opacity:.6},{opacity:1}],{duration:180,easing:'ease-out'}));
      const companion=root.querySelector<HTMLElement>('.studio-context>div');
      if(fromMain&&companion)transitionAnimations.push(companion.animate([{opacity:.4},{opacity:1}],{duration:180,easing:'ease-out'}));
    });
    const began=performance.now();
    let width=Math.min(start,max),speed=target===max&&start>=max-16?-.55:Math.max(-2,Math.min(2,velocity)),time=began;setDrawerLiveWidth(width);
    const tick=(now:number)=>{const next=drawerSpringStep(width,speed,target,now-time);time=now;width=next.width;speed=next.velocity;setDrawerLiveWidth(width);
      if(reducedMotion() || now-began>420 || (Math.abs(width-target)<.4&&Math.abs(speed)<.015&&(!changingMode||now-began>=180))){
        stopSpring();
        setDrawerLiveWidth(null);
      }else springFrame=requestAnimationFrame(tick);};
    springFrame=requestAnimationFrame(tick);
  }
  createEffect(()=>{if(hidden('inspector')){stopSpring();setDrawerLiveWidth(null);}});
  const activeTitle=()=>studioPages.find(p=>p.id===props.page)?.label || '主聊天';
  createEffect(()=>{
    const key=storageKey();
    try {const saved=workspaceStorage().getItem(key);setLayout(saved?parseStudioLayout(saved):defaults());}catch{setLayout(defaults());}
    setFocused(false);
  });
  createEffect(on(() => [props.workspace, props.page] as const, ([workspace, page]) => {
    // Ignore initial hydration/temporary empty scope, preserving deep links.
    // Only workspace changes reset tabs; session changes in the same one do not.
    const changed = Boolean(workspace && previousWorkspace && workspace !== previousWorkspace);
    if (workspace) previousWorkspace = workspace;
    if (changed) {
      setOpened(['console']);
      props.onNavigate('console');
      return;
    }
    const pageGroup = studioPages.find(item => item.id === page)?.group;
    if (pageGroup) {
      setActivity(pageGroup as '任务'|'研究库'|'自动化'|'扩展'|'设置');
    }
    if (page !== 'settings') setOpened(previous => previous.includes(page) ? previous : [...previous, page]);
  }));
  createEffect(()=>{
    if(props.sidebarRequest>0){setFocused(false);setLayout(previous=>({...previous,hidden:{...previous.hidden,tree:false}}));}
  });
  const save=()=>{try{workspaceStorage().setItem(storageKey(),JSON.stringify(layout()));}catch{/* Layout remains usable without storage. */}};
  createEffect(on(() => props.inspectorRequest, request => {
    if (request) {
      closeNavigation();
      setFocused(false);
      if (narrow()) setCompactInspector(true);
      else { setLayout(previous => ({...previous,hidden:{...previous.hidden,inspector:false}})); save(); }
    }
  }));
  createEffect(on(() => props.inspectorCloseRequest, request => {
    if (request) {
      setCompactInspector(false);
      setLayout(previous => ({...previous,hidden:{...previous.hidden,inspector:true}})); save();
    }
  }));
  createEffect(() => props.onInspectorVisibility?.(!hidden('inspector')&&!(merged()&&props.mergedMainActive)));
  function toggle(id:StudioPanel){
    if (narrow() && id === 'inspector') {
      const show = hidden(id);
      setFocused(false);
      closeNavigation();
      setCompactInspector(show);
      return;
    }
    if (narrow() && (id === 'rail' || id === 'tree')) {
      const show = hidden(id);
      setFocused(false);
      setNavigationOpen(show);
      if (show && root) root.scrollTop = 0;
      return;
    }
    if(focused()){setFocused(false);setLayout(previous=>({...previous,hidden:{rail:true,tree:true,inspector:true,dock:true,tabs:true}}));}
    setLayout(previous=>({...previous,hidden:{...previous.hidden,[id]:!previous.hidden[id]}}));save();
  }
  function bounds(id:ResizablePanel){
    const d=dimensions(),{width,height}=viewport();
    if(id==='tree')return [180,Math.max(180,Math.min(460,width-d.rail-sizing.treeReserve(d.inspector,!hidden('inspector'))-mainMinimum())),width];
    if(id==='inspector'){
      const points=anchors();return [points[0],points[points.length-1],width];
    }
    return [100,Math.max(100,Math.min(height*.5,height-280)),height];
  }
  function resize(id:ResizablePanel,pixels:number){
    const [min,max,total]=bounds(id);
    setLayout(previous=>({...previous,sizes:{...previous.sizes,[id]:Math.max(min,Math.min(max,pixels))/total}}));
    // Give an explicit left-pane resize priority over the saved right-pane width.
    if(id==='tree'&&sizing.shrinkInspectorOnTreeResize&&!hidden('inspector')&&!merged()){
      const available=viewport().width-dimensions().rail-Math.max(min,Math.min(max,pixels))-mainMinimum();
      setLayout(previous=>({...previous,sizes:{...previous.sizes,inspector:Math.min(previous.sizes.inspector,available/total)}}));
    }
  }
  function moveDivider(event: MouseEvent) {
    if (!dragging || ('pointerId' in event && dragging.pointerId !== event.pointerId)) return;
    const {id, start, size} = dragging;
    const delta = (id === 'dock' ? event.clientY : event.clientX) - start;
    const raw = size + delta * (id === 'tree' ? 1 : -1);
    if (raw === dragging.raw) return;
    const now = performance.now();
    dragging.velocity = (raw - dragging.raw) / Math.max(1, now - dragging.time);
    dragging.raw = raw;
    dragging.time = now;
    if (id === 'inspector') {
      const [min, max] = bounds(id);
      dragging.handle.dataset.drop = snapInspector(raw, 0, anchors()) === max ? 'expand' : 'split';
      setDrawerLiveWidth(rubberWidth(raw, min, max));
    } else resize(id, raw);
  }
  function releaseDivider(event: MouseEvent) {
    if (!dragging || event.button !== 0 || ('pointerId' in event && dragging.pointerId !== event.pointerId)) return;
    // A fast drag can release beyond the last coalesced pointermove.
    moveDivider(event);
    finishDrag();
  }
  function finishDrag(cancel=false){
    if(!dragging)return;
    const last=dragging;dragging=undefined;
    delete last.handle.dataset.drop;
    if(cancel)setLayout(previous=>({...previous,sizes:{...previous.sizes,[last.id]:last.prior,...(last.id==='tree'?{inspector:last.priorInspector}:{})}}));
    if(last.handle.hasPointerCapture(last.pointerId))last.handle.releasePointerCapture(last.pointerId);
    delete document.body.dataset.studioResizing;
    if(last.id==='inspector'){
      if(cancel){stopSpring();setDrawerLiveWidth(null);}else {const velocity=performance.now()-last.time>100?0:last.velocity,target=snapInspector(last.raw,velocity,anchors());settleDrawer(target,target===last.raw?0:velocity);}
    }else if(!cancel)save();
  }
  const divider=(id:ResizablePanel)=>(
    <div class={`studio-divider studio-divider-${id}`} role="separator" tabindex="0"
      hidden={hidden(id)} aria-label={`调整${studioPanels[id]}${id==='dock'?'高度':'宽度'}`}
      aria-orientation={id==='dock'?'horizontal':'vertical'} aria-controls={`studio-${id}`}
      aria-valuemin={Math.round(bounds(id)[0])} aria-valuemax={Math.round(bounds(id)[1])} aria-valuenow={Math.round(id==='inspector'?drawerWidth():dimensions()[id])}
      title={id === 'inspector' ? '向左拖动展开为完整界面，向右拖动恢复分栏。双击重置，方向键微调，Enter 收起' : '拖动调整比例，双击重置，方向键微调，Enter 收起'}
      onPointerDown={event=>{if(event.button!==0)return;event.preventDefault();event.currentTarget.focus();const size=id==='inspector'?drawerWidth():dimensions()[id];stopSpring();dragging={id,start:id==='dock'?event.clientY:event.clientX,size,raw:size,velocity:0,time:performance.now(),prior:layout().sizes[id],priorInspector:layout().sizes.inspector,handle:event.currentTarget,pointerId:event.pointerId};event.currentTarget.setPointerCapture(event.pointerId);document.body.dataset.studioResizing=id==='dock'?'row':'column';}}
      onPointerMove={moveDivider}
      onPointerCancel={event=>{if (dragging?.pointerId === event.pointerId) finishDrag(true);}}
      onLostPointerCapture={event=>{if (dragging?.pointerId === event.pointerId) finishDrag();}}
      onDblClick={()=>{if(id==='inspector'){settleDrawer(snapInspector(defaults().sizes.inspector*viewport().width,0,anchors()));return;}setLayout(previous=>({...previous,sizes:{...previous.sizes,[id]:defaults().sizes[id]}}));save();}}
      onKeyDown={event=>{
        if(event.key==='Enter'){event.preventDefault();toggle(id);menu.querySelector('summary')?.focus();return;}
        const delta:Record<string,number>=id==='dock'?{ArrowUp:16,ArrowDown:-16}:id==='tree'?{ArrowRight:16,ArrowLeft:-16}:{ArrowLeft:16,ArrowRight:-16};
        if(!(event.key in delta)&&!['Home','End'].includes(event.key))return;
        event.preventDefault();
        if (id === 'inspector') {
          if (event.key === 'Home') settleDrawer(anchors()[0]);
          else if (event.key === 'End' || (event.key === 'ArrowLeft' && drawerWidth() >= splitLimit())) settleDrawer(maxWidth());
          else settleDrawer(Math.max(anchors()[0], Math.min(splitLimit(), drawerWidth()+delta[event.key])));
          return;
        }
        resize(id,event.key==='Home'?bounds(id)[0]:event.key==='End'?bounds(id)[1]:dimensions()[id]+delta[event.key]);
        save();
      }} />
  );
  let inspectorPicker: HTMLDivElement | undefined;
  let inspectorPickerTrigger: HTMLButtonElement | undefined;
  let inspectorPickerLeaveTimer: number | undefined;
  const [inspectorPickerOpen, setInspectorPickerOpen] = createSignal(false);
  const [inspectorPickerPinned, setInspectorPickerPinned] = createSignal(false);
  const [tabQuery, setTabQuery] = createSignal('');
  const showTabSearch = () => (props.inspectorTabs?.length || 0) >= 6;
  const matchingTabs = createMemo(() => {
    const tabs = props.inspectorTabs || [];
    const query = showTabSearch() && tabQuery().trim().toLocaleLowerCase();
    return query ? tabs.filter(tab => [tab.label,tab.title].some(text => text?.toLocaleLowerCase().includes(query))) : tabs;
  });
  const cancelInspectorPickerLeave = () => clearTimeout(inspectorPickerLeaveTimer);
  onCleanup(cancelInspectorPickerLeave);
  function closeInspectorPicker(returnFocus = false) {
    cancelInspectorPickerLeave();
    setInspectorPickerOpen(false);
    setInspectorPickerPinned(false);
    setTabQuery('');
    if (returnFocus) inspectorPickerTrigger?.focus();
  }
  onMount(()=>{
    if (installedOwner) {
      const change = (e: Event) => setDark((e as CustomEvent).detail === true);
      window.addEventListener('tcode:workspace-tone', change);
      onCleanup(() => window.removeEventListener('tcode:workspace-tone', change));
    }
    const observer=new ResizeObserver(()=>{finishDrag(true);stopSpring();setDrawerLiveWidth(null);setViewport({width:root.clientWidth,height:root.clientHeight});});observer.observe(root);
    const blur=()=>finishDrag(true);
    const key=(event:KeyboardEvent)=>{
      if(event.key!=='Escape' || event.defaultPrevented || document.querySelector('dialog[open]')) return;
      finishDrag(true);
      if (inspectorPickerOpen()) return closeInspectorPicker();
      if (menu.open) { menu.open=false; menu.querySelector('summary')?.focus(); return; }
      if (noticeMenu?.open) { noticeMenu.open=false; noticeMenu.querySelector('summary')?.focus(); return; }
      if (navigationOpen()) { closeNavigation(); root.querySelector<HTMLButtonElement>('.studio-nav-toggle')?.focus(); }
    };
    const click = (event: MouseEvent) => {
      // "More" and "later" remove their own trigger before the click bubbles.
      const path = event.composedPath();
      if (!path.includes(menu)) menu.open = false;
      if (noticeMenu && !path.includes(noticeMenu)) noticeMenu.open = false;
    };
    const dismissPicker = (event: PointerEvent) => {
      if (inspectorPickerOpen() && !inspectorPicker?.contains(event.target as Node)) closeInspectorPicker();
    };
    // Quoting from a panel should restore the chat before its editor receives focus.
    const revealChat = () => {
      if (!narrow()) return;
      closeNavigation();
      setCompactInspector(false);
    };
    window.addEventListener('tcode-focus-composer', revealChat, true);
    onCleanup(() => window.removeEventListener('tcode-focus-composer', revealChat, true));
    document.addEventListener('pointerdown', dismissPicker);
    onCleanup(() => document.removeEventListener('pointerdown', dismissPicker));
    window.addEventListener('pointerup',releaseDivider,true);window.addEventListener('mouseup',releaseDivider,true);
    window.addEventListener('blur',blur);window.addEventListener('keydown',key);document.addEventListener('click',click);
    onCleanup(()=>{observer.disconnect();finishDrag(true);stopSpring();window.removeEventListener('pointerup',releaseDivider,true);window.removeEventListener('mouseup',releaseDivider,true);window.removeEventListener('blur',blur);window.removeEventListener('keydown',key);document.removeEventListener('click',click);});
  });
  const Frame = (slot: {children: JSX.Element}) => (
    <div ref={root} class="studio-shell" data-installed={!!installedOwner || undefined} data-remote={props.remoteActive || undefined} classList={{'studio-layout-motion':layoutMotion()}} data-tone={dark()?'dark':'light'} data-nav={!hidden('tree') && !narrow()} data-merged={merged()} data-merged-main={merged()&&props.mergedMainActive} data-drawer-overlay={!hidden('inspector')&&drawerWidth()>reservedWidth()+1} data-focus={focused()} data-page={props.page} style={{'--studio-drawer-width':`${drawerWidth()}px`,'--studio-rail':`${dimensions().rail}px`,'--studio-tree':`${hidden('tree')?0:dimensions().tree}px`,'--studio-inspector':`${reservedWidth()}px`,'--studio-dock':`${dimensions().dock}px`}}>
      <a class="studio-skip" href="#studio-main">跳到主工作区</a>
      {slot.children}
    </div>
  );
  const Brand = () => (
    <button type="button" class="studio-brand" onClick={() => {
      setCompactInspector(false);
      if (merged()) props.companionBar.onMain();
      if (props.remoteActive) props.remotePages?.open('console'); else props.onNavigate('console');
      closeNavigation();
    }} aria-label="返回主聊天" data-hint="BenchThread · 返回主聊天">
      <BenchThreadMark/>
      <b>BenchThread</b>
    </button>
  );
  const Notices = () => {
    type Category = 'review' | 'running' | 'receipts';
    const [open, setOpen] = createSignal(false);
    const [chosen, choose] = createSignal<Category>();
    const [receipts, setReceipts] = createSignal(0);
    const review = createMemo(() => visibleNotices().filter(n => n.kind === 'review'));
    const running = createMemo(() => visibleNotices().filter(n => n.kind !== 'review'));
    const total = () => visibleNotices().length + receipts();
    const available = () => props.notices.length + receipts() > 0;
    const categories = [
      { key: 'review', label: '待处理', count: () => review().length },
      { key: 'running', label: '运行中', count: () => running().length },
      { key: 'receipts', label: '回执', count: receipts },
    ] as const;
    // An empty category with hidden rows must still be reachable from receipts.
    const hasItems = (key: Category) => key === 'receipts' ? receipts() > 0
      : props.notices.some(n => (n.kind === 'review') === (key === 'review'));
    const active = () => categories.find(c => c.key === chosen() && hasItems(c.key))?.key
      || categories.find(c => c.count())?.key || categories.find(c => hasItems(c.key))?.key;
    const current = () => active() === 'review' ? review() : running();
    const close = () => { noticeMenu.open = false; };
    createEffect(() => { if (!available() && noticeMenu) close(); });
    createEffect(on(() => [props.workspace, props.identity], close, {defer:true}));
    function toggle() {
      // Don't switch category out from under someone reading a receipt.
      if (noticeMenu.open) choose(active());
      else choose(undefined);
      setOpen(noticeMenu.open);
    }
    return <><span class="sr-only" role="status" aria-atomic="true">{total() ? `运行提醒 ${total()} 项，待处理 ${review().length} 项` : ''}</span>
    <details ref={noticeMenu} class="studio-notices" onToggle={toggle}
      data-review={review().length > 0} hidden={!available()}>
      <summary aria-label={`运行提醒，共 ${total()} 项，其中待处理 ${review().length} 项，任务回执 ${receipts()} 项${hiddenCount() ? '，另有 ' + hiddenCount() + ' 项已隐藏' : ''}`} data-hint={total() ? '运行提醒' : '恢复已隐藏的提醒'}>
        <StudioGlyph name="bell" size={17}/>
        <Show when={total() > 0}><span aria-hidden="true">{total() > 99 ? '99+' : total()}</span></Show>
      </summary>
      <div class="studio-notices-menu" role="region" aria-label="运行提醒">
        <div class="notice-kinds" role="group" aria-label="提醒分类">
          <For each={categories}>{tab =>
            <button type="button" class="notice-kind" data-kind={tab.key} aria-pressed={active() === tab.key}
              disabled={!hasItems(tab.key)} onClick={() => choose(tab.key)}>{tab.label}<span>{tab.count() || (hasItems(tab.key) ? '已隐藏' : 0)}</span></button>
          }</For>
          <button type="button" class="notice-close" aria-label="关闭运行提醒" onClick={() => {
            close(); noticeMenu.querySelector('summary')?.focus();
          }}><StudioGlyph name="close" size={16}/></button>
        </div>
        <Show when={open() && active() !== 'receipts' && current().length && active()} keyed>{_kind =>
          <NoticeList label={props.workspace ? '当前工作区' : '当前账号'} items={current()} keyOf={noticeKey}
            searchText={n => [n.reason, n.title, n.externalId, n.runtimeId].join(' ')}>
            {n => <div class="notice-line">
              <button type="button" class="notice-link" data-hint={[n.reason,n.title].filter(Boolean).join(' · ')}
                onClick={() => { close(); props.onNoticeSelect(n); }}>
                <StudioGlyph name={n.page} size={17}/>
                <span class="notice-title">{n.reason || n.title}</span>
                <small>{n.reason ? n.externalId : n.kind==='review' ? (n.page==='review' ? '审核' : '提案') : n.kind==='workflow' ? '流程' : '任务'}</small>
              </button>
              <button type="button" class="notice-hide" aria-label={'隐藏提醒：'+n.title} data-hint="仅隐藏提醒，不改变任务状态"
                onClick={() => {
                  hideNotice(n);
                  noticeMenu.querySelector<HTMLButtonElement>('.notice-unhide')?.focus();
                }}><StudioGlyph name="close" size={15}/></button>
            </div>}
          </NoticeList>}
        </Show>
        {props.completionNotices?.(setReceipts, close, () => open() && active() === 'receipts')}
        <Show when={active() !== 'receipts' && hiddenCount() > 0}>
          <button type="button" class="notice-unhide" onClick={() => {
            restoreNotices();
            noticeMenu.querySelector<HTMLButtonElement>('.notice-kind[aria-pressed=true]')?.focus();
          }}>恢复已隐藏的 {hiddenCount()} 条提醒</button>
        </Show>
      </div>
    </details></>;
  };
  const FocusButton = () => (
    <button type="button" class="studio-focus-button" aria-pressed={focused()} onClick={()=>setFocused(!focused())}
      data-hint="" aria-label={focused()?'退出专注':'专注模式'}><StudioGlyph name="focus"/></button>
  );
  const OpenedTabs = () => (
    <div ref={inspectorPicker} class="studio-inspector-toggle-wrap"
      onPointerEnter={event=>{
        if (event.pointerType !== 'mouse') return;
        cancelInspectorPickerLeave();
        setInspectorPickerOpen(true);
      }}
      onPointerLeave={()=>{
        cancelInspectorPickerLeave();
        if (inspectorPickerPinned() || document.activeElement?.closest('.studio-open-tabs-picker')) return;
        inspectorPickerLeaveTimer = window.setTimeout(() => closeInspectorPicker(), 240);
      }}
      onKeyDown={event=>{
        if (event.isComposing || event.altKey || event.metaKey || event.ctrlKey) return;
        if (event.key === 'Escape' && inspectorPickerOpen()) {
          event.preventDefault(); event.stopPropagation(); closeInspectorPicker(true); return;
        }
        const search = event.target instanceof HTMLInputElement;
        if (search && event.key === 'Enter') {
          event.preventDefault();
          event.currentTarget.querySelector<HTMLButtonElement>('.studio-tab-options button')?.click();
          return;
        }
        if (!['ArrowUp','ArrowDown','Home','End'].includes(event.key) || (search && ['Home','End'].includes(event.key))) return;
        event.preventDefault();
        setInspectorPickerOpen(true);
        setInspectorPickerPinned(true);
        const items = [...event.currentTarget.querySelectorAll<HTMLButtonElement>('.studio-tab-options button')];
        const index = items.indexOf(event.target as HTMLButtonElement);
        const next = event.key === 'Home' ? 0 : event.key === 'End' ? items.length - 1 :
          event.key === 'ArrowUp' ? (index <= 0 ? items.length - 1 : index - 1) : (index + 1) % items.length;
        items[next]?.focus();
      }}
      onFocusOut={event=>{if (!event.currentTarget.contains(event.relatedTarget as Node | null)) closeInspectorPicker();}}>
      <button ref={inspectorPickerTrigger} type="button" class="studio-inspector-toggle"
        aria-label={`已打开的标签页，${props.inspectorTabs?.length || 0} 个`}
        aria-expanded={inspectorPickerOpen()} aria-controls={inspectorPickerOpen() ? 'studio-open-tabs-picker' : undefined}
        onClick={()=>{
          cancelInspectorPickerLeave();
          if (inspectorPickerPinned()) closeInspectorPicker();
          else {
            setInspectorPickerPinned(true); setInspectorPickerOpen(true);
            inspectorPicker?.querySelector<HTMLInputElement>('input')?.focus();
          }
        }}><StudioGlyph name="layers"/><span>{props.inspectorTabs?.length || 0}</span></button>
      <Show when={inspectorPickerOpen()}>
        <div class="studio-open-tabs-anchor">
          <div id="studio-open-tabs-picker" class="studio-open-tabs-picker" role="group" aria-label="已打开的标签页">
            <b>已打开的标签页</b>
            <Show when={showTabSearch()}><input aria-label="搜索已打开的标签页" type="search" value={tabQuery()}
              placeholder="搜索标签页" onInput={event => setTabQuery(event.currentTarget.value)}/></Show>
            <div class="studio-tab-options">
            <For each={matchingTabs()}>{tab=>{
              const active = () => !hidden('inspector') && tab.id === props.activeInspectorTab;
              return <button type="button" title={tab.title || tab.label} aria-current={active() ? 'true' : undefined}
                onClick={() => {
                  props.onInspectorTabSelect?.(tab.id);
                  closeInspectorPicker(true);
                }}>
                <StudioGlyph name={tabGlyph(tab.id)} size={16}/><span>{tab.label}</span><Show when={active()}><StudioGlyph name="check" size={15}/></Show>
              </button>;
            }}</For>
            <Show when={!matchingTabs().length}><p role="status">{props.inspectorTabs?.length ? '没有匹配的标签页' : '暂无打开的标签页'}</p></Show>
            </div>
            <Show when={!hidden('inspector')}><button type="button" class="studio-open-tabs-hide"
              onClick={()=>{toggle('inspector');closeInspectorPicker(true);}}>隐藏右侧面板</button></Show>
          </div>
        </div>
      </Show>
    </div>
  );
  const LayoutMenu = (slot: {device: string}) => (
    <details ref={menu} class="studio-layout-menu"><summary aria-label="布局与面板" data-hint=""><StudioGlyph name="layout"/></summary><div>
      <b>显示区域</b><For each={(Object.keys(studioPanels) as StudioPanel[]).filter(id=>!narrow()||id!=='rail')}>{id=><label><input type="checkbox" checked={!hidden(id)} onChange={()=>toggle(id)}/>{studioPanels[id]}</label>}</For>
      <Show when={!narrow()}><p>拖动边界或用方向键调整，双击重置。</p></Show>
      <button onClick={()=>{setLayout(defaults());setFocused(false);save();}}>恢复默认布局</button>
      <small>固定工具与布局按账号保存在{slot.device}</small>
    </div></details>
  );
  let featureGroup: HTMLDetailsElement | undefined;
  const GroupButton = (slot: {group: ReturnType<typeof activity>}) => (
    <button data-hint="" aria-label={slot.group} aria-current={activity()===slot.group?'page':undefined} onClick={()=>{
      if(slot.group==='设置'){props.onNavigate('settings');return;}
      if (props.remoteActive) selectSiteGroup(slot.group); else setActivity(slot.group);
      setFocused(false);
      if (featureGroup) {
        featureGroup.open = true;
        featureGroup.parentElement?.scrollTo({top:0});
        if (narrow()) featureGroup.closest('.studio-explorer')?.scrollTo({top:0});
      }
      const target=!props.remoteActive && settingsMode()?pages.find(item=>item.group===slot.group)?.id:null;
      if(target)props.onNavigate(target);
      if (!narrow()) {setLayout(previous=>({...previous,hidden:{...previous.hidden,tree:false}}));save();}
    }}><StudioGlyph name={slot.group} size={19}/><span class="studio-group-label">{slot.group}</span></button>
  );
  const pinned = createMemo(() => layout().pinnedPages.flatMap(id => pages.filter(page => page.id === id)));
  const togglePin = (id: StudioPage) => {
    setLayout(previous => ({
      ...previous,
      pinnedPages: previous.pinnedPages.includes(id)
        ? previous.pinnedPages.filter(page => page !== id)
        : [...previous.pinnedPages, id],
    }));
    save();
  };
  const openFeature = (id: StudioPage) => {
    if (props.remoteActive) {
      if (!unavailable(id)) { props.remotePages?.open(id); closeNavigation(); }
      return;
    }
    closeNavigation();
    props.onNavigate(id);
  };
  const FeatureList = () => (
    <nav class="studio-resource-nav" aria-label="功能导航"><details ref={featureGroup} open><summary>{activity()}<StudioGlyph name="down" size={14}/></summary>
      <Show when={pinned().length}>
        <div class="studio-pinned" role="group" aria-label="常用工具">
          <For each={pinned()}>{item =>
            <button type="button" aria-current={selectedFeature()===item.id?'page':undefined}
              aria-disabled={unavailable(item.id) ? 'true' : undefined}
              data-hint={unavailable(item.id) || undefined}
              aria-description={unavailable(item.id) || undefined}
              aria-label={`打开固定的${item.label}`} onClick={() => openFeature(item.id)}>{item.label}</button>
          }</For>
        </div>
      </Show>
      <For each={[activity()]}>{group=><div class="studio-nav-group" data-group={group}>
        <Show when={group === '任务' && props.onOpenTaskBoard}>
          <div class="studio-feature-row">
            <button type="button" aria-haspopup="dialog" aria-description="查看本机和已连接服务器上的异步任务"
              onClick={() => { closeNavigation(); props.onOpenTaskBoard?.(); }}>
              <StudioGlyph name="kanban" size={16}/>全部任务
            </button>
          </div>
        </Show>
        <For each={pages.filter(item=>item.group===group)}>{item=>{
          const count=()=>props.remoteActive ? 0 : props.noticeCounts[item.id as keyof StudioShellProps['noticeCounts']] || 0;
          const isPinned=()=>layout().pinnedPages.includes(item.id);
          const pinLabel=()=>`${isPinned()?'取消固定':'固定'}${item.label}`;
          return <div class="studio-feature-row">
            <button type="button" aria-current={selectedFeature()===item.id?'page':undefined}
              aria-disabled={unavailable(item.id) ? 'true' : undefined}
              data-hint={unavailable(item.id) || undefined}
              aria-description={unavailable(item.id) || undefined}
              aria-label={`${item.label}${count()?`，${count()} 项提醒`:''}`} onClick={()=>openFeature(item.id)}>
              <StudioGlyph name={item.id} size={16}/>{item.label}<Show when={count()>0}><strong class="studio-nav-count">{count()}</strong></Show>
            </button>
            <button type="button" class="studio-pin" data-hint="" aria-label={pinLabel()}
              aria-pressed={isPinned()} disabled={!!unavailable(item.id)} onClick={() => togglePin(item.id)}>
              <svg width="15" height="15" viewBox="0 0 24 24" fill={isPinned()?'currentColor':'none'} stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                <path d="m15 3 6 6-2 1-5 5v4l-9-9h4l5-5zM9.5 14.5 3 21"/>
              </svg>
            </button>
          </div>;
        }}</For>
        <Show when={group === '扩展'}>
          <Show when={!props.remoteActive}>{props.pluginNavigation}</Show>
          <button type="button" data-testid="skill-center-trigger"
            aria-label={props.remoteActive ? '本站 Skill Center' : `Skill Center，${props.skillCount} 个 Skill`}
            aria-disabled={props.remoteActive && unavailable('console') ? 'true' : undefined}
            data-hint={props.remoteActive && unavailable('console') || undefined}
            onClick={() => {
              if (props.remoteActive) {
                if (unavailable('console')) return;
                props.remotePages?.skills();
              } else props.onOpenSkillCenter();
              closeNavigation();
            }}>
            <StudioGlyph name="skill" size={16}/>Skill Center
            <Show when={!props.remoteActive}><strong class="studio-nav-count">{props.skillCount}</strong></Show>
          </button>
        </Show>
      </div>}</For>
    </details></nav>
  );
  const researchTabs = () => props.page === 'console' && Boolean(props.contextTabs?.length);
  const WorkTabs = () => (
    <nav class="studio-tabs" aria-label={hidden('tabs') && researchTabs() ? '研究会话导航' : '工作标签'}
      data-research={researchTabs()} hidden={hidden('tabs') && !researchTabs()}>
      <For each={hidden('tabs') ? ['console'] as StudioPage[] : opened()}>{id=>{
      const active=()=>props.page===id && (id!=='console' || !props.contextTabs?.length || props.activeContextTab==='task');
      return <div data-active={active()}>
      <button aria-current={active()?'page':undefined} onClick={()=>{props.onNavigate(id);if(id==='console')props.onContextTabSelect?.('task');}}>{studioPages.find(p=>p.id===id)?.label}</button>
      <Show when={id!=='console'}><button aria-label={`关闭${studioPages.find(p=>p.id===id)?.label}标签`} onClick={()=>{setOpened(previous=>previous.filter(value=>value!==id));if(props.page===id)props.onNavigate('console');}}>×</button></Show>
    </div>}}</For><Show when={props.page==='console'}><For each={props.contextTabs || []}>{tab=><div data-active={props.activeContextTab===tab.id}>
      <button aria-current={props.activeContextTab===tab.id?'page':undefined} onClick={()=>props.onContextTabSelect?.(tab.id)}>{tab.label}</button>
    </div>}</For></Show>
      <Show when={researchTabs() && props.onRelatedSessions}>
        <button class="session-related" type="button" aria-haspopup="dialog" onClick={props.onRelatedSessions}>
          同课题会话 <b>{props.relatedSessionCount}</b>
        </button>
      </Show>
    </nav>
  );
  const Dock = () => (
    <section id="studio-dock" class="studio-execution" hidden={hidden('dock')} aria-label="底部执行区"><header><nav><For each={studioPages.filter(p=>['jobs','review','workflow','subagents'].includes(p.id))}>{item=><button onClick={()=>props.onNavigate(item.id)}>{item.label}</button>}</For></nav><button aria-label="收起执行区" onClick={()=>toggle('dock')}>×</button></header><div>{props.dock}</div></section>
  );
  const expandInspector = () => {
    if (narrow() || hidden('inspector')) return;
    const points = anchors();
    settleDrawer(points[points.length - 1]);
  };
  return { Frame, Brand, Notices, dark, toggleTheme, expandInspector, FocusButton, OpenedTabs, LayoutMenu, GroupButton, FeatureList, WorkTabs, Dock,
    narrow, hidden, toggle, focused, settingsMode, activeTitle, activity, layout, setLayout, save, divider };
}
