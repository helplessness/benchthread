import { sanitizeMessageContentBlocks, type McpAppContentBlock } from '../utils/contentBlocks';
import { siteReadDeadline } from '../siteSession';
import { networkFailure } from './space';

type ViewerCall = {name: string; arguments: Record<string, unknown>};
const endpoint = '/api/mcp-apps/v1/job-result';

export function jobResultRequest(
  block: McpAppContentBlock, call?: ViewerCall, signal?: AbortSignal,
) {
  return fetch(endpoint, {
    method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
    signal, body: JSON.stringify({ session_id: block.session_id, identifier: block.async_task, resource_uri: block.resource_uri, call }),
  });
}

// Opening the document and reading its viewer data are user actions. Never repeat
// the request on an ambiguous response, or leak raw transport errors to chat.
export async function readJobApp(block: McpAppContentBlock, owner: AbortSignal, call?: ViewerCall) {
  const timeout = AbortSignal.timeout(45000);
  const signal = AbortSignal.any([owner, timeout]);
  try {
    const response = await jobResultRequest(block, call, signal);
    if (response.ok) {
      const payload = await response.json();
      signal.throwIfAborted();
      return payload;
    }
    if (!temporary(response.status)) throw new Error('无法读取交互结果，请核对任务和访问权限。');
  } catch (error) {
    if (owner.aborted) throw error;
    if (timeout.aborted) throw new Error('加载超时，请检查网络后重试。');
    if (error instanceof SyntaxError) throw new Error('交互界面数据不完整，请重新打开。');
    if (!networkFailure(error)) throw error;
  }
  throw new Error(call ? '连接暂时中断，请在恢复后重新加载结果。' : '连接暂时中断，请在恢复后重新打开。');
}

const temporary = (status: number) => [408, 429, 500, 502, 503, 504].includes(status);

// History may predate the App. Discover the current result capability without
// loading HTML, tool results or files, or modifying the stored conversation.
async function probe(session_id: string, identifier: string, signal: AbortSignal) {
  const response = await fetch(endpoint, {
    method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, priority: 'low',
    body: JSON.stringify({ session_id, identifier, probe: true }), signal,
  });
  if (temporary(response.status)) {
    throw new DOMException('站点暂时无法读取交互结果入口', 'NetworkError');
  }
  if (!response.ok) return;
  const { block } = await response.json();
  if (block?.type !== 'mcp_app' || block.session_id !== session_id || block.async_task !== identifier) return;
  const [app] = sanitizeMessageContentBlocks([block]);
  if (app?.type === 'mcp_app') return app;
}

// The card may first enter the viewport while its site is unreachable. Recheck
// only its descriptor. A viewer load, tool call or task must never be replayed.
export async function discoverJobApp(session: string, id: string, signal: AbortSignal) {
  const delays = [2000, 5000, 10000, 20000, 40000];
  for (let attempt = 0; !signal.aborted; attempt++) {
    try {
      const block = await probe(session, id, AbortSignal.any([signal, siteReadDeadline(10000)]));
      return signal.aborted ? undefined : block;
    } catch (error) {
      if (signal.aborted || !networkFailure(error)) return;
    }
    const delay = delays[attempt];
    // Once the budget is exhausted, only an actual recovery event can wake it.
    await new Promise<void>(resolve => {
      const wake = () => {
        if (timer) clearTimeout(timer);
        signal.removeEventListener('abort', wake);
        window.removeEventListener('online', wake);
        window.removeEventListener('tcode:workspace-reconnected', wake);
        resolve();
      };
      const timer = delay ? setTimeout(wake, delay) : undefined;
      signal.addEventListener('abort', wake, {once: true});
      window.addEventListener('online', wake);
      window.addEventListener('tcode:workspace-reconnected', wake);
    });
  }
}
