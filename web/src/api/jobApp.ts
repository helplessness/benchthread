import { sanitizeMessageContentBlocks, type McpAppContentBlock } from '../utils/contentBlocks';

const endpoint = '/api/mcp-apps/v1/job-result';

export function jobResultRequest(
  block: McpAppContentBlock, call?: {name: string; arguments: Record<string, unknown>},
) {
  return fetch(endpoint, {
    method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ session_id: block.session_id, identifier: block.async_task, resource_uri: block.resource_uri, call }),
  });
}

// History may predate the App. Discover the current result capability without
// loading HTML, tool results or files, or modifying the stored conversation.
export async function discoverJobApp(session_id: string, identifier: string, signal: AbortSignal) {
  const response = await fetch(endpoint, {
    method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ session_id, identifier, probe: true }), signal,
  });
  if (!response.ok) return;
  const { block } = await response.json();
  if (block?.type !== 'mcp_app' || block.session_id !== session_id || block.async_task !== identifier) return;
  const [app] = sanitizeMessageContentBlocks([block]);
  if (app?.type === 'mcp_app') return app;
}
