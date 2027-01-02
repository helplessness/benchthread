const { isLocalNavigation } = require('./backend.cjs');

function reloadDesktopPage(contents, origin) {
  // Loading the base URL can only remove a hash instead of reloading the document.
  if (isLocalNavigation(contents.getURL(), origin)) return contents.reloadIgnoringCache();
  return contents.loadURL(`${origin}/desktop.html`);
}

function assertSender(event, window, origin) {
  if (!window || event.sender !== window.webContents ||
      event.senderFrame !== window.webContents.mainFrame ||
      !isLocalNavigation(event.senderFrame.url, origin) ||
      new URL(event.senderFrame.url).pathname !== '/desktop.html') {
    throw new Error('此页面不能调用桌面功能');
  }
}

// Only accept bounded PNG pixels from the viewer. No paths, remote URLs or
// clipboard reads are exposed to the renderer.
function clipboardImage(png, nativeImage) {
  if (!(png instanceof Uint8Array) || png.length < 33 || png.length > 32 * 1024 * 1024) throw Error('图片大小无效');
  const bytes = Buffer.from(png.buffer, png.byteOffset, png.byteLength);
  if (bytes.toString('hex', 0, 16) !== '89504e470d0a1a0a0000000d49484452') throw Error('图片格式无效');
  const width = bytes.readUInt32BE(16), height = bytes.readUInt32BE(20);
  if (!width || !height || width * height > 32000000 || Math.max(width, height) > 32768) throw Error('图片尺寸无效');
  const image = nativeImage.createFromBuffer(bytes);
  if (image.isEmpty()) throw Error('图片内容无效');
  return image;
}

function downloadRoute(resource) {
  if (!resource || typeof resource.path !== 'string' || !resource.path || resource.path.length > 4096) {
    throw new Error('请选择一个文件');
  }
  const params = new URLSearchParams({ path: resource.path });
  if (resource.jobId) {
    if (typeof resource.jobId !== 'string' || typeof resource.root !== 'string') throw new Error('无效的任务产物');
    params.set('root', resource.root);
    return `/api/jobs/${encodeURIComponent(resource.jobId)}/artifacts/download?${params}`;
  }
  if (typeof resource.workspaceId !== 'string' || !resource.workspaceId.trim()) throw new Error('请选择工作区');
  params.set('workspace_id', resource.workspaceId);
  return `/api/files/download?${params}`;
}

function isResearchMapPopup({ url, frameName, referrer }, origin) {
  if (url !== 'about:blank' || frameName !== 'tcode-research-map' || !origin || !isLocalNavigation(referrer?.url || '', origin)) return false;
  return new URL(referrer.url).pathname === '/desktop.html';
}

module.exports = { assertSender, clipboardImage, downloadRoute, reloadDesktopPage, isResearchMapPopup };
