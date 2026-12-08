import { Show, createEffect, createMemo, createSignal, onCleanup, onMount, untrack, type Accessor } from 'solid-js';
import { useClientPlatform } from '../clientPlatform';
import { browserLiveStore, type BrowserLiveSession } from '../stores/browserLive';

export type BrowserLivePanelProps = {
  parentSessionId: string;
  workspaceId: string;
  running: boolean;
};

const terminalBrowserStatuses = new Set(['closed', 'idle_timeout', 'stopped']);

const statusLabel = (status: string, connected: boolean) => {
  const normalizedStatus = String(status || '').trim().toLowerCase();
  if (!connected && !terminalBrowserStatuses.has(normalizedStatus)) return '正在连接';
  switch (normalizedStatus) {
    case 'starting': return '正在启动';
    case 'running': return '正在操作';
    case 'paused': return '等待确认';
    case 'ready': return '实时';
    case 'closed': return '已关闭';
    case 'idle_timeout': return '空闲结束';
    case 'stopped': return '已停止';
    case 'error': return '异常';
    default: return status || '等待画面';
  }
};

export function createBrowserTask(props: BrowserLivePanelProps, keepActive?: (item: BrowserLiveSession) => boolean) {
  return createMemo(() => browserLiveStore.activeForParent(
    props.parentSessionId,
    item => !terminalBrowserStatuses.has(item.status.trim().toLowerCase())
      && ((props.running && !item.previousTurn) || !!keepActive?.(item)),
  ) || undefined);
}

export function createBrowserObservation(
  active: Accessor<BrowserLiveSession | undefined>,
  effectiveWorkspaceId: Accessor<string>,
  options?: {
    onConnect?: () => void;
    onState?: (state: { desktop_browser?: boolean }, previousStatus: string, status: string) => boolean;
  },
) {
  const [frameUrl, setFrameUrl] = createSignal('');
  const [connected, setConnected] = createSignal(false);
  const [connectionError, setConnectionError] = createSignal('');
  const [controlMode, setControlMode] = createSignal<'agent' | 'human' | 'paused'>('agent');
  const [pendingConfirmation, setPendingConfirmation] = createSignal<{ action?: string; summary?: string } | null>(null);
  let liveSocket: WebSocket | null = null;
  const connectionKey = createMemo(() => {
    const item = active();
    const workspaceId = effectiveWorkspaceId();
    if (!item || item.key === 'manual' || !workspaceId) return '';
    const status = String(item.status || '').trim().toLowerCase();
    const lifecycle = terminalBrowserStatuses.has(status) ? 'terminal' : 'live';
    return `${item.key}:${workspaceId}:${lifecycle}`;
  });

  const replaceFrame = (blob: Blob) => {
    const next = URL.createObjectURL(blob);
    setFrameUrl((previous) => {
      if (previous) URL.revokeObjectURL(previous);
      return next;
    });
  };

  const clearFrame = () => {
    setFrameUrl((previous) => {
      if (previous) URL.revokeObjectURL(previous);
      return '';
    });
  };

  const sendControl = (payload: Record<string, unknown>) => {
    if (liveSocket?.readyState !== WebSocket.OPEN) return;
    liveSocket.send(JSON.stringify(payload));
  };

  createEffect(() => {
    const key = connectionKey();
    // Only the stable connection key should restart this effect. Browser state
    // updates replace the active session object on every frame; tracking that
    // object here would close the socket after the JSON metadata arrives and
    // before the following binary JPEG frame can be delivered.
    const item = untrack(active);
    const workspaceId = untrack(effectiveWorkspaceId);
    if (!key || !item || !workspaceId || item.key === 'manual') return;

    clearFrame();
    setConnected(false);
    setControlMode('agent');
    untrack(() => options?.onConnect?.());
    setConnectionError('');
    if (terminalBrowserStatuses.has(String(item.status || '').trim().toLowerCase())) {
      return;
    }

    let disposed = false;
    let socket: WebSocket | null = null;
    let reconnectTimer: number | undefined;
    let reconnectAttempt = 0;

    const connect = () => {
      if (disposed) return;
      const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      const query = new URLSearchParams({
        browser_session_id: item.browserSessionId,
        workspace_id: workspaceId,
      });
      socket = new WebSocket(`${protocol}//${window.location.host}/ws/browser?${query.toString()}`);
      liveSocket = socket;
      socket.binaryType = 'blob';
      socket.onopen = () => {
        if (disposed) return;
        reconnectAttempt = 0;
        setConnected(true);
        setConnectionError('');
      };
      socket.onmessage = (event) => {
        if (disposed) return;
        if (event.data instanceof Blob) {
          replaceFrame(event.data);
          return;
        }
        try {
          const data = JSON.parse(String(event.data || '{}'));
          if (data.type !== 'browser_state') return;
          const nextStatus = String(data.status || '').trim().toLowerCase();
          if (!options?.onState?.(data, item.status, nextStatus)) {
            setControlMode(['agent', 'human', 'paused'].includes(data.control_mode) ? data.control_mode : 'agent');
          }
          setPendingConfirmation(data.pending_confirmation && typeof data.pending_confirmation === 'object'
            ? data.pending_confirmation
            : null);
          if (terminalBrowserStatuses.has(nextStatus)) {
            clearFrame();
          }
          browserLiveStore.upsert({
            parentSessionId: item.parentSessionId,
            agentSessionId: item.agentSessionId,
            browserSessionId: item.browserSessionId,
            workspaceId,
            status: data.status,
            action: data.action,
            url: data.url,
            title: data.title,
            frameSeq: Number(data.frame_seq || 0),
            error: data.error,
          }, true);
        } catch {
          // Heartbeats and malformed metadata must not interrupt the frame stream.
        }
      };
      socket.onerror = () => {
        if (!disposed) setConnectionError('实时画面连接暂时不可用');
      };
      socket.onclose = () => {
        if (disposed) return;
        setConnected(false);
        socket = null;
        liveSocket = null;
        const latest = browserLiveStore.activeForParent(item.parentSessionId);
        if (latest?.browserSessionId !== item.browserSessionId) return;
        if (terminalBrowserStatuses.has(String(latest.status || '').toLowerCase())) return;
        reconnectAttempt += 1;
        const delay = Math.min(5000, 400 * (2 ** Math.min(reconnectAttempt, 4)));
        reconnectTimer = window.setTimeout(connect, delay);
      };
    };

    connect();
    onCleanup(() => {
      disposed = true;
      if (reconnectTimer !== undefined) window.clearTimeout(reconnectTimer);
      socket?.close();
      if (liveSocket === socket) liveSocket = null;
    });
  });

  onCleanup(() => {
    const current = frameUrl();
    if (current) URL.revokeObjectURL(current);
  });

  return { frameUrl, connected, controlMode, setControlMode, connectionError, setConnectionError, pendingConfirmation, replaceFrame, sendControl };
}

type ObservationBounds = { left: number; top: number; width: number; height: number };
type ObservationRect = { x: number; y: number; width: number; height: number };

export function fitBrowserObservation(rect: ObservationRect, bounds: ObservationBounds, snap = false): ObservationRect {
  const width = Math.min(bounds.width, Math.max(300, rect.width));
  const height = Math.min(bounds.height, Math.max(180, rect.height));
  const position = (value: number, min: number, max: number) => {
    if (snap && value - min <= 24) return min;
    if (snap && max - value <= 24) return max;
    return Math.max(min, Math.min(max, value));
  };
  return {
    x: position(rect.x, bounds.left, bounds.left + bounds.width - width),
    y: position(rect.y, bounds.top, bounds.top + bounds.height - height),
    width,
    height,
  };
}

export function BrowserObservationView(props: {
  item: BrowserLiveSession;
  observation: ReturnType<typeof createBrowserObservation>;
  nativeFrame?: boolean;
  onTakeControl: () => void;
}) {
  const item = () => props.item;
  const terminal = () => terminalBrowserStatuses.has(item().status.trim().toLowerCase());
  const [expanded, setExpanded] = createSignal(false);
  const [bounds, setBounds] = createSignal<ObservationBounds>();
  const [placement, setPlacement] = createSignal<ObservationRect>();
  let gesture: { id: number; x: number; y: number; start: ObservationRect; resize: boolean } | undefined;
  const rect = createMemo(() => {
    const area = bounds();
    if (!area) return;
    if (expanded()) return { x: area.left, y: area.top, width: area.width, height: area.height };
    return fitBrowserObservation(placement() ?? {
      x: area.left + area.width - 420,
      y: area.top + area.height - 390,
      width: 420,
      height: 304,
    }, area);
  });
  onMount(() => {
    const main = document.getElementById('studio-main');
    const measure = () => {
      const region = main?.getBoundingClientRect();
      const left = Math.max(0, region?.left ?? 0);
      const top = Math.max(0, region?.top ?? 0);
      const right = Math.min(window.innerWidth, region?.right ?? window.innerWidth);
      const bottom = Math.min(window.innerHeight, region?.bottom ?? window.innerHeight);
      const next = { left: left + 12, top: top + 12, width: Math.max(1, right - left - 24), height: Math.max(1, bottom - top - 24) };
      const previous = bounds();
      const placed = placement();
      if (previous && placed) {
        const old = fitBrowserObservation(placed, previous);
        const x = old.x === previous.left ? next.left
          : old.x + old.width === previous.left + previous.width ? next.left + next.width - old.width
          : old.x;
        const y = old.y === previous.top ? next.top
          : old.y + old.height === previous.top + previous.height ? next.top + next.height - old.height
          : old.y;
        setPlacement(fitBrowserObservation({ ...old, x, y }, next));
      }
      setBounds(next);
    };
    measure();
    const observer = main && typeof ResizeObserver !== 'undefined' ? new ResizeObserver(measure) : undefined;
    if (main) observer?.observe(main);
    window.addEventListener('resize', measure);
    onCleanup(() => {
      observer?.disconnect();
      window.removeEventListener('resize', measure);
    });
  });
  const update = (start: ObservationRect, dx: number, dy: number, resize: boolean, snap = false) => {
    const area = bounds();
    if (!area) return;
    const next = resize ? { ...start, width: start.width + dx, height: start.height + dy }
      : { ...start, x: start.x + dx, y: start.y + dy };
    setPlacement(fitBrowserObservation(next, area, snap));
  };
  const scaleWindow = (step: number) => {
    const start = rect();
    if (start) update(start, step, Math.round(step * 0.65), true);
  };
  const startGesture = (event: PointerEvent & { currentTarget: HTMLElement }, resize = false) => {
    const start = rect();
    if (event.button !== 0 || !start || expanded() || gesture) return;
    event.preventDefault();
    event.currentTarget.focus();
    event.currentTarget.setPointerCapture(event.pointerId);
    gesture = { id: event.pointerId, x: event.clientX, y: event.clientY, start, resize };
  };
  const moveGesture = (event: PointerEvent, finish = false) => {
    if (!gesture || gesture.id !== event.pointerId) return;
    const dx = event.clientX - gesture.x;
    const dy = event.clientY - gesture.y;
    if (dx || dy) update(gesture.start, dx, dy, gesture.resize, finish && !gesture.resize);
    if (finish) gesture = undefined;
  };
  const cancelGesture = (event: PointerEvent) => {
    if (gesture?.id === event.pointerId) gesture = undefined;
  };
  const adjustWithKeyboard = (event: KeyboardEvent, resize = false) => {
    const start = rect();
    if (!start || expanded()) return;
    const step = event.shiftKey ? 40 : 8;
    const offsets: Record<string, [number, number]> = {
      ArrowLeft: [-step, 0], ArrowRight: [step, 0], ArrowUp: [0, -step], ArrowDown: [0, step],
    };
    const offset = offsets[event.key];
    if (!offset) return;
    event.preventDefault();
    update(start, ...offset, resize);
  };
  return (
    <Show when={!['waiting_login', 'login_interrupted'].includes(item().status)}>
      <Show
        when={!item().hidden}
        fallback={
          <button
            type="button"
            class="fixed bottom-24 right-5 z-[110] inline-flex items-center gap-2 rounded-full border border-[#38bdf8]/45 bg-[#101a20]/95 px-4 py-2 text-xs font-semibold text-[#bdeaff] shadow-[0_16px_40px_rgba(0,0,0,0.4)] backdrop-blur"
            onClick={() => browserLiveStore.setHidden(item().key, false)}
          >
            <span class="h-2 w-2 rounded-full bg-[#38bdf8]" />
            显示浏览器画面
          </button>
        }
      >
        <section
          class={`fixed flex flex-col overflow-hidden rounded-2xl border border-[#31536a] bg-[#0b1115]/98 shadow-[0_24px_70px_rgba(0,0,0,0.58)] ${expanded() ? 'z-[140]' : 'z-[110]'}`}
          style={{
            left: `${rect()?.x ?? 0}px`, top: `${rect()?.y ?? 0}px`,
            width: `${rect()?.width ?? 420}px`, height: `${rect()?.height ?? 304}px`,
            visibility: rect() ? 'visible' : 'hidden',
          }}
          aria-label="浏览器实时观察面板"
        >
          <header class="flex shrink-0 flex-wrap items-start justify-between gap-2 border-b border-[#26313a] px-3 py-2">
            <button type="button"
              class="min-w-0 flex-1 touch-none select-none text-left enabled:cursor-move"
              aria-label="移动浏览器观察窗口"
              title="拖动窗口，或使用方向键移动"
              disabled={expanded()}
              onPointerDown={event => startGesture(event)}
              onPointerMove={event => moveGesture(event)}
              onPointerUp={event => moveGesture(event, true)}
              onLostPointerCapture={cancelGesture}
              onKeyDown={event => adjustWithKeyboard(event)}>
              <span class="flex min-w-0 items-center gap-2 overflow-hidden whitespace-nowrap">
                <span class={`h-2 w-2 shrink-0 rounded-full ${props.observation.connected() ? 'bg-[#7ee787]' : 'bg-[#facc15]'}`} />
                <span class="shrink-0 text-xs font-semibold text-[#e6edf3]">浏览器观察</span>
                <span class="truncate text-[10px] text-[#8ed5ff]">
                  {props.nativeFrame && props.observation.connected() && item().status === 'ready' ? '已更新' : statusLabel(item().status, props.observation.connected())}
                </span>
                <Show when={item().action}>
                  <span class="font-mono text-[10px] text-[#7f8b93]">{item().action}</span>
                </Show>
              </span>
              <span class="mt-1 block truncate text-[11px] text-[#9faeb7]" title={item().url || item().title}>
                {terminal() ? '浏览器会话已结束' : (item().title || item().url || '等待浏览器打开页面')}
              </span>
            </button>
            <div class="flex shrink-0 items-center gap-1">
              <button
                type="button"
                class={`rounded-lg border px-2 py-1 text-[11px] ${props.observation.controlMode() === 'human' ? 'border-[#f1a02b] bg-[#3a2910] text-[#ffd17a]' : 'border-[#3e484f] bg-[#171c20] text-[#b7c7d0]'}`}
                disabled={!props.observation.connected() || terminal()}
                onClick={() => props.onTakeControl()}
              >
                {props.observation.controlMode() === 'human' ? '正在接管控制中' : '接管控制'}
              </button>
              <button
                type="button"
                class="rounded-lg border border-[#3e484f] bg-[#171c20] px-2 py-1 text-[11px] text-[#b7c7d0] hover:bg-[#1d272d]"
                onClick={() => setExpanded((value) => !value)}
              >
                {expanded() ? '还原' : '放大'}
              </button>
              <button
                type="button"
                class="rounded-lg border border-[#3e484f] bg-[#171c20] px-2 py-1 text-[11px] text-[#b7c7d0] hover:bg-[#1d272d]"
                onClick={() => browserLiveStore.setHidden(item().key, true)}
              >
                隐藏
              </button>
            </div>
          </header>

          <div class="relative flex min-h-0 flex-1 items-center justify-center bg-black">
            <Show when={props.observation.pendingConfirmation()}>
              {(confirmation) => (
                <div class="absolute inset-x-2 top-2 z-10 max-h-[calc(100%-1rem)] overflow-auto rounded-xl border border-[#f1a02b]/60 bg-[#241b0d]/95 p-3 text-xs text-[#ffe0a3] shadow-xl">
                  <div class="font-semibold">Agent 请求执行敏感操作</div>
                  <div class="mt-1 break-words text-[#d9c39a]">{confirmation().summary || confirmation().action || '请确认是否继续'}</div>
                  <div class="mt-2 flex gap-2">
                    <button class="rounded-lg bg-[#f1a02b] px-3 py-1 font-semibold text-black" onClick={() => props.observation.sendControl({ action: 'confirm_pending' })}>确认执行</button>
                    <button class="rounded-lg border border-[#6b5a3b] px-3 py-1" onClick={() => props.observation.sendControl({ action: 'reject_pending' })}>拒绝</button>
                  </div>
                </div>
              )}
            </Show>
            <Show
              when={props.observation.frameUrl()}
              fallback={
                <div class="flex flex-col items-center gap-3 px-6 text-center text-sm text-[#7f8b93]">
                  <Show when={!terminal()}>
                    <div class="h-7 w-7 animate-spin rounded-full border-2 border-[#31536a] border-t-[#8ed5ff]" />
                  </Show>
                  <span>{terminal() ? '实时画面已清理' : (props.observation.connectionError() || '正在等待第一帧画面…')}</span>
                </div>
              }
            >
              <img
                src={props.observation.frameUrl()}
                alt="Browser Agent 实时页面"
                class="h-full w-full object-contain outline-none"
              />
            </Show>
          </div>

          <footer class="flex shrink-0 items-center justify-between gap-3 border-t border-[#26313a] px-3 py-1 text-[10px] text-[#6f7d87]">
            <span class="min-w-0 flex-1 truncate" title={terminal() ? '' : item().url}>
              {terminal() ? '会话数据已清理' : (item().url || 'about:blank')}
            </span>
            <span class="shrink-0 font-mono">frame {terminal() ? 0 : item().frameSeq}</span>
            <Show when={!expanded()}>
              <div class="flex shrink-0 items-center gap-1 text-[#b7c7d0]">
                <button type="button" class="h-7 w-7 rounded hover:bg-[#1d272d]" aria-label="缩小浏览器观察窗口"
                  onClick={() => scaleWindow(-48)}>−</button>
                <button type="button" class="h-7 w-7 rounded hover:bg-[#1d272d]" aria-label="放大浏览器观察窗口"
                  onClick={() => scaleWindow(48)}>+</button>
              </div>
              <button type="button" class="-mr-2 flex h-7 w-7 shrink-0 touch-none cursor-se-resize items-center justify-center text-[#9faeb7]"
                aria-label="调整浏览器观察窗口大小" title="拖动缩放，或使用方向键调整大小"
                onPointerDown={event => startGesture(event, true)}
                onPointerMove={event => moveGesture(event)}
                onPointerUp={event => moveGesture(event, true)}
                onLostPointerCapture={cancelGesture}
                onKeyDown={event => adjustWithKeyboard(event)}>
                <span aria-hidden="true" class="h-3 w-3 border-b-2 border-r-2 border-current" />
              </button>
            </Show>
          </footer>
        </section>
      </Show>
    </Show>
  );
}

export default function BrowserLivePanel(props: BrowserLivePanelProps) {
  const NativeBrowser = useClientPlatform().BrowserPanel;
  if (NativeBrowser) return <NativeBrowser {...props}/>;

  const active = createBrowserTask(props);
  const observation = createBrowserObservation(active, () => active()?.workspaceId || props.workspaceId);
  return <Show when={active()}>{item => <>
    <Show when={item().status === 'waiting_login'}>
      <section aria-label="浏览器登录确认" class="rounded-lg border border-current/20 p-3">
        <p role="status">需要登录 {item().title || '目标网站'}，当前读取已暂停。</p>
        <p>请前往 TCode 桌面端处理登录请求。</p>
      </section>
    </Show>
    <Show when={item().status === 'login_interrupted'}>
      <p role="status">原浏览器登录请求已结束，未继续读取。请重新发起读取，需要时会重新请你登录。</p>
    </Show>
    <BrowserObservationView item={item()} observation={observation}
      onTakeControl={() => observation.sendControl({ action: 'set_control', mode: 'human' })}/>
  </>}</Show>;
}
