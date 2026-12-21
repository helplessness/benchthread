const path = require('node:path');
const { pathToFileURL } = require('node:url');

// Renderer frame metadata and the dispatch clock are relative to different
// time origins. Compare monotonic timestamps in epoch milliseconds, never the
// time an IPC message happened to arrive. This can only wake a new driver read.
function motionClock(now = () => performance.timeOrigin + performance.now()) {
  let stream = 0, last = -Infinity;
  const listeners = new Set();
  function reset() {
    stream++;
    last = -Infinity;
    for (const notify of listeners) notify();
    return stream;
  }
  function record(id, at) {
    if (!stream || stream !== id || !Number.isFinite(at) || at <= last || at > now()) return;
    last = at;
    for (const notify of listeners) notify();
  }
  function watch(valid) {
    if (!stream) return null;
    const id = stream, start = now();
    return () => new Promise(resolve => {
      let timer;
      const finish = value => { clearTimeout(timer); listeners.delete(check); resolve(value); };
      const check = () => {
        if (stream !== id || !valid()) finish('unavailable');
        else if (last > start) finish('changed');
        else if (now() - start >= 280) finish('timeout');
      };
      // The action and its receipt already consumed part of the wait budget.
      timer = setTimeout(() => finish('timeout'), Math.max(0, 280 - (now() - start)));
      listeners.add(check);
      check();
    });
  }
  return { reset, record, watch };
}

// Local-only video of the exact broker-selected window. No model/driver capture calls.
function createComputerPreview({ host, WebContentsView, ipcMain, desktopCapturer, getState, getTargets, stop }) {
  const file = path.join(__dirname, 'computer-preview.html');
  const url = pathToFileURL(file).href;
  const panel = new WebContentsView({
    webPreferences: { preload: path.join(__dirname, 'computer-preview-preload.cjs'),
      nodeIntegration: false, contextIsolation: true, sandbox: true, partition: 'tcode-local-preview', backgroundThrottling: false } });
  panel.setVisible(false);
  panel.setBackgroundColor('#00000000');
  host.contentView.addChildView(panel);
  const hostVisible = () => !host.isDestroyed() && host.isVisible() && !host.isMinimized();
  let protectedByPreview = false;
  function setVisible(visible) {
    if (visible === panel.getVisible()) return;
    if (visible && !host.isContentProtected()) {
      host.setContentProtection(true);
      protectedByPreview = true;
    }
    panel.setVisible(visible);
    if (!visible && protectedByPreview) {
      host.setContentProtection(false);
      protectedByPreview = false;
    }
  }
  if (process.env.TCODE_DESKTOP_MANAGED_E2E === '1') {
    panel.webContents.on('console-message', details => {
      if (details.message.startsWith('TCODE_LOCAL_PREVIEW ')) console.info(details.message);
    });
  }
  panel.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  panel.webContents.on('will-navigate', event => event.preventDefault());
  let ready = false, collapsed = false, destroyed = false;
  let pinned = '', activeTarget = null, lastState = '', extraRows = 0;
  let rightInset = 16, bottomInset = 16;
  const dismissedTasks = new Set();
  const icons = new Map();
  const taskKey = target => target.task_id;
  const available = () => getTargets().filter(target => !dismissedTasks.has(taskKey(target)));
  const trusted = event => event.sender === panel.webContents && event.senderFrame === panel.webContents.mainFrame && event.senderFrame.url === url;
  // A timing hint only. Neither a preview nor motion is an observation or
  // permission. The broker still retrieves and binds a fresh Driver snapshot.
  const motion = motionClock();
  function changed(event, key, stream, at) {
    if (!trusted(event) || !activeTarget || key !== activeTarget.key || collapsed || !hostVisible()) return;
    motion.record(stream, at);
  }
  ipcMain.on('computer-preview:changed', changed);
  function watchWindow(key) {
    if (destroyed || !activeTarget || key !== activeTarget.key || !hostVisible() || collapsed) return null;
    const target = activeTarget;
    return motion.watch(() => !destroyed && activeTarget === target && hostVisible() && !collapsed);
  }
  const mediaSession = panel.webContents.session;
  mediaSession.setPermissionCheckHandler((contents, permission) => contents === panel.webContents && permission === 'media' && Boolean(activeTarget));
  mediaSession.setPermissionRequestHandler((contents, permission, callback, details) => callback(
    contents === panel.webContents && permission === 'media' && Boolean(activeTarget)
      && !details.mediaTypes?.includes('audio')));
  ipcMain.handle('computer-preview:source', async (event, key) => {
    if (!trusted(event) || !activeTarget || key !== activeTarget.key) throw new Error('Preview unavailable');
    const target = activeTarget;
    const sources = await desktopCapturer.getSources({ types: ['window'], thumbnailSize: { width: 0, height: 0 }, fetchWindowIcons: true });
    const current = available();
    if (activeTarget !== target || !current.some(item => item.key === key) || collapsed || !hostVisible() || !panel.getVisible()) throw new Error('Preview revoked');
    const windows = new Map(sources.filter(item => item.id.startsWith('window:')).map(item => [Number(item.id.split(':')[1]), item]));
    for (const card of current) {
      const icon = windows.get(card.window_id)?.appIcon;
      if (!icons.has(card.key) && icon && !icon.isEmpty()) icons.set(card.key, icon.resize({ width: 20, height: 20 }).toDataURL());
    }
    update();
    if (activeTarget !== target) throw new Error('Preview changed');
    const source = windows.get(target.window_id);
    if (!source) throw new Error('Window unavailable');
    return { id: source.id, stream: motion.reset() };
  });
  function publish(value) {
    const signature = JSON.stringify(value);
    if (ready && signature !== lastState) panel.webContents.send('computer-preview:state', value);
    lastState = signature;
  }
  function update() {
    if (destroyed || !ready || host.isDestroyed()) return;
    const all = getTargets();
    const liveKeys = new Set(all.map(card => card.key));
    for (const key of icons.keys()) if (!liveKeys.has(key)) icons.delete(key);
    // A temporary approval prompt can hide the panel without ending its tasks.
    const state = getState();
    if (state?.status !== 'waiting_for_approval') {
      const tasks = new Set(all.map(taskKey));
      for (const key of dismissedTasks) if (!tasks.has(key)) dismissedTasks.delete(key);
    }
    const cards = all.filter(card => !dismissedTasks.has(taskKey(card)));
    if (!cards.length || !hostVisible()) {
      if (activeTarget) { activeTarget = null; motion.reset(); }
      if (!cards.length && state?.status !== 'waiting_for_approval') { pinned = ''; collapsed = false; }
      publish(null); setVisible(false); return;
    }
    const selected = cards.find(card => card.key === pinned) || cards[0];
    if (pinned !== selected.key) pinned = '';
    if (collapsed && activeTarget) { activeTarget = null; motion.reset(); }
    else if (!collapsed && activeTarget?.key !== selected.key) { activeTarget = selected; motion.reset(); }
    extraRows = collapsed ? 0 : Math.min(2, cards.length - 1);
    // The integrated browser can attach another child view after the preview.
    if (host.contentView.children.at(-1) !== panel) host.contentView.addChildView(panel);
    resize();
    setVisible(true);
    publish({ key: selected.key, app: selected.app, observed_at: selected.observed_at, collapsed, pointers: selected.pointers,
      cards: cards.map(card => ({ key: card.key, app: card.app, icon: icons.get(card.key) })) });
  }
  function resize(dx = 0, dy = 0) {
    const [width, height] = host.getContentSize();
    const panelWidth = Math.max(0, Math.min(320, width - 32));
    const panelHeight = Math.max(0, Math.min(collapsed ? 48 : 238 + extraRows * 32, height - 32));
    rightInset = Math.max(0, Math.min(rightInset - dx, width - panelWidth));
    bottomInset = Math.max(0, Math.min(bottomInset - dy, height - panelHeight));
    const x = width - panelWidth - rightInset, y = height - panelHeight - bottomInset;
    const bounds = panel.getBounds();
    if (bounds.x !== x || bounds.y !== y || bounds.width !== panelWidth || bounds.height !== panelHeight) {
      panel.setBounds({ x, y, width: panelWidth, height: panelHeight });
    }
  }
  function close() {
    for (const card of getTargets()) dismissedTasks.add(taskKey(card));
    update();
  }
  ipcMain.handle('computer-preview:action', (event, action, detail) => {
    if (!trusted(event)) throw new Error('Untrusted preview sender');
    if (action === 'select') {
      const target = available().find(card => card.key === detail);
      if (!target) throw new Error('Preview revoked');
      pinned = target.key;
      update();
    } else if (action === 'move') {
      if (panel.getVisible() && hostVisible() && Number.isFinite(detail?.dx) && Number.isFinite(detail?.dy)) {
        resize(Math.round(detail.dx), Math.round(detail.dy));
      }
    } else if (action === 'close') close();
    else if (action === 'collapse') { collapsed = !collapsed; update(); }
    else if (action === 'stop') { stop(); update(); }
    else throw new Error('Unknown preview action');
  });
  panel.webContents.on('did-finish-load', () => { ready = true; update(); });
  const hostEvents = ['resize', 'show', 'hide', 'minimize', 'restore'];
  for (const event of hostEvents) host.on(event, update);
  void panel.webContents.loadFile(file);
  const timer = setInterval(update, 500); timer.unref();
  return { update, watchWindow, reopen() { dismissedTasks.clear(); update(); },
    destroy() {
      destroyed = true; activeTarget = null; clearInterval(timer);
      ipcMain.removeListener('computer-preview:changed', changed);
      motion.reset();
      for (const event of hostEvents) host.off(event, update);
      ipcMain.removeHandler('computer-preview:source'); ipcMain.removeHandler('computer-preview:action');
      if (!host.isDestroyed()) { setVisible(false); host.contentView.removeChildView(panel); }
      if (!panel.webContents.isDestroyed()) panel.webContents.close();
    } };
}
module.exports = { createComputerPreview, motionClock };
