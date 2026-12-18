const { randomUUID } = require('node:crypto');
const { hiddenWindow } = require('./test-ui.cjs');

const previewHost = 'tcode-service.invalid';
const previewScheme = 'tcode-service';
const previewOrigin = `${previewScheme}://sandbox`;

function servicePreviewTarget(raw) {
  let url;
  try { url = new URL(raw); } catch { return null; }
  if (url.origin !== `https://${previewHost}` || url.pathname !== '/preview' || url.username || url.password) return null;
  const workspaceId = url.searchParams.get('workspace_id');
  const sessionId = url.searchParams.get('session_id');
  const processId = url.searchParams.get('process_id');
  const port = Number(url.searchParams.get('port'));
  const path = url.searchParams.get('path') || '/';
  if (!workspaceId || workspaceId.length > 128 || !sessionId || !/^[\w.-]{1,160}$/.test(sessionId)
      || !/^native-[a-f0-9]{32}$/.test(processId || '') || !Number.isInteger(port) || port < 1 || port > 65535
      || !/^\/[!-~]{0,2047}$/.test(path) || /^(?:\/\/)|[\\#]/.test(path)) return null;
  return { workspace_id: workspaceId, session_id: sessionId, process_id: processId, port, path };
}

function registerServicePreviewProtocol(protocol) {
  protocol.registerSchemesAsPrivileged([{
    scheme: previewScheme, privileges: { standard: true, secure: true, supportFetchAPI: true, corsEnabled: true },
  }]);
}

async function openServicePreview({ BrowserWindow, session, request, target, parent, background = false }) {
  const {path, ...scope} = target;
  const isolated = session.fromPartition(`service-preview-${randomUUID()}`, { cache: false });
  const isPreviewURL = raw => {
    try {
      const url = new URL(raw);
      return url.protocol === `${previewScheme}:` && url.host === 'sandbox' && !url.username && !url.password;
    } catch { return false; }
  };
  isolated.setPermissionRequestHandler((_contents, _permission, callback) => callback(false));
  isolated.setPermissionCheckHandler(() => false);
  isolated.webRequest.onBeforeRequest((details, callback) => callback({cancel: !isPreviewURL(details.url)}));
  isolated.on('will-download', event => event.preventDefault());
  isolated.protocol.handle(previewScheme, async incoming => {
    if (incoming.method !== 'GET' || !isPreviewURL(incoming.url)) return new Response(null, {status: 403});
    const url = new URL(incoming.url);
    const query = new URLSearchParams({ ...scope, path: url.pathname + url.search });
    try {
      const data = await request('/api/desktop/sandbox-service?' + query);
      const contentType = /^[\w.+-]+\/[\w.+-]+$/.test(data.content_type) ? data.content_type : 'text/plain';
      const headers = {
        'Content-Type': contentType,
        'Cache-Control': 'no-store',
        'X-Content-Type-Options': 'nosniff',
        'Content-Security-Policy': "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-src 'none'; form-action 'none'; object-src 'none'; base-uri 'self'",
      };
      if (data.status >= 300 && data.status < 400) {
        return new Response('预览已阻止服务跳转。', { status: 400, headers: { 'Content-Type': 'text/plain; charset=utf-8' } });
      }
      const body = [204, 205].includes(data.status) ? null : Buffer.from(data.body, 'base64');
      return new Response(body, {status: data.status, headers});
    } catch {
      return new Response('服务未就绪、已停止或当前会话无权访问。', {
        status: 404, headers: { 'Content-Type': 'text/plain; charset=utf-8' },
      });
    }
  });
  const preview = new BrowserWindow({
    parent, width: 1024, height: 760, title: `沙箱服务 · ${scope.port}`,
    ...(background ? hiddenWindow : {}),
    webPreferences: { session: isolated, nodeIntegration: false, contextIsolation: true, sandbox: true, webviewTag: false, disableDialogs: background },
  });
  preview.on('page-title-updated', event => event.preventDefault());
  preview.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  preview.webContents.on('will-navigate', (event, url) => { if (!isPreviewURL(url)) event.preventDefault(); });
  preview.webContents.on('will-redirect', (event, url) => { if (!isPreviewURL(url)) event.preventDefault(); });
  preview.once('closed', () => {
    isolated.protocol.unhandle(previewScheme);
    void isolated.clearStorageData().catch(() => {});
  });
  try {
    await preview.loadURL(previewOrigin + path);
  } catch (error) {
    if (!preview.isDestroyed()) preview.destroy();
    throw error;
  }
  return preview;
}

module.exports = { servicePreviewTarget, registerServicePreviewProtocol, openServicePreview };
