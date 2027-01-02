import { createSignal, onCleanup, onMount, Show } from 'solid-js';
import { PostMessageTransport } from '@modelcontextprotocol/ext-apps/app-bridge';
import { createAppBridge } from '../utils/createAppBridge';
import { issue, type PhoneLink } from './connection';
import { Sheet } from './PhonePanels';

type AppPayload = {
  contents: [{uri:string; text?:string; blob?:string; mimeType?:string}];
  tools: {name:string}[];
  tool_input:{job_id?:string};
  tool_result:{content:[]; structuredContent:Record<string,unknown>};
};
type ViewerResult = {content:[]; structuredContent:Record<string,unknown>};

export function PhoneApp(props: { link:PhoneLink; app:string; task:string; close:()=>void }) {
  const [payload, setPayload] = createSignal<AppPayload>();
  const [error, setError] = createSignal('');
  const [ready, setReady] = createSignal(false);
  const bound = {task:props.task, app:props.app};
  let closed = false, loaded = false;
  let transport: PostMessageTransport | undefined;
  let bridge: ReturnType<typeof createAppBridge> | undefined;
  const live = () => !closed && props.link.phase() === 'connected' &&
    props.link.view()?.tasks.some(t => t.identifier === bound.task && t.app === bound.app);

  async function connect(frame: HTMLIFrameElement, data: AppPayload) {
    const child = frame.contentWindow;
    if (!child || loaded || !live()) return;
    loaded = true;
    try {
      const doc = data.contents[0];
      const source = doc.text || (doc.blob && new TextDecoder().decode(Uint8Array.from(atob(doc.blob), c => c.charCodeAt(0))));
      if (!source) throw new Error();
      const guest = bridge = createAppBridge(frame, {});
      guest.oninitialized = () => {
        if (!live()) return;
        setReady(true);
        void guest.sendToolInput({arguments:data.tool_input});
        void guest.sendToolResult(data.tool_result);
      };
      guest.onlistresources = async () => ({resources:[{uri:doc.uri,name:'任务结果',mimeType:doc.mimeType}]});
      guest.onreadresource = async p => {
        if (!live() || p.uri !== doc.uri) throw new Error('仅限当前任务');
        if (doc.text) return {contents:[{uri:doc.uri, text:doc.text, mimeType:doc.mimeType}]};
        return {contents:[{uri:doc.uri, blob:doc.blob!, mimeType:doc.mimeType}]};
      };
      guest.oncalltool = async call => {
        if (!live() || !data.tools.some(tool => tool.name === call.name) || !data.tool_input.job_id ||
          call.arguments?.job_id !== data.tool_input.job_id) throw new Error('此操作未获授权');
        return props.link.resource<ViewerResult>('app',{ ...bound,
          call:JSON.stringify({name:call.name, arguments:call.arguments}) });
      };
      transport = new PostMessageTransport(child, child);
      await guest.connect(transport);
      if (frame.isConnected && live()) child.postMessage({type:'tcode-result-document', html:source}, '*');
    } catch { if (!closed) setError('交互界面加载失败，原任务结果仍保存在电脑上。'); }
  }
  onMount(() => {
    const timer = setTimeout(() => { if (!ready() && !error()) setError('连接超时，请关闭后重新打开'); }, 45000);
    props.link.resource<AppPayload>('app',bound)
      .then(data => { if (live()) setPayload(data); })
      .catch(e => { if (!closed) setError(issue(e, '交互结果暂时无法打开')); });
    onCleanup(() => {
      closed = true;
      clearTimeout(timer);
      if (bridge) void bridge.teardownResource({}).catch(() => {});
      if (transport) void transport.close().catch(() => {});
    });
  });
  return <Sheet wide title="交互结果" close={props.close}>
    <Show when={!ready() || error()}><p class="pm-sheet-body pm-muted" role="status">{error() || '正在读取原任务的结果…'}</p></Show>
    <Show when={payload() && !error()}>
      <iframe class="pm-app" title="交互式分析界面" sandbox="allow-scripts" referrerPolicy="no-referrer"
        onLoad={event => void connect(event.currentTarget,payload()!)} src="/mcp-viewer.html"/>
    </Show>
  </Sheet>;
}
