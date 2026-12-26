import { Show, createEffect, createResource, createSignal, createUniqueId, onCleanup } from 'solid-js';
import {
  AppBridge,
  PostMessageTransport,
  buildAllowAttribute,
} from '@modelcontextprotocol/ext-apps/app-bridge';
import { sanitizeMessageContentBlocks, type McpAppContentBlock } from '../utils/contentBlocks';
import { sessionStore } from '../stores/session';
import { accessLost, watchSiteResult } from '../api/viewAccess';
import { jobResultRequest, openJobApp } from '../api/jobApp';
import { installedOwner, namedSite } from '../siteSession';

type McpAppHostProps = { block: McpAppContentBlock };

type ResourceCsp = {
  connectDomains?: string[];
  resourceDomains?: string[];
  frameDomains?: string[];
  baseUriDomains?: string[];
};

type ResourcePermissions = {
  clipboardWrite?: Record<string, never>;
};

type ResourceMeta = {
  csp?: ResourceCsp;
  permissions?: ResourcePermissions;
  prefersBorder?: boolean;
};

type AppResolution = {
  resource_token: string;
  selections?: Array<Record<string, unknown>>;
  tools?: Array<Record<string, unknown>>;
  resources?: Array<Record<string, unknown>>;
};

type HostedResource = AppResolution & {
  jobPayload?: {tool_input: Record<string,unknown>; tool_result: Record<string,unknown>; contents: unknown[]};
  document: string;
  resourceMeta: ResourceMeta;
};

export const HOST_CSP = "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; connect-src 'none'; media-src data: blob:; frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'";

export function redactToolArguments(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(redactToolArguments);
  if (!value || typeof value !== 'object') return value;
  return Object.fromEntries(Object.entries(value as Record<string, unknown>).map(([key, item]) => [
    key,
    /(?:token|secret|password|authorization|api[_-]?key)/i.test(key)
      ? '[已隐藏]'
      : redactToolArguments(item),
  ]));
}

const safeSources = (value: unknown, allowWebSocket = false): string[] => {
  if (!Array.isArray(value)) return [];
  const pattern = allowWebSocket
    ? /^(?:https|wss):\/\/(?:\*\.)?[A-Za-z0-9.-]+(?::\d+)?\/?$/
    : /^https:\/\/(?:\*\.)?[A-Za-z0-9.-]+(?::\d+)?\/?$/;
  return [...new Set(value.map(String).filter((item) => pattern.test(item)))].slice(0, 32);
};

export function buildHostCsp(meta: ResourceMeta = {}): string {
  const connect = safeSources(meta.csp?.connectDomains, true);
  const resources = safeSources(meta.csp?.resourceDomains);
  const frames = safeSources(meta.csp?.frameDomains);
  const bases = safeSources(meta.csp?.baseUriDomains);
  const sourceList = (base: string[], extra: string[]) => [...base, ...extra].join(' ');
  return [
    "default-src 'none'",
    `script-src ${sourceList(["'unsafe-inline'"], resources)}`,
    `style-src ${sourceList(["'unsafe-inline'"], resources)}`,
    `img-src ${sourceList(['data:', 'blob:'], resources)}`,
    `font-src ${sourceList(['data:'], resources)}`,
    `connect-src ${connect.length ? connect.join(' ') : "'none'"}`,
    `media-src ${sourceList(['data:', 'blob:'], resources)}`,
    `frame-src ${frames.length ? frames.join(' ') : "'none'"}`,
    "object-src 'none'",
    `base-uri ${bases.length ? bases.join(' ') : "'none'"}`,
    "form-action 'none'",
  ].join('; ');
}

export function isolatedDocument(source: string, resourceMeta: ResourceMeta = {}): string {
  const policy = `<meta http-equiv="Content-Security-Policy" content="${buildHostCsp(resourceMeta)}">`;
  if (/<head(?:\s[^>]*)?>/i.test(source)) {
    return source.replace(/<head(?:\s[^>]*)?>/i, (head) => `${head}${policy}`);
  }
  return `<!doctype html><html><head>${policy}</head><body>${source}</body></html>`;
}

const resolveApp = async (block: McpAppContentBlock): Promise<AppResolution> => {
  const response = await fetch('/api/mcp-apps/v1/resolve', {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
    body: JSON.stringify({
      app_id: block.app_id,
      session_id: block.session_id,
      server_name: block.server_name,
      tool_name: block.tool_name,
      resource_uri: block.resource_uri,
    }),
  });
  if (!response.ok) {
    const payload = await response.json().catch(() => ({}));
    const detail = typeof payload.detail === 'string' ? `：${payload.detail}` : '';
    throw new Error(`MCP App 无法恢复访问权限 (${response.status})${detail}`);
  }
  return await response.json() as AppResolution;
};

export default function McpAppHost(props: McpAppHostProps) {
  const [withdrawn, setWithdrawn] = createSignal(false);
  const [opened, setOpened] = createSignal(false);
  const [collapsed, setCollapsed] = createSignal(false);
  const [scale, setScale] = createSignal(1);
  const panelId = createUniqueId();
  let card: HTMLDivElement | undefined;
  // Align only on the user's open action. Late bridge events and pose changes
  // must never pull the reader back to a result they have scrolled past.
  const expand = () => {
    setWithdrawn(false);
    setOpened(true);
    setCollapsed(false);
    requestAnimationFrame(() => {
      if (card?.isConnected && card.clientHeight && !collapsed() && card.closest('[data-chat-timeline]')) {
        card.scrollIntoView({block: 'start', inline: 'nearest'});
      }
    });
  };
  let bridge: AppBridge | undefined;
  let transport: PostMessageTransport | undefined;
  let connectedFrame: HTMLIFrameElement | undefined;
  let bootstrapped: HTMLIFrameElement | undefined;
  let connectedToken = '';
  const [height, setHeight] = createSignal(360);
  const [bridgeError, setBridgeError] = createSignal('');
  const [selectionNotice, setSelectionNotice] = createSignal('');
  type ToolResult = {
    content: Array<Record<string, unknown>>;
    isError?: boolean;
    [key: string]: unknown;
  };
  type PendingToolCall = {
    name: string;
    arguments: Record<string, unknown>;
    resolve: (result: ToolResult) => void;
    reject: (reason: unknown) => void;
  };
  const [pendingToolCall, setPendingToolCall] = createSignal<PendingToolCall | null>(null);
  const lifetime = new AbortController();
  onCleanup(() => lifetime.abort());
  const [resource, { refetch, mutate }] = createResource(
    () => (!props.block.async_task || opened()) && JSON.stringify([props.block.app_id,props.block.session_id,props.block.resource_uri,props.block.async_task]),
    async (): Promise<HostedResource> => {
      if (props.block.async_task) {
        const payload = await openJobApp(props.block, lifetime.signal);
        const item = payload.contents?.[0];
        const html = item?.text ?? (typeof item?.blob === 'string'
          ? new TextDecoder().decode(Uint8Array.from(atob(item.blob), c => c.charCodeAt(0))) : '');
        if (!html) throw new Error('结果服务未提供可显示的界面');
        return {resource_token: props.block.async_task, tools: payload.tools, resources: [{uri: props.block.resource_uri,
          mimeType: props.block.mime_type}], jobPayload: payload, resourceMeta: payload.resourceMeta,
          document: isolatedDocument(html, payload.resourceMeta)};
      }
      const resolution = await resolveApp(props.block);
      const response = await fetch(
        `/api/mcp-apps/v1/resources/${encodeURIComponent(resolution.resource_token)}`,
        { credentials: 'same-origin', headers: { Accept: 'application/json' } },
      );
      if (!response.ok) throw new Error(`MCP App resource unavailable (${response.status})`);
      const payload = await response.json() as {
        contents?: Array<{ text?: string }>;
        resourceMeta?: ResourceMeta;
        resources?: Array<Record<string, unknown>>;
      };
      const text = payload.contents?.find((item) => typeof item.text === 'string')?.text;
      if (!text) throw new Error('MCP App resource did not contain HTML');
      const resourceMeta = payload.resourceMeta || {};
      return {
        ...resolution,
        resources: payload.resources || resolution.resources || [],
        resourceMeta,
        document: isolatedDocument(text, resourceMeta),
      };
    },
  );

  // Reading a pending resource suspends the whole card. Keep the host mounted
  // during the first request so the initial scroll targets the real card.
  const availableResource = () => resource.loading || resource.error ? undefined : resource();
  const viewportLimit = 'min(65dvh, max(160px, calc(100dvh - var(--chat-bottom-clearance, 0px) - 100px)))';

  const connectBridge = async (frame: HTMLIFrameElement) => {
    const hosted = availableResource();
    if (!frame.contentWindow || !hosted) return;
    if (connectedFrame === frame && connectedToken === hosted.resource_token) return;
    pendingToolCall()?.reject(new Error('MCP App 权限已刷新'));
    setPendingToolCall(null);
    if (bridge) await bridge.teardownResource({}).catch(() => undefined);
    if (transport) await transport.close().catch(() => undefined);
    connectedFrame = frame;
    connectedToken = hosted.resource_token;
    try {
      bridge = new AppBridge(
        null,
        { name: 'TCode MCP Apps Host', version: '0.2.0' },
        {
          serverTools: {},
          serverResources: {},
          sandbox: {
            csp: hosted.resourceMeta.csp,
            permissions: hosted.resourceMeta.permissions,
          },
        },
        {
          hostContext: {
            theme: 'light',
            displayMode: 'inline',
            availableDisplayModes: ['inline'],
            locale: document.documentElement.lang || navigator.language || 'zh-CN',
            timeZone: Intl.DateTimeFormat().resolvedOptions().timeZone,
            userAgent: 'TCode Web',
            platform: 'web',
            containerDimensions: {
              maxHeight: 1200,
              maxWidth: frame.clientWidth || 960,
            },
          },
        },
      );
      bridge.onsizechange = ({ height: requested }) => {
        if (Number.isFinite(requested)) {
          setHeight(Math.max(160, Math.min(Number(requested), 1200)));
        }
      };
      bridge.onlistresources = async () => ({ resources: hosted.resources || [] }) as any;
      bridge.onreadresource = async (params) => {
        if (hosted.jobPayload) {
          if (params.uri !== props.block.resource_uri) throw new Error('只能读取当前结果界面');
          return {contents: hosted.jobPayload.contents} as any;
        }
        const response = await fetch(
          `/api/mcp-apps/v1/resources/${encodeURIComponent(hosted.resource_token)}/read`,
          {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
            body: JSON.stringify({ uri: params.uri }),
          },
        );
        const result = await response.json().catch(() => ({}));
        if (!response.ok) {
          throw new Error(String(result.detail || `MCP App 资源读取失败 (${response.status})`));
        }
        return result as any;
      };
      bridge.oncalltool = async (params) => {
        if (hosted.jobPayload && !hosted.tools?.some(t => t.name === params.name)) throw new Error('此操作未获结果界面授权');
        if (namedSite && hosted.jobPayload && /^exec-[a-f0-9]{32}$/.test(props.block.async_task || '')) {
          // Opening the result authorizes only its own read-only viewer. The
          // station checks the task, command, current membership and inputs again.
          const args = params.arguments || {};
          if (!args.job_id || args.job_id !== hosted.jobPayload.tool_input.job_id || frame !== connectedFrame
              || sessionStore.currentSessionId() !== props.block.session_id || collapsed()) {
            throw new Error('请在原任务中打开交互结果');
          }
          const response = await jobResultRequest(props.block, {name: params.name, arguments: args});
          if (!response.ok) throw new Error('暂时无法读取结果，请重新打开或查看结果文件');
          return await response.json();
        }
        if (pendingToolCall()) {
          throw new Error('已有 MCP App 工具调用等待确认');
        }
        return await new Promise<ToolResult>((resolve, reject) => {
          setPendingToolCall({
            name: String(params.name || ''),
            arguments: params.arguments && typeof params.arguments === 'object'
              ? params.arguments as Record<string, unknown>
              : {},
            resolve,
            reject,
          });
        }) as any;
      };
      bridge.oninitialized = () => {
        void bridge?.sendToolInput({ arguments: hosted.jobPayload?.tool_input || props.block.tool_input });
        void bridge?.sendToolResult(
          {content: [], ...(hosted.jobPayload?.tool_result || props.block.tool_result), tcode_selections: hosted.selections || []} as Parameters<AppBridge['sendToolResult']>[0],
        );
      };
      transport = new PostMessageTransport(frame.contentWindow, frame.contentWindow);
      await bridge.connect(transport);
    } catch (error) {
      setBridgeError(error instanceof Error ? error.message : 'MCP App bridge failed');
    }
  };

  function disconnect() {
    pendingToolCall()?.reject(new Error('MCP App 已关闭'));
    setPendingToolCall(null);
    if (bridge) void bridge.teardownResource({}).catch(() => undefined);
    if (transport) void transport.close().catch(() => undefined);
    bridge = transport = connectedFrame = bootstrapped = undefined;
    connectedToken = '';
  }
  onCleanup(disconnect);
  createEffect(() => {
    const hosted = opened() && namedSite && availableResource();
    if (!hosted || !hosted.jobPayload) return;
    onCleanup(watchSiteResult(hosted.resource_token, () => {
      disconnect();
      setSelectionNotice('');
      setBridgeError('');
      setWithdrawn(true);
      setOpened(false);
      mutate(undefined);
    }));
  });

  const rejectToolCall = () => {
    const pending = pendingToolCall();
    if (!pending) return;
    setPendingToolCall(null);
    pending.resolve({
      content: [{ type: 'text', text: '用户拒绝了 MCP App 工具调用' }],
      isError: true,
    });
  };

  const allowToolCall = async () => {
    const pending = pendingToolCall();
    const hosted = availableResource();
    if (!pending || !hosted) return;
    setPendingToolCall(null);
    try {
      const response = hosted.jobPayload ? await jobResultRequest(props.block, { name: pending.name, arguments: pending.arguments }) : await fetch(
        `/api/mcp-apps/v1/tools/${encodeURIComponent(hosted.resource_token)}/call`,
        {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
          body: JSON.stringify({ name: pending.name, arguments: pending.arguments }),
        },
      );
      const result = await response.json().catch(() => ({}));
      if (!response.ok) {
        throw new Error(String(result.detail || `MCP App 工具调用失败 (${response.status})`));
      }
      if (result.tcode_selection) {
        const selection = result.tcode_selection;
        setSelectionNotice(selection.fallback || '选择已写入当前会话');
        const messages = sessionStore.currentSessionId() === props.block.session_id
          ? sessionStore.messages()
          : sessionStore.sessions().find(s => s.session_id === props.block.session_id)?.messages || [];
        if (typeof selection.event_id === 'string' && !messages.some(m => m.id === selection.event_id)) {
          sessionStore.addMessageForSession(props.block.session_id, {
            id: selection.event_id, role: 'system', content: '',
            content_blocks: sanitizeMessageContentBlocks([selection]),
            metadata: {event_type: 'result_selection', platform_event: true},
          });
        }
      }
      pending.resolve(result as ToolResult);
    } catch (error) {
      pending.reject(error);
    }
  };

  return (
    <Show when={!props.block.async_task || opened()} fallback={
      <>
      <Show when={withdrawn()}><span role="status" class="mr-2 text-sm">{accessLost}</span></Show>
      <button type="button" class="inline-flex items-center gap-1.5 rounded-lg border border-[var(--tcode-border-strong)] bg-[var(--tcode-surface)] px-3 py-1.5 text-sm font-medium text-[var(--tcode-text)] hover:bg-[var(--tcode-surface-muted)]"
        data-mcp-app title="只读查看此任务的结果，不会重新计算" onClick={expand}>
        <svg aria-hidden="true" class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round">
          <path d="m12 2 9 5v10l-9 5-9-5V7zM3 7l9 5 9-5M12 12v10" />
        </svg>
        {withdrawn() ? '重新核对交互结果' : '打开交互结果'}
      </button>
      </>
    }>
    <div
      ref={card} data-mcp-app
      class={`scroll-mt-2 overflow-hidden rounded-2xl bg-[var(--tcode-surface)] ${
        availableResource()?.resourceMeta.prefersBorder === false
          ? 'border border-transparent'
          : 'border border-[var(--tcode-border)]'
      }`}
    >
      <div class="flex items-center gap-2 px-3 text-xs text-[var(--tcode-text,#b5c2cb)]">
        <button type="button" class="flex min-w-0 flex-1 items-center justify-between py-2 text-left" aria-expanded={!collapsed()} aria-controls={panelId} onClick={() => collapsed() ? expand() : setCollapsed(true)}>
          <span>交互式分析界面</span><span>{collapsed() && pendingToolCall() ? '待确认 · ' : ''}{collapsed() ? '展开 ▾' : '收起 ▴'}</span>
        </button>
        <Show when={!collapsed()}>
          <select aria-label="交互界面缩放" class="shrink-0 rounded bg-[var(--tcode-surface-muted,#20292f)] px-1 py-1" value={scale()} onChange={e => setScale(Number(e.currentTarget.value))}>
            {[0.5, 0.75, 0.9, 1, 1.25].map(value => <option value={value}>{Math.round(value * 100)}%</option>)}
          </select>
        </Show>
      </div>
      <div id={panelId} inert={collapsed()} classList={{'h-0': collapsed(), 'invisible': collapsed(), 'overflow-hidden': collapsed()}}>
      <Show when={selectionNotice()}><div role="status" class="px-4 py-2 text-sm text-green-300">{selectionNotice()}</div></Show>
      <Show when={pendingToolCall()}>
        {(pending) => (
          <div class="border-b border-[#f1a02b]/30 bg-[#211a0f] px-4 py-3 text-xs text-[#ffe1b3]">
            <div class="font-semibold">{props.block.async_task ? '交互界面请求读取这次任务的结果' : `交互界面请求调用：${pending().name}`}</div>
            <pre class="mt-2 max-h-28 overflow-auto whitespace-pre-wrap text-[11px] text-[#c9b997]">
              {JSON.stringify(redactToolArguments(pending().arguments), null, 2)}
            </pre>
            <div class="mt-3 flex gap-2">
              <button
                type="button"
                class="rounded-full border border-[#38b46a]/28 bg-[#38b46a]/12 px-4 py-2 font-semibold text-[#9ee6bb]"
                onClick={() => void allowToolCall()}
              >
                允许一次
              </button>
              <button
                type="button"
                class="rounded-full border border-[#ff9c96]/28 bg-[#ff9c96]/12 px-4 py-2 font-semibold text-[#ffcbc7]"
                onClick={rejectToolCall}
              >
                拒绝
              </button>
            </div>
          </div>
        )}
      </Show>
      <Show
        when={availableResource()}
        fallback={(
          <div class="px-4 py-4 text-sm text-[var(--tcode-text-muted)]" role={resource.error ? 'alert' : 'status'}
            style={{ height: props.block.async_task && resource.loading ? viewportLimit : undefined }}>
            {resource.error
              ? (props.block.async_task ? resource.error.message : `${props.block.fallback}（${resource.error.message}）`)
              : '正在加载交互界面…'}
            <Show when={props.block.async_task && resource.error}>
              <button type="button" class="ml-2 underline" onClick={() => void refetch()}>重新打开</button>
            </Show>
          </div>
        )}
      >
        {(hosted) => (
          <div class="overflow-auto border-t border-[var(--tcode-border)]" style={{ 'max-height': viewportLimit }}>
          <div class="relative overflow-hidden" style={{height: `${height() * scale()}px`}}>
          <iframe
            title="交互式分析界面"
            sandbox="allow-scripts"
            allow={buildAllowAttribute(hosted().resourceMeta.permissions as any) || undefined}
            referrerPolicy="no-referrer"
            {...(installedOwner ? {src: '/mcp-viewer.html'} : {srcdoc: hosted().document})}
            onLoad={async (event) => {
              const frame = event.currentTarget;
              if (bootstrapped === frame) return;
              bootstrapped = frame;
              await connectBridge(frame);
              if (installedOwner && frame.isConnected && frame === connectedFrame) {
                // The sandbox has an opaque origin. Only its own WindowProxy
                // receives the static document, never credentials or file bytes.
                frame.contentWindow?.postMessage({ type: 'tcode-result-document', html: hosted().document }, '*');
              }
            }}
            style={{ position: 'absolute', inset: '0 auto auto 0', width: `${100 / scale()}%`, height: `${height()}px`, border: '0', transform: `scale(${scale()})`, 'transform-origin': 'top left' }}
          />
          </div></div>
        )}
      </Show>
      <Show when={bridgeError()}>
        <div class="border-t border-[#2a3136] px-4 py-2 text-xs text-[#ffb6b0]">
          {props.block.fallback}（{bridgeError()}）
        </div>
      </Show>
      </div>
    </div></Show>
  );
}
