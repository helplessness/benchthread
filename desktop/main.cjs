const { app, BrowserWindow, WebContentsView, protocol, Menu, Tray, nativeImage, nativeTheme, dialog: nativeDialog, shell, session, ipcMain, Notification, desktopCapturer, globalShortcut, powerMonitor, clipboard, systemPreferences, screen } = require('electron');
const { configureTestUI, hiddenWindow } = require('./test-ui.cjs');
const { spawn } = require('node:child_process');
const { taskReceipts } = require('./task-receipts.cjs');
const { createHash } = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const { pathToFileURL } = require('node:url');
const { startBackend, isLocalNavigation, isExternalLink } = require('./backend.cjs');
const { assertSender, clipboardImage, downloadRoute, reloadDesktopPage, isResearchMapPopup } = require('./native.cjs');
const { createRecoveryController } = require('./recovery.cjs');
const { ComputerBroker, McpDriverAdapter, nativeWindowTools, approvalPresentation, resolvedApprovalPanelRequest } = require('./computer.cjs');
const { createTrayIcons, createTrayPanel } = require('./tray-panel.cjs');
const { createComputerPreview } = require('./computer-preview.cjs');
const { TaskCursors } = require('./task-cursors.cjs');
const { createTaskNotifications, registerResearchNotifications } = require('./task-notifications.cjs');
const { DesktopBrowser } = require('./browser.cjs');
const { createTestInstance, credentialStorage } = require('./test-instance.cjs');
const { installProjectCreationHandlers } = require('./project-create.cjs');
const { modelSecrets, requestModelSettings, chooseClientAdapter } = require('./model-secrets.cjs');

const { servicePreviewTarget, registerServicePreviewProtocol, openServicePreview } = require('./service-preview.cjs');

// Operators can keep different installations in separate, private profiles.
const selectedProfile = app.commandLine.getSwitchValue('user-data-dir');
if (selectedProfile) {
  const info = path.isAbsolute(selectedProfile) && fs.lstatSync(selectedProfile, { throwIfNoEntry: false });
  if (!info || !info.isDirectory() || fs.realpathSync(selectedProfile) !== path.resolve(selectedProfile) ||
      (process.getuid && (info.uid !== process.getuid() || info.mode & 0o077))) {
    throw new Error('请为桌面配置指定本人独享的目录（权限 0700），并使用完整路径');
  }
}
const pythonRelative = process.platform === 'win32' ? '.desktop-venv/Scripts/python.exe' : '.desktop-venv/bin/python';
const storageName = 'TCode Desktop';
const profileDirectory = selectedProfile || path.join(app.getPath('appData'), storageName);

// Maintenance has no renderer, computer broker, native permissions or retries.
if (process.argv.includes('--maintenance-read-only')) {
  const project = app.isPackaged ? process.resourcesPath : path.resolve(__dirname, '..');
  const args = process.argv.slice(process.argv.indexOf('--maintenance-read-only'));
  const runtime = process.env.TCODE_DESKTOP_RUNTIME || path.join(profileDirectory, 'local-v1');
  const executable = app.isPackaged ? path.join(project, 'backend/tcode-backend') :
    process.env.TCODE_DESKTOP_PYTHON || path.join(project, pythonRelative);
  if (!app.isPackaged) args.unshift('-B', '-m', 'tcode_agent.server.desktop_launcher');
  const result = require('node:child_process').spawnSync(executable, args, {
    cwd: project, stdio: 'inherit', env: {
      ...require('./backend.cjs').backendEnvironment(process.env), TCODE_DESKTOP_RUNTIME: runtime,
    },
  });
  process.exit(result.status ?? 1);
}

registerServicePreviewProtocol(protocol);
// Electron derives the Keychain service and account from the app name before
// ready. Preserve the existing safeStorage identity until initialization ends.
app.setName(storageName);
// Keep desktop Chromium state separate from Electron and the Web runtime.
app.setPath('userData', profileDirectory);
if (selectedProfile) app.setPath('sessionData', profileDirectory);
const projectRoot = app.isPackaged ? process.resourcesPath : path.resolve(__dirname, '..');
const computerNativePath = app.isPackaged ? path.join(process.resourcesPath, 'computer/preview-input.node')
  : path.join(__dirname, 'vendor/preview-input.node');
const smoke = process.argv.includes('--smoke-test');
const isolated = process.argv.includes('--test-instance');
const managedE2E = !isolated && process.env.TCODE_DESKTOP_MANAGED_E2E === '1';
const testing = isolated || smoke || managedE2E;
const safeStorage = credentialStorage(require('electron'), testing);
const { background: backgroundTest, dialog, windowOptions } = configureTestUI(
  { app, dialog: nativeDialog }, testing);
const previewClients = isolated && !app.isPackaged && process.argv.includes('--preview-clients');
// A preview can be shown alongside a user's existing desktop without taking focus.
let showPreviewInactive = previewClients && !backgroundTest && process.argv.includes('--show-inactive');
if (showPreviewInactive && process.platform === 'darwin') app.setActivationPolicy('accessory');
const testInstance = isolated ? createTestInstance(app.getPath('temp'), process.env, {previewClients}) : undefined;
if (testInstance) {
  app.setName('BenchThread Test');
  app.setPath('userData', testInstance.root);
  app.setPath('sessionData', testInstance.root);
  console.log(`独立测试实例目录：${testInstance.root}（数据与正式实例独立）`);
}
if (smoke && !testInstance) {
  const smokeRoot = app.isPackaged
    ? fs.mkdtempSync(path.join(app.getPath('temp'), 'tcode-desktop-smoke-'))
    : path.join(projectRoot, 'tmp/desktop-smoke');
  app.setPath('userData', smokeRoot);
  app.setPath('sessionData', smokeRoot);
}
const dataRoot = app.getPath('userData');
let secrets; // Acquired only after the backend proves the committed installation.
let siteProfile;
let receiptCache;
let siteConnections;
let officialAccount;
let uiBuild;
let modelConfigPending = false;
const runtimeRoot = testInstance || smoke ? path.join(dataRoot, 'runtime') : process.env.TCODE_DESKTOP_RUNTIME || path.join(dataRoot, 'local-v1');
const logPath = path.join(dataRoot, 'logs/backend.log');
const python = process.env.TCODE_DESKTOP_PYTHON || path.join(projectRoot, pythonRelative);
const backendExecutable = app.isPackaged
  ? path.join(process.resourcesPath, 'backend', 'tcode-backend')
  : undefined;
let window;
let tray;
let trayPanel;
let computerPreviewPanel;
const cursors = new TaskCursors();
let backend;
let origin;
let quitting = false;
let exitCheck;
const forcedQuit = (reason = quitReason) => reason.startsWith('signal_') || reason === 'parent_eof';
let starting = false;
const taskNotifications = createTaskNotifications(Notification);
let shortcutEnabled = false;
let recovery;
let computer;
let browser;
let computerPanelRequest = 0;
let pendingComputerPanelRequest = 0;
let pendingComputerPanelApproval = '';
let presentedComputerApproval = '';
let computerStart;
let closingBridges;
const lifecycleLog = managedE2E ? process.env.TCODE_DESKTOP_LIFECYCLE_LOG : '';
let quitReason = '';

function getOfficialAccount() {
  if (!siteProfile || quitting) return null;
  if (officialAccount === undefined) {
    try {
      const { benchthread, preset } = require('./benchthread.cjs');
      const config = preset({ trialFile: isolated && !app.isPackaged ? process.env.TCODE_DESKTOP_TRIAL_FILE : undefined });
      officialAccount = benchthread({ root: dataRoot, profile: siteProfile, config,
        disconnect: id => siteConnections?.discardPage(id),
        secure: process.platform === 'win32' ? safeStorage : undefined });
    } catch {
      // A bad optional distribution preset must not break local or self-hosted models.
      officialAccount = null;
      console.warn('BenchThread 登录配置无效，仍可使用本地和自建服务');
    }
  }
  return officialAccount;
}

function getInference() {
  const current = getSiteConnections().inference;
  return getOfficialAccount()?.combine(current) || current;
}

function getSiteConnections() {
  if (!siteProfile || quitting) throw new Error('本机还未就绪');
  siteConnections ??= require('./server-connections.cjs').connections({
    root: dataRoot, profile: siteProfile,
    async confirmTrust({ origin, fingerprint, previous }) {
      requireInteractiveDesktop();
      const result = await dialog.showMessageBox(window, {
        type: previous ? 'warning' : 'question',
        title: '确认服务器身份',
        message: previous ? '服务器公钥已更换' : '信任这台服务器？',
        detail: [origin, '请与服务器启动时显示的公钥指纹核对。', '', 'SHA-256', fingerprint,
          '', previous ? '确认后需重新登录。' : '确认后，这台电脑将记住该服务器。'].join('\n'),
        buttons: ['确认连接', '取消'], cancelId: 1, defaultId: 1,
      });
      return result.response === 0;
    },
    studio: () => ({ owner: origin, assets: uiBuild.directory }),
    cloudWorkspace: () => getOfficialAccount()?.workspace(),
    open(url) {
      requireInteractiveDesktop();
      if (process.platform === 'darwin') {
        const { browserBundle, SiteError } = require('./site-transport.cjs');
        const bundle = browserBundle(dataRoot, url);
        if (bundle) {
          return new Promise((resolve, reject) => {
            require('node:child_process').execFile('/usr/bin/open', ['-b', bundle, url], { timeout: 8000 },
              error => error ? reject(new SiteError('无法打开本站指定的浏览器，请核对本机配置')) : resolve());
          });
        }
      }
      return shell.openExternal(url);
    },
    async confirm({ origin: site, previous, user }) {
      const result = await dialog.showMessageBox(window, {
        type: 'question', title: '确认切换站点身份', message: '是否替换此站点的账号或空间？',
        detail: [site, '原身份  ' + previous.email + ' · ' + previous.tenant,
          '新身份  ' + user.email + ' · ' + user.tenant,
          '原有任务和文件仍归原身份所有。'].join('\n'),
        buttons: ['切换身份', '取消'], cancelId: 1, defaultId: 1,
      });
      return result.response === 0;
    },
  });
  return siteConnections;
}

function recordLifecycle(type, fields = {}) {
  if (!lifecycleLog) return;
  fs.mkdirSync(path.dirname(lifecycleLog), { recursive: true });
  fs.appendFileSync(lifecycleLog, `${JSON.stringify({ at: new Date().toISOString(), source: 'desktop', type, pid: process.pid, ...fields })}\n`, { mode: 0o600 });
}

function requestQuit(reason) {
  if (!quitReason || forcedQuit(reason)) quitReason = reason;
  if (forcedQuit()) exitCheck?.();
  recordLifecycle('quit_requested', { reason: quitReason });
  app.quit();
}

// Only the desktop document participates. It knows which installed Web
// editors hold volatile input, without reading or persisting their drafts.
async function confirmDesktopQuit() {
  if (forcedQuit() || backgroundTest || !origin || !window || window.isDestroyed() ||
      window.webContents.isCrashed() || !window.webContents.getURL().startsWith(origin + '/desktop.html')) return true;
  const contents = window.webContents;
  const clear = await contents.executeJavaScript(
    "window.dispatchEvent(new Event('tcode-check-input', {cancelable: true}))"
  );
  if (clear || forcedQuit()) return true;
  if (windowOptions.show && (!window.isVisible() || window.isMinimized())) showWindow();
  return contents.executeJavaScript(`(async () => {
    const prompts = [];
    window.dispatchEvent(new CustomEvent('tcode-confirm-quit', {detail: prompts}));
    return prompts.length > 0 && (await Promise.all(prompts)).every(Boolean);
  })()`);
}

// The renderer's debounce can still be pending when the native Quit menu is
// clicked. Let it finish while the original backend, port and cookie are live.
async function flushWorkflowEdits({interactive = true} = {}) {
  if (!origin || !window || window.isDestroyed() || window.webContents.isCrashed()
      || !window.webContents.getURL().startsWith(origin + '/desktop.html')) return true;
  let timer;
  try {
    const saved = await Promise.race([
      window.webContents.executeJavaScript(`(async () => {
        const pending = [];
        window.dispatchEvent(new CustomEvent('tcode-workflow-flush', {detail: pending}));
        return (await Promise.all(pending)).every(Boolean);
      })()`).catch(() => false),
      new Promise(resolve => { timer = setTimeout(() => resolve(false), 5000); }),
    ]);
    if (saved || !interactive || backgroundTest || window.isDestroyed()) return true;
    const prompt = await dialog.showMessageBox(window, {
      type: 'warning', message: '工作流草稿尚未保存',
      detail: '继续操作可能丢失最新编辑。可先返回检查版本冲突或重试保存。',
      buttons: ['返回检查', '放弃未保存的编辑并继续'], defaultId: 0, cancelId: 0,
    });
    if (prompt.response === 0) showWindow();
    return prompt.response === 1;
  } finally { clearTimeout(timer); }
}

function computerPreview() {
  if (!computerStart) return null;
  const preview = computer?.preview();
  if (!preview) return null;
  const image = nativeImage.createFromBuffer(preview.bytes);
  if (image.isEmpty()) return null;
  return { image: image.resize({ width: 640 }).toDataURL(), app: preview.app, observed_at: preview.observed_at, task_id: preview.task_id };
}

function emitComputerState() {
  const state = computer?.publicState() || { available: false, status: 'unavailable' };
  if (window && !window.isDestroyed()) window.webContents.send('desktop:computer-status', state);
  trayPanel?.update();
  computerPreviewPanel?.update();
  const presentation = approvalPresentation(state, presentedComputerApproval);
  if (presentation.should_present) {
    presentedComputerApproval = presentation.key;
    requestComputerPanelOpen(presentation.key);
  } else if (!presentation.key) {
    const resolved = resolvedApprovalPanelRequest(
      pendingComputerPanelRequest, pendingComputerPanelApproval, presentedComputerApproval,
    );
    pendingComputerPanelRequest = resolved.request_id;
    pendingComputerPanelApproval = resolved.approval_key;
    presentedComputerApproval = '';
  }
}

function requestComputerPanelOpen(approvalKey = '') {
  // A passive approval request must not move focus away from the user's work.
  // The explicit menu shortcut still opens the window normally.
  if (!approvalKey) showWindow();
  else if (!backgroundTest && window && !window.isDestroyed() && !window.isFocused()) window.flashFrame(true);
  pendingComputerPanelRequest = ++computerPanelRequest;
  pendingComputerPanelApproval = String(approvalKey || '');
  if (window && !window.isDestroyed()) {
    window.webContents.send('desktop:computer-panel-open', { request_id: pendingComputerPanelRequest,
      reason: pendingComputerPanelApproval === 'permissions' ? 'permissions' : 'approval' });
  }
}

let accessibilityPromptRequested = false;
function requestComputerPermissionGuidance() {
  const state = computer?.publicState();
  if (state?.enabled && state.permissions?.status === 'known' && state.permissions.identity_verified
      && state.permissions.accessibility && state.permissions.screen_recording) return;
  requestComputerPanelOpen('permissions');
  // Request a native prompt once per app launch, never on status polling.
  // The user's decision remains authoritative; this does not grant permission.
  if (!backgroundTest && process.platform === 'darwin' && state?.enabled && state.permissions?.identity_verified
      && state.permissions.accessibility === false && !accessibilityPromptRequested) {
    accessibilityPromptRequested = true;
    try { systemPreferences.isTrustedAccessibilityClient(true); }
    catch { /* The panel retains the explicit system-settings buttons. */ }
  }
}

async function backendHealthy() {
  if (!origin || !backend?.token) return false;
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 4_000);
  try {
    const response = await fetch(`${origin}/api/health`, {
      headers: { Cookie: `tcode_desktop_gate=${backend.token}` },
      signal: controller.signal,
    });
    await response.arrayBuffer();
    return response.ok;
  } catch {
    return false;
  } finally {
    clearTimeout(timeout);
  }
}

function registerShortcut() {
  globalShortcut.unregisterAll();
  shortcutEnabled = globalShortcut.register('CommandOrControl+Shift+Space', () => {
    if (window?.isVisible() && window.isFocused()) window.hide(); else showWindow();
  });
  if (!shortcutEnabled) void dialog.showMessageBox(window, { message: '全局快捷键未能注册', detail: '⌘⇧Space 可能已被占用。仍可通过菜单栏或 Dock 打开 BenchThread。' });
}

async function resolveWorkspaceFile(payload) {
  if (!payload || typeof payload.workspaceId !== 'string' || !payload.workspaceId.trim() || typeof payload.path !== 'string' || !payload.path.trim()) throw new Error('请选择工作区文件');
  const cookies = await window.webContents.session.cookies.get({ url: origin });
  const response = await fetch(`${origin}/api/desktop/file?${new URLSearchParams({ workspace_id: payload.workspaceId, path: payload.path })}`, {
    headers: { Cookie: cookies.map(cookie => `${cookie.name}=${cookie.value}`).join('; '), 'X-TCode-Desktop-Native': backend.token },
  });
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '无法定位文件');
  return data.path;
}

let projectLoginEpoch = 0;
async function projectRequests(confirmation = false) {
  const epoch = projectLoginEpoch;
  const requestOrigin = origin;
  const token = backend.token;
  const check = () => {
    if (epoch !== projectLoginEpoch) throw new Error('账号或租户已切换，操作已取消');
    if (origin !== requestOrigin || backend?.token !== token) throw new Error('本地服务已重启，请重新打开创建窗口');
  };
  const cookies = await window.webContents.session.cookies.get({ url: requestOrigin });
  const headers = { Cookie: cookies.map(c => c.name + '=' + c.value).join('; '), 'X-TCode-Desktop-Native': token, 'Content-Type': 'application/json' };
  const request = async (route, method = 'GET', body) => {
    check();
    const response = await fetch(requestOrigin + route, { method, headers, body: JSON.stringify(body) });
    const data = await response.json().catch(() => ({}));
    check();
    if (!response.ok) {
      const error = new Error(typeof data.detail === 'string' ? data.detail : '项目操作失败');
      if (body?.action === 'route-save' && (response.status < 500 || response.status === 503)) {
        error.notApplied = true;
        error.temporary = response.status === 503;
      }
      throw error;
    }
    return data;
  };
  if (confirmation) {
    const {user} = await request('/api/auth/me');
    headers['X-TCode-Dialog-User-Id'] = user.user_id;
    headers['X-TCode-Dialog-Tenant-Id'] = user.tenant_id;
  }
  return Object.assign(request, {check});
}
const folderRoute = id => '/api/desktop/project-roots?' + new URLSearchParams({workspace_id:id});

function requireInteractiveDesktop() {
  if (backgroundTest) throw new Error('后台测试不打开系统界面。需要交互时请使用 --show-test-ui。');
}

let restoreMobileApps;
let stopMobileManagement;
function installNativeHandlers(screenLocked) {
  const phoneHost = require('./mobile-host.cjs').mobileHost({ monitor:powerMonitor, screenLocked });
  const deployment = require('./directory-deploy.cjs').deployments({
    python, backendExecutable, projectRoot, temp:app.getPath('temp'),
    open: url => shell.openExternal(url, { activate:false }),
    confirmSubdomain: async label => {
      requireInteractiveDesktop();
      const result = await dialog.showMessageBox(window, {
        type:'question', message:'首次使用 Workers，需要开通免费子域名',
        detail:`将在此 Cloudflare 账户开通 ${label}.workers.dev，供账户下的 Workers 共用。也可以取消，在 Cloudflare 自选名称后重试。`,
        buttons:['开通并继续','取消'], defaultId:1, cancelId:1,
      });
      return result.response === 0;
    },
  });
  stopMobileManagement = () => { phoneHost.stop(); deployment.shutdown(); };
  const mobile = require('./mobile-access.cjs').mobileControls({
    requests: projectRequests, powerMonitor, powerSaveBlocker: require('electron').powerSaveBlocker,
    unlocked: phoneHost.unlocked, deployment, supportsComputer:process.platform === 'darwin',
    choose: async (title, extensions) => {
      requireInteractiveDesktop();
      const result = await dialog.showOpenDialog(window, {
        title, properties: ['openFile'], filters: [{ name: 'PEM', extensions }],
      });
      return result.canceled ? null : result.filePaths[0];
    },
  });
  restoreMobileApps = () => {
    if (!backend || quitting || !origin || !phoneHost.available() || isolated || smoke) return;
    const current = backend;
    void mobile({action:'restore-apps', channel:'quick'}, () => {
      if (quitting || current !== backend) throw new Error('本次桌面已关闭');
    }).catch(() => {});
  };
  powerMonitor.on('unlock-screen', restoreMobileApps);
  phoneHost.observe(unlocked => {
    mobile.hostState(unlocked);
    if (unlocked) restoreMobileApps();
  });
  ipcMain.handle('desktop:mobile-access', async (event, payload) => {
    const closed = () => quitting || !window || window.isDestroyed() || event.sender.isDestroyed();
    const verify = () => {
      if (closed()) throw new Error('桌面已关闭');
      assertSender(event, window, origin);
    };
    try {
      verify();
      if (payload?.action === 'restore-apps') throw new Error('此操作仅用于电脑启动');
      if (!backend) return { error: '本机还未就绪' };
      if (!phoneHost.available() && !['stop', 'remove', 'route-cancel'].includes(payload?.action)) {
        return { error: process.platform === 'linux' ? '无法核对图形登录状态，请从本机终端运行 tcode-mobile。' :
          '桌面缺少锁屏检测组件，请更新完整的桌面端' };
      }
      const loginOption = app.isPackaged && process.platform === 'darwin' && !testing;
      if (payload?.action === 'launch-at-login') {
        if (!loginOption || typeof payload.enabled !== 'boolean' || !phoneHost.unlocked())
          throw new Error('请在已解锁的正式桌面端设置');
        const status = await mobile({action:'status',channel:'quick'}, verify);
        verify();
        if (!status.enabled || !status.devices?.some(device=>device.remembered))
          throw new Error('请先完成手机配对');
        app.setLoginItemSettings({openAtLogin:payload.enabled});
        return {...status, launchAtLogin:app.getLoginItemSettings().openAtLogin};
      }
      const status = await mobile(payload, verify);
      return loginOption && status?.devices?.some(device=>device.remembered)
        ? {...status, launchAtLogin:app.getLoginItemSettings().openAtLogin} : status;
    } catch (error) {
      // A poll can finish while Electron is destroying the source frame.
      // Never read a destroyed frame, or send its response to a replacement.
      if (closed()) return { cancelled: true };
      try { verify(); } catch { return { error: '此页面不能调用桌面功能' }; }
      const message = error?.message || '';
      if (message.includes('cloudflare.token')) {
        const reason = message.split('请在 ~/.config/benchthread/')[0];
        return {error: (reason.length <= 42 && /^[一-龥，、。]+$/u.test(reason) ? reason : '请核对令牌。') +
          '请在 ~/.config/benchthread/cloudflare.token 更新，文件仅自己可读写。'};
      }
      return { error: /^[一-龥]/u.test(message) && !message.includes('/') ? message : '无法连接电脑，请稍后重试' };
    }
  });
  ipcMain.handle('desktop:storage', async (event, action) => {
    assertSender(event, window, origin);
    const profile = window.webContents.session;
    if (action === 'cache') {
      await profile.clearCache();
      return { cache: await profile.getCacheSize() };
    }
    if (action === 'logs') {
      const logs = backend?.diagnostics(true);
      if (logs == null) throw Error('运行日志不可用');
      return { logs };
    }
    if (action === 'summary') {
      return { cache: await profile.getCacheSize(), logs: backend?.diagnostics() ?? null };
    }
    // A previous runtime may still be in use by another installation. Read-only.
    if (action !== 'legacy' && action !== 'reveal') throw Error('未知的空间操作');
    const legacy = path.join(dataRoot, 'runtime');
    const info = await fs.promises.lstat(legacy).catch(() => null);
    if (!info?.isDirectory() || info.isSymbolicLink()) return {};
    const old = await fs.promises.realpath(legacy);
    const current = await fs.promises.realpath(runtimeRoot);
    if (old === current || current.startsWith(old + path.sep) || old.startsWith(current + path.sep)) return {};
    if (action === 'reveal') {
      assertSender(event, window, origin);
      shell.showItemInFolder(legacy);
      return {};
    }
    const pending = [legacy];
    const deadline = Date.now() + 10000;
    let bytes = 0;
    while (pending.length) {
      const folder = pending.pop();
      const dir = await fs.promises.opendir(folder);
      for await (const entry of dir) {
        if (Date.now() > deadline) return { legacy: bytes, partial: true };
        const location = path.join(folder, entry.name);
        const item = await fs.promises.lstat(location);
        if (item.dev !== info.dev || item.isSymbolicLink()) continue;
        if (item.isDirectory()) pending.push(location);
        if (item.isFile()) bytes += item.size;
      }
    }
    return { legacy: bytes };
  });
  ipcMain.handle('desktop:set-theme', (event, theme) => {
    assertSender(event, window, origin);
    if (theme !== 'light' && theme !== 'dark') throw new Error('无效的窗口主题');
    nativeTheme.themeSource = theme;
    window.setBackgroundColor(theme === 'dark' ? '#181c1b' : '#ffffff');
  });
  installProjectCreationHandlers({ ipcMain, dialog, window, projectRequests,
    authorize: event => assertSender(event, window, origin) });
  ipcMain.handle('desktop:chat-permissions', async (event, sessionId, mode) => {
    assertSender(event, window, origin);
    if (typeof sessionId !== 'string' || !sessionId || sessionId.length > 256 ||
        (mode !== undefined && !['ask', 'review', 'full'].includes(mode))) {
      throw new Error('无效的会话权限设置');
    }
    const request = await projectRequests(mode !== undefined);
    const route = '/api/desktop/chat-permissions?' + new URLSearchParams({session_id: sessionId});
    const current = await request(route);
    if (!mode || current.mode === mode) return current;
    if (mode === 'full') {
      const { response } = await dialog.showMessageBox(window, {
        type: 'warning',
        message: '为此会话启用完全访问？',
        detail: '后续回合可使用你当前系统账号的权限读写本机文件（包括工作区以外的文件）、访问网络并执行命令，无需逐次确认。项目目录的「只读」设置无法限制宿主机命令。',
        buttons: ['取消', '启用完全访问'],
        defaultId: 0,
        cancelId: 0,
      });
      if (response !== 1) return current;
    }
    return request(route + '&' + new URLSearchParams({mode}), 'PUT');
  });
  ipcMain.handle('desktop:project-folders', async (event, workspaceId, change) => {
    assertSender(event, window, origin);
    const request = await projectRequests(Boolean(change));
    const project = await request(folderRoute(workspaceId));
    if (!change) return project;
    const folder = project.roots.find(root => root.id === change.id);
    if (!folder || project.revision !== change.revision) throw new Error('目录列表已变更，请刷新');
    const messages = new Map([['remove', '解除此文件夹的关联'], ['default', '设为默认工作目录'],
      ['rw', '允许项目读写此文件夹'], ['ro', '将此文件夹设为只读']]);
    if (!messages.has(change.action)) throw new Error('不支持的目录操作');
    const message = messages.get(change.action);
    const { response } = await dialog.showMessageBox(window, { type: 'question', message,
      detail: folder.path + '\n此更改适用于项目内的所有对话。解除关联不会删除磁盘文件。',
      buttons: ['取消', message], defaultId: 0, cancelId: 0 });
    return response === 1 ? request('/api/desktop/project-roots', 'PATCH', {workspace_id:workspaceId, root_id:folder.id, generation:project.generation, revision:project.revision, action:change.action}) : request(folderRoute(workspaceId));
  });
  ipcMain.handle('desktop:add-project-folder', async (event, workspaceId) => {
    assertSender(event, window, origin);
    const request = await projectRequests(true);
    const project = await request(folderRoute(workspaceId));
    const selected = await dialog.showOpenDialog(window, { title: '添加文件夹到当前项目', properties: ['openDirectory'] });
    if (selected.canceled) return null;
    const folder = selected.filePaths[0];
    const pinned = await fs.promises.open(folder, fs.constants.O_RDONLY | fs.constants.O_DIRECTORY | fs.constants.O_NOFOLLOW);
    try {
    const info = await pinned.stat({ bigint: true });
    request.check();
    const target = project.roots.find(r => r.id === 'primary')?.path || project.name;
    const { response } = await dialog.showMessageBox(window, { type: 'question', message: '允许这个项目访问所选文件夹？',
      detail: `当前项目：${target}\n添加目录：${folder}\n授权适用于该项目的所有对话。`,
      buttons: ['只读添加', '允许读写', '取消'], defaultId: 0, cancelId: 2 });
    if (response !== 0 && response !== 1) return null;
    await request('/api/desktop/project-roots', 'POST', {workspace_id: workspaceId, path: folder, generation:project.generation, revision:project.revision,
        identity:[String(info.dev),String(info.ino)], access: response === 0 ? 'ro' : 'rw'});
    return path.basename(folder);
    } finally { await pinned.close(); }
  });
  ipcMain.handle('desktop:project-input', async (event, workspaceId) => {
    assertSender(event, window, origin);
    const request = await projectRequests(true);
    const project = await request(folderRoute(workspaceId));
    const selected = await dialog.showOpenDialog(window, { title: '选取项目输入文件', defaultPath: project.roots.find(r=>r.id===project.default_id)?.path, properties: ['openFile'] });
    if (selected.canceled) return null;
    const data = await request('/api/desktop/project-input','POST',{workspace_id:workspaceId,
      path:selected.filePaths[0], generation:project.generation, revision:project.revision});
    return data.relative_path;
  });
  ipcMain.handle('desktop:open-project', async event => {
    assertSender(event, window, origin);
    const request = await projectRequests(true);
    const selection = await dialog.showOpenDialog(window, { title: '打开项目文件夹', properties: ['openDirectory'] });
    if (selection.canceled) return null;
    const pinned = await fs.promises.open(selection.filePaths[0], fs.constants.O_RDONLY | fs.constants.O_DIRECTORY | fs.constants.O_NOFOLLOW);
    try {
    const info = await pinned.stat({ bigint: true });
    return await request('/api/desktop/projects','POST',{path:selection.filePaths[0],identity:[String(info.dev),String(info.ino)]});
    } finally { await pinned.close(); }
  });
  ipcMain.handle('desktop:benchthread', async (event, payload) => {
    assertSender(event, window, origin);
    const profile = siteProfile;
    const account = getOfficialAccount();
    if (!account) return { configured: false };
    try {
      const result = await account.act(payload, projectRequests);
      assertSender(event, window, origin);
      if (profile !== siteProfile || quitting) throw new Error();
      return result;
    } catch {
      return { error: '操作未完成，请稍后重试' };
    }
  });
  ipcMain.handle('desktop:site-account', async (event, payload) => {
    assertSender(event, window, origin);
    if (!siteProfile || quitting) return { error: '本机还未就绪' };
    const { SiteError, transient } = require('./site-transport.cjs');
    try {
      const accounts = getSiteConnections();
      const profile = siteProfile;
      const result = await accounts.act(payload);
      assertSender(event, window, origin);
      if (profile !== siteProfile || quitting) throw new Error();
      return result;
    } catch (error) {
      return { error: error instanceof SiteError ? error.message : '未能完成站点操作，请检查连接后重试',
        status: error instanceof SiteError ? error.status : undefined,
        retryable: error instanceof SiteError && transient(error) };
    }
  });
  ipcMain.handle('desktop:task-receipts', (event, ...args) => {
    assertSender(event, window, origin);
    if (!siteProfile || quitting) throw Error('本机还未就绪');
    receiptCache ??= taskReceipts(dataRoot, siteProfile);
    if (!args.length) return receiptCache.read();
    if (args.length !== 2) throw Error('无效的提醒记录');
    return receiptCache.update(...args);
  });
  ipcMain.handle('desktop:model-settings', async (event, payload) => {
    assertSender(event, window, origin);
    const query = payload?.action === 'list' || payload?.action === 'subscription_live' ||
      payload?.action === 'subscription_site_catalog';
    if (!secrets || (!query && modelConfigPending)) throw new Error('正在处理模型配置，请稍候');
    if (!payload || !['list','save','test','default','reset_decision','subscription_inspect','subscription_authorize','subscription_refresh',
      'subscription_select','subscription_revoke','subscription_go_retire','subscription_live','subscription_switch',
      'subscription_site_catalog','subscription_site_select',
      'subscription_choose_adapter','subscription_forget_adapter'].includes(payload.action)) throw new Error('无效的模型配置操作');
    // Read-only composer status never changes the grant. Concurrent model edits
    // are still serialized here and checked against the server's revision.
    if (!query) modelConfigPending = true;
    try {
      const request = data => requestModelSettings(data, secrets, window.webContents.session.cookies, origin, backend.token);
      if (payload.action === 'subscription_choose_adapter') {
        requireInteractiveDesktop();
        return await chooseClientAdapter(payload, request, dialog, window);
      }
      return await request(payload);
    } finally { if (!query) modelConfigPending=false; }
  });
  ipcMain.handle('desktop:workspace', async (event, payload) => {
    assertSender(event, window, origin);
    requireInteractiveDesktop();
    if (!payload || !['finder', 'terminal'].includes(payload.action) || typeof payload.workspaceId !== 'string' || !payload.workspaceId.trim()) throw new Error('请选择工作区');
    const cookies = await window.webContents.session.cookies.get({ url: origin });
    const response = await fetch(`${origin}/api/desktop/workspace?${new URLSearchParams({ workspace_id: payload.workspaceId })}`, {
      headers: {
        Cookie: cookies.map(cookie => `${cookie.name}=${cookie.value}`).join('; '),
        'X-TCode-Desktop-Native': backend.token,
      },
    });
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '无法打开工作区');
    if (payload.action === 'finder') {
      const error = await shell.openPath(data.path);
      if (error) throw new Error(error);
    } else {
      // Explicit user action only. Never pass a model command to a host shell.
      await new Promise((resolve, reject) => {
        const child = spawn('/usr/bin/open', ['-a', 'Terminal', data.path], { stdio: 'ignore' });
        child.once('error', reject);
        child.once('exit', code => code === 0 ? resolve() : reject(new Error('无法打开系统终端')));
      });
    }
    return { success: true };
  });
  ipcMain.handle('desktop:open-file', async (event, payload) => {
    assertSender(event, window, origin);
    requireInteractiveDesktop();
    const file = await resolveWorkspaceFile(payload);
    if (payload.chooseApp) {
      const choice = await dialog.showOpenDialog(window, {
        title: '选择打开文件的应用', defaultPath: '/Applications',
        filters: [{ name: '应用程序', extensions: ['app'] }], properties: ['openFile'],
      });
      if (choice.canceled) return;
      const application = choice.filePaths[0];
      if (path.extname(application).toLowerCase() !== '.app') throw new Error('请选择应用程序');
      await require('node:util').promisify(require('node:child_process').execFile)(
        '/usr/bin/open', ['-a', application, file]);
      return;
    }
    const error = await shell.openPath(file);
    if (error) throw new Error(error);
  });
  ipcMain.handle('desktop:reveal-file', async (event, payload) => {
    assertSender(event, window, origin);
    requireInteractiveDesktop();
    shell.showItemInFolder(await resolveWorkspaceFile(payload));
    return { success: true };
  });
  ipcMain.handle('desktop:resolve-file', async (event, payload) => {
    assertSender(event, window, origin);
    return { path: await resolveWorkspaceFile(payload) };
  });
  ipcMain.handle('desktop:copy-file-path', async (event, payload) => {
    assertSender(event, window, origin);
    const resolvedPath = await resolveWorkspaceFile(payload);
    clipboard.writeText(resolvedPath);
    return { path: resolvedPath };
  });
  ipcMain.handle('desktop:copy-text', (event, text) => {
    assertSender(event, window, origin);
    if (typeof text !== 'string' || text.length > 5_000_000) throw new Error('无效复制内容');
    clipboard.writeText(text);
    return { success: true };
  });
  ipcMain.handle('desktop:copy-image', (event, png) => {
    assertSender(event, window, origin);
    clipboard.writeImage(clipboardImage(png, nativeImage));
  });
  ipcMain.handle('desktop:save-file', (event, resource) => {
    assertSender(event, window, origin);
    window.webContents.downloadURL(origin + downloadRoute(resource));
    return { success: true };
  });
  ipcMain.handle('desktop:dismiss-task-notice', (event, id) => {
    assertSender(event, window, origin);
    if (typeof id === 'string' && /^(?:site-task:|research:sha256:)[a-f0-9]{64}$/.test(id)) {
      taskNotifications.dismiss(id);
    }
  });
  registerResearchNotifications(ipcMain, taskNotifications, event => assertSender(event, window, origin),
    (sender, id) => {
      if (window?.isDestroyed() || window?.webContents !== sender) return;
      showWindow();
      sender.send('desktop:notification-click', id);
    }, backgroundTest, {
      readAccess: process.platform === 'darwin' ? request => require(computerNativePath).notificationAccess(request) : undefined,
      canRequest: () => !testing && window && !window.isDestroyed() && window.isVisible() && window.isFocused(),
    });
  ipcMain.handle('desktop:notify', (event, value) => {
    assertSender(event, window, origin);
    if (backgroundTest) return false;
    const sender = event.sender;
    return taskNotifications.show(value, () => {
      if (sender.isDestroyed() || window?.isDestroyed() || window?.webContents !== sender) return;
      showWindow();
      sender.send('desktop:notification-click', value.id);
    });
  });
  ipcMain.handle('desktop:computer-preview', event => {
    assertSender(event, window, origin);
    return computerPreview();
  });
  ipcMain.handle('desktop:computer-status', async event => {
    // A final renderer poll can arrive while the window and driver are closing.
    if (quitting || window?.isDestroyed()) return { available: false, status: 'unavailable' };
    assertSender(event, window, origin);
    return computerStart ? computer.refreshPermissions() : { available: false, status: 'unavailable' };
  });
  ipcMain.handle('desktop:computer-permission', async (event, permission) => {
    assertSender(event, window, origin);
    requireInteractiveDesktop();
    const urls = {
      accessibility: 'x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility',
      screen_recording: 'x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture',
    };
    if (!computerStart || process.platform !== 'darwin' || typeof permission !== 'string' || !Object.hasOwn(urls, permission)) throw new Error('无效的权限设置操作');
    if (permission === 'accessibility') systemPreferences.isTrustedAccessibilityClient(true);
    await shell.openExternal(urls[permission]);
    return { success: true };
  });
  ipcMain.handle('desktop:computer-permission-refresh', async event => {
    assertSender(event, window, origin);
    if (!computerStart) throw new Error('电脑控制不可用');
    return computer.refreshPermissions(true);
  });
  ipcMain.handle('desktop:browser-control', async (event, payload) => {
    assertSender(event, window, origin);
    if (!browser || !payload || typeof payload.session !== 'string' || !['takeover', 'release', 'return_login', 'cancel_login', 'status'].includes(payload.action)) throw new Error('无效的浏览器控制操作');
    if (payload.action === 'takeover' && /^manual-browser-[\w-]+$/.test(payload.session) && ![...browser.pages.values()].some(page => page.session === payload.session && !page.closed)) {
      await browser.openBlank(payload.session);
    }
    return browser.control(payload.session, payload.action);
  });
  ipcMain.handle('desktop:browser-input', (event, payload) => {
    assertSender(event, window, origin);
    if (!browser || !payload || typeof payload.session !== 'string') throw new Error('无效的浏览器输入');
    return browser.input(payload.session, payload.input);
  });
  ipcMain.handle('desktop:browser-panel', (event, payload) => {
    assertSender(event, window, origin);
    if (!payload || typeof payload.session !== 'string' || !payload.command) throw new Error('无效的浏览器操作');
    // The panel can still poll while the backend drains after the browser has stopped.
    if (quitting && !browser && payload.command.action === 'state') {
      return { url: '', title: '', loading: false, canGoBack: false, canGoForward: false, zoom: 1 };
    }
    if (!browser) throw new Error('无效的浏览器操作');
    return browser.panel(payload.session, window, payload.command);
  });
  window.webContents.on('did-start-navigation', (_event, _url, isInPlace, isMainFrame) => {
    if (!isMainFrame || isInPlace || !browser) return;
    for (const page of browser.pages.values()) if (page.host === window) {
      browser.detach(page);
      if (!page.loginBlocking) void browser.control(page.session, 'release').catch(() => {});
    }
  });
  ipcMain.handle('desktop:computer-panel-request', event => {
    assertSender(event, window, origin);
    return { request_id: pendingComputerPanelRequest || null,
      reason: pendingComputerPanelApproval === 'permissions' ? 'permissions' : 'approval' };
  });
  ipcMain.handle('desktop:computer-panel-ack', (event, requestId) => {
    assertSender(event, window, origin);
    if (Number.isSafeInteger(requestId) && requestId === pendingComputerPanelRequest) {
      pendingComputerPanelRequest = 0;
      pendingComputerPanelApproval = '';
    }
    return { success: true };
  });
  ipcMain.handle('desktop:computer-control', (event, action) => {
    assertSender(event, window, origin);
    if (action === 'forget_apps' && computer) { const state = computer.forgetAppPolicies(); emitComputerState(); return state; }
    if (!computer || !['pause', 'takeover', 'emergency_stop'].includes(action)) throw new Error('无效的电脑控制操作');
    const state = computer.revoke(action === 'takeover' ? 'user_takeover' : action);
    emitComputerState();
    return state;
  });
  ipcMain.handle('desktop:computer-enabled', async (event, enabled) => {
    assertSender(event, window, origin);
    if (!computerStart || typeof enabled !== 'boolean') throw new Error('无效的电脑控制开关');
    await computer.setEnabled(enabled);
    return enabled ? computer.refreshPermissions(true) : computer.publicState();
  });
  ipcMain.handle('desktop:computer-grant', (event, grant) => {
    assertSender(event, window, origin);
    if (!computer) throw new Error('电脑控制不可用');
    const grantId = computer.grantPending(grant);
    emitComputerState();
    return { success: true, grant_id: grantId, state: computer.publicState() };
  });
  ipcMain.handle('desktop:computer-reject', (event, approval) => {
    assertSender(event, window, origin);
    if (!computer) throw new Error('电脑控制不可用');
    const state = computer.rejectPending(approval);
    emitComputerState();
    return state;
  });
}

function showWindow() {
  if (backgroundTest || !window || window.isDestroyed()) return;
  if (window.isMinimized()) window.restore();
  window.show();
  window.focus();
}

function showStatus(title, detail, { calibration = false } = {}) {
  const escape = value => value.replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const startupCss = fs.readFileSync(path.join(__dirname, 'startup.css'), 'utf8');
  let visual = fs.readFileSync(path.join(__dirname, 'assets/icon.svg'), 'utf8');
  let script = '';
  let scriptPolicy = '';
  if (calibration) {
    visual += `<div class="startup-wordmark">BenchThread</div>
      <div class="startup-instrument" aria-hidden="true">
        <div class="startup-tracks">${'<div><i></i></div>'.repeat(4)}</div>
        <div class="startup-ruler"><i class="startup-zero"></i><i class="startup-needle"></i></div>
        <div class="startup-markers"><i class="startup-warning"></i><i class="startup-success"></i><i class="startup-error"></i></div>
        <div class="startup-readout"><span><em>Δt =</em> <b id="startup-deviation">0.000 ms</b></span><span id="startup-calibration-status">校准中</span></div>
      </div>`;
    const animation = fs.readFileSync(path.join(__dirname, 'startup-meter.js'), 'utf8').replace(/\r\n?/g, '\n');
    const hash = createHash('sha256').update(animation).digest('base64');
    scriptPolicy = `; script-src 'sha256-${hash}'`;
    script = `<script>${animation}</script>`;
  }
  const html = `<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'${scriptPolicy}"><title>BenchThread Desktop</title><style>${startupCss}</style><main role="status"${calibration ? ' class="startup-calibration"' : ''}>${visual}<h1>${escape(title)}</h1><p>${escape(detail)}</p></main>${script}</html>`;
  return window.loadURL(`data:text/html;charset=utf-8,${encodeURIComponent(html)}`);
}

async function openExternal(url) {
  if (backgroundTest || !isExternalLink(url)) return;
  const { response } = await dialog.showMessageBox(window, {
    type: 'question', message: '在系统应用中打开链接？', detail: url,
    buttons: ['打开', '取消'], defaultId: 0, cancelId: 1,
  });
  if (response === 0) await shell.openExternal(url);
}

function closeBridges() {
  officialAccount?.close();
  officialAccount = undefined;
  siteConnections?.close();
  siteConnections = undefined;
  siteProfile = undefined;
  if (closingBridges) return closingBridges;
  const receipts = receiptCache;
  receiptCache = undefined;
  if (!receipts && !computerStart) return;
  const pending = computerStart;
  computerStart = undefined;
  closingBridges = (async () => {
    await receipts?.flush();
    if (!pending) return;
    try { await pending; } catch { /* Partial startup still owns its resources. */ }
    const previous = browser;
    browser = undefined;
    computer.rotateSession('backend_restart');
    const results = await Promise.allSettled([computer.stop(), previous?.stop()]);
    for (const result of results) {
      if (result.status === 'rejected') console.error(result.reason.message);
    }
  })().finally(() => { closingBridges = undefined; });
  return closingBridges;
}

async function start({ coldStart = false } = {}) {
  if (starting || quitting) return false;
  starting = true;
  let attempt;
  try {
    origin = undefined;
    projectLoginEpoch++;
    await showStatus(coldStart ? '正在启动本地服务' : '正在启动 BenchThread',
      '正在加载本地运行环境与工作台。首次启动可能需要一些时间。', { calibration: true });
    await closeBridges();
    if (backend) await backend.stop();
    if (quitting) return false;
    const runtimeEntry = backendExecutable || python;
    if (!fs.existsSync(runtimeEntry)) throw new Error(app.isPackaged
      ? '安装包中的 BenchThread 后端缺失，请重新安装应用。'
      : '未找到桌面 Python 环境。请先运行 scripts/start_desktop.sh，或设置 TCODE_DESKTOP_PYTHON。');
    const environment = testInstance?.environment || process.env;
    secrets = undefined;
    let instanceVault;
    uiBuild ??= require('./backend.cjs').desktopAssets(projectRoot, app.getPath('temp'), app.isPackaged);
    backend = startBackend({ projectRoot, runtimeRoot, logPath, python, backendExecutable, environment,
      uiRoot: uiBuild.directory,
      inference: getInference,
      modelSecret: (key, endpoint) => instanceVault.lookup(key, endpoint),
      onReserved: async ({ background, instance }) => {
        instanceVault = modelSecrets(dataRoot, safeStorage, instance);
        siteProfile = instance;
        secrets = instanceVault;
        const payload = {};
        // The native Computer Use driver is macOS-only. Neither desktop socket
        // broker can be exposed as an ordinary Windows file or network port.
        if (!background || quitting || process.platform === 'win32') return payload;
        computerStart = (async () => {
          if (process.platform === 'darwin') {
            await computer.start();
            emitComputerState();
          }
          if (quitting || closingBridges) return;
          browser = new DesktopBrowser({ BrowserWindow, WebContentsView, session, dialog, shell, Menu, cursors, background: backgroundTest });
          await browser.start();
        })();
        await computerStart;
        if (quitting || closingBridges) throw new Error('桌面服务已关闭');
        return { ...payload, ...(process.platform === 'darwin' ? {computer:computer.startupPayload()} : {}),
          browser: browser.startupPayload() };
      }, onExit: (code, signal) => {
      recordLifecycle('backend_exit', { expected: quitting, code, signal });
      void closeBridges();
      if (!starting && !quitting) {
        origin = undefined;
        void showStatus('正在恢复 BenchThread', '本地服务意外停止，正在自动恢复任务与工作台。\n远程 MCP 任务会沿用原任务编号，不会重复提交。', { calibration: true });
        recovery?.schedule('backend-exit');
      }
    } });
    attempt = backend;
    origin = await backend.ready;
    await window.webContents.session.cookies.set({
      url: origin, name: 'tcode_desktop_gate', value: backend.token,
      httpOnly: true, sameSite: 'strict', path: '/', secure: false,
    });
    // Restore only existing app grants as soon as the native gate is ready.
    // Rendering and rehydrating large project histories need not delay DNS.
    restoreMobileApps?.();
    if (window.isVisible() && !window.isMinimized() &&
        window.webContents.getURL().startsWith('data:text/html;charset=utf-8,')) {
      await window.webContents.executeJavaScript(`new Promise(resolve => {
        document.addEventListener('benchthread:startup-settled', resolve, { once: true });
        document.dispatchEvent(new Event('benchthread:startup-ready'));
        setTimeout(resolve, 1100);
      })`).catch(() => {});
    }
    const openModels = previewClients && !process.argv.includes('--preview-workspace');
    await window.loadURL(`${origin}/desktop.html${openModels ? '?settings=models' : ''}`);
    if (showPreviewInactive) {
      window.showInactive();
      showPreviewInactive = false;
    }
    if (previewClients) console.log('订阅体验工作台已加载。');
    if (backgroundTest && testInstance) console.log('独立测试工作台已在后台加载。');
    // Loading a large session history can take a while. Do not reclaim focus
    // from an application the user switched to in the meantime.
    if (window.isVisible() && window.isFocused()) showWindow();
    if (managedE2E) {
      await computerStart;
      const healthy = await backendHealthy();
      const payload = {
        type: 'desktop_ready', protocol: 1, pid: process.pid, project_root: projectRoot,
        renderer_url: window.webContents.getURL(), backend_healthy: healthy,
        host_generation: computer?.publicState()?.driver_generation,
      };
      console.log(`TCODE_DESKTOP_READY ${JSON.stringify(payload)}`);
      recordLifecycle('ready', { backend_pid: backend.child.pid, renderer: 'loopback_desktop', host_generation: payload.host_generation });
    }
    if (smoke) {
      const health = await fetch(`${origin}/api/health`, {
        headers: { Cookie: `tcode_desktop_gate=${backend.token}` },
      });
      if (!health.ok) throw new Error(`Health check failed: ${health.status}`);
      const denied = await fetch(`${origin}/api/health`);
      if (denied.status !== 403) throw new Error('Unauthenticated loopback access was not blocked');
      const crossOrigin = await fetch(`${origin}/api/health`, {
        headers: { Cookie: `tcode_desktop_gate=${backend.token}`, Origin: 'https://untrusted.example' },
      });
      if (crossOrigin.status !== 403) throw new Error('Cross-origin access was not blocked');
      {
        const identity = await window.webContents.executeJavaScript("fetch('/api/auth/me').then(r=>r.json())");
        if (!identity.user?.desktop_default || identity.user.email) throw new Error('Local desktop identity missing');
        const services = await window.webContents.executeJavaScript(`fetch('/api/desktop/services').then(async r=>{if(!r.ok) throw new Error('Desktop service status failed');return r.json()})`);
        if (services.local_runner_required !== false || !services.config_file || !['unconfigured', 'invalid', 'connected', 'disconnected'].includes(services.remote)) throw new Error('Desktop remote service configuration boundary failed');
        if (services.local_execution !== 'offline-single-process') throw new Error('Native Seatbelt startup probe did not pass');
        const uploadPath = await window.webContents.executeJavaScript(`(async()=>{
          const created=await fetch('/api/workdirs',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:'desktop-smoke'})});
          if(!created.ok && created.status!==409) throw new Error('Smoke workspace creation failed');
          const form=new FormData();form.append('file',new File(['desktop-file-check'],'sample.txt'));
          const response=await fetch('/api/files/upload?workspace_id=desktop-smoke&relative_path=folder/sample.txt',{method:'POST',body:form});
          if(!response.ok) throw new Error('Smoke file import failed');
          const result=await response.json();
          const read=await fetch('/api/files/content?workspace_id=desktop-smoke&path='+encodeURIComponent(result.relative_path));
          if(!read.ok || (await read.json()).content!=='desktop-file-check') throw new Error('Smoke file roundtrip failed');
          return result.relative_path;
        })()`);
        if (!uploadPath.startsWith('upload/folder/')) throw new Error('Folder structure was not preserved');
        const cookies = await window.webContents.session.cookies.get({ url: origin });
        const cookie = cookies.map(item => `${item.name}=${item.value}`).join('; ');
        const nativeUrl = `${origin}/api/desktop/workspace?workspace_id=desktop-smoke`;
        const forbidden = await fetch(nativeUrl, { headers: { Cookie: cookie } });
        if (forbidden.status !== 403) throw new Error('Renderer could resolve native paths without the main-process credential');
        const resolved = await fetch(nativeUrl, { headers: { Cookie: cookie, 'X-TCode-Desktop-Native': backend.token } });
        if (!resolved.ok) throw new Error(`Native workspace resolution failed: ${resolved.status}`);
        const directory = fs.realpathSync((await resolved.json()).path);
        const relative = path.relative(fs.realpathSync(runtimeRoot), directory);
        if (relative === '..' || relative.startsWith(`..${path.sep}`) || path.isAbsolute(relative) || !fs.statSync(directory).isDirectory()) throw new Error('Native workspace escaped the disposable runtime');
        await window.loadURL(`${origin}/desktop.html`);
      }
      // Allow the existing SPA to finish its initial auth render.
      await new Promise(resolve => setTimeout(resolve, 2500));
      const text = await window.webContents.executeJavaScript('document.body.innerText');
      if (!/工作区|新对话|新建项目/.test(text) || text.includes('Desktop transport authentication required')) {
        throw new Error('Frontend did not render the local workspace');
      }
      if (!await window.webContents.executeJavaScript("Boolean(document.querySelector('.studio-shell'))")) throw new Error('Local desktop workspace did not render');
      const capture = await window.webContents.capturePage();
      fs.mkdirSync(dataRoot, { recursive: true });
      fs.writeFileSync(path.join(dataRoot, 'desktop.png'), capture.toPNG());
      window.close();
      if (window.isDestroyed() || window.isVisible()) throw new Error('Close did not hide the window');
      showWindow();
      console.log(JSON.stringify({ smoke: 'passed', backendPid: backend.child.pid, screenshot: path.join(dataRoot, 'desktop.png'), text: text.slice(0, 400) }));
      app.quit();
    }
    return true;
  } catch (error) {
    await closeBridges();
    if (backend) await backend.stop();
    origin = undefined;
    const help = attempt?.logOpened
      ? `日志：${logPath}\n可从应用菜单查看日志或重试。`
      : '本次尚未建立启动日志。请保留现有数据，可从应用菜单重试。';
    await showStatus('BenchThread 启动失败', `${error.message}\n\n${help}`);
    if (backgroundTest || smoke) console.error(error.message);
    if (smoke) { process.exitCode = 1; app.quit(); }
    else if (!quitting) recovery?.schedule('startup-failure');
    return false;
  } finally { starting = false; }
}

if (!app.requestSingleInstanceLock({ backgroundTest })) {
  app.quit();
} else {
  app.on('second-instance', (_event, _args, _cwd, data) => {
    if (!data?.backgroundTest) showWindow();
  });
  app.on('activate', () => {
    // A tray popup already owns focus; raising the main window would dismiss it.
    if (!showPreviewInactive && !trayPanel?.isVisible()) showWindow();
  });
  app.on('window-all-closed', () => {});
  app.on('before-quit', event => {
    event.preventDefault();
    if (quitting || exitCheck) return;
    recordLifecycle('before_quit', { reason: quitReason || 'app_event' });
    void (async () => {
      const force = new Promise(resolve => { exitCheck = () => resolve(true); });
      const accepted = await Promise.race([confirmDesktopQuit().catch(() => false), force]);
      if ((!accepted && !forcedQuit()) || !await flushWorkflowEdits({interactive: !forcedQuit()})) {
        exitCheck = undefined;
        quitReason = '';
        recordLifecycle('quit_cancelled');
        return;
      }
      quitting = true;
      exitCheck = undefined;
      try { stopMobileManagement?.(); } catch { console.warn('请检查本次临时登录目录是否已清理'); }
      await closeBridges();
      await backend?.stop();
      recovery?.cancel();
      globalShortcut.unregisterAll();
      computerPreviewPanel?.destroy();
      trayPanel?.destroy();
      tray?.destroy();
      try { uiBuild?.clean?.(); } catch { console.warn('未能清理临时桌面资源'); }
      recordLifecycle('cleanup_complete', { reason: quitReason || 'app_event', code: process.exitCode || 0 });
      app.exit(process.exitCode || 0);
    })();
  });
  process.on('SIGINT', () => requestQuit('signal_sigint'));
  process.on('SIGTERM', () => requestQuit('signal_sigterm'));
  if (managedE2E) {
    process.stdin.once('end', () => requestQuit('parent_eof'));
    process.stdin.resume();
  }
  app.whenReady().then(() => {
    if (!testInstance) app.setName('BenchThread');
    const appIcon = nativeImage.createFromPath(path.join(__dirname, 'assets/icon.png'));
    if (!app.isPackaged && !appIcon.isEmpty()) app.dock?.setIcon(appIcon);
    const desktopSession = session.fromPartition('persist:tcode-desktop');
    const { pageRequest } = require('./studio-page.cjs');
    desktopSession.webRequest.onBeforeSendHeaders((details, callback) => {
      const scoped = pageRequest(details, siteConnections?.pages, window && !window.isDestroyed() ? window.webContents.mainFrame : undefined);
      if (scoped) { callback(scoped); return; }
      // Only the primary workbench frame may use the text vault. Never pass
      // the native IPC credential to a renderer, a child frame or a preview.
      for (const key of Object.keys(details.requestHeaders)) {
        if (key.toLowerCase() === 'x-tcode-desktop-window') delete details.requestHeaders[key];
      }
      if (origin && backend?.token && window && !window.isDestroyed()
          && details.webContentsId === window.webContents.id
          && details.frame === window.webContents.mainFrame
          && window.webContents.getURL().split(/[?#]/)[0] === origin + '/desktop.html'
          && isLocalNavigation(details.url.replace(/^ws/, 'http'), origin)
          && /^\/(api\/(desktop\/(?:drafts|git|space(?:\/picked)?|compute|inference\/(?:choices|select|preview|status))|chat\/(?:guide|permission)|subagents\/chat|sessions\/[^/]+\/goal(\/action)?)|ws\/chat)$/.test(new URL(details.url).pathname)) {
        details.requestHeaders['X-TCode-Desktop-Window'] = createHash('sha256')
          .update('desktop-editor:' + backend.token).digest('hex');
      }
      // Cookies have no port boundary. Never leak our launch credential to a
      // different loopback service loaded by a preview or remote resource.
      if (!origin || !isLocalNavigation(details.url.replace(/^ws/, 'http'), origin)) {
        for (const key of Object.keys(details.requestHeaders)) {
          if (key.toLowerCase() === 'cookie') {
            details.requestHeaders[key] = details.requestHeaders[key].split(';').filter(
              item => !/^(tcode_desktop_gate|tcode_desktop_account|tcode_auth_session)=/.test(item.trim()),
            ).join(';');
          }
        }
      }
      callback({ requestHeaders: details.requestHeaders });
    });
    desktopSession.setPermissionRequestHandler((_contents, _permission, callback) => callback(false));
    desktopSession.setPermissionCheckHandler(() => false);
    const packagedDriver = path.join(process.resourcesPath, 'computer', 'cua-driver');
    const developmentDriver = process.env.TCODE_COMPUTER_DRIVER || path.join(projectRoot, 'desktop', 'vendor', 'cua-driver');
    const computerDriverPath = app.isPackaged ? packagedDriver : developmentDriver;
    let runningProcess = null, runningApplications = null, screenLocked = null, lockEvent = false, windowFeed;
    if (process.platform === 'darwin') {
      try {
        const native = require(computerNativePath);
        screenLocked = native.screenLocked;
        if (!backgroundTest) cursors.draw = native.taskCursor;
        if (process.env.TCODE_COMPUTER_NATIVE_IDENTITY !== '0') {
          ({runningProcess, runningApplications} = native);
          if (process.env.TCODE_COMPUTER_WINDOW_SIGNALS !== '0') windowFeed = native.windowFeed;
        }
      }
      catch { console.warn('Computer Use will verify processes with the driver.'); }
    }
    computer = new ComputerBroker({
      runtimeRoot, cursors, windowFeed, deferStorage: true,
      backgroundOnly: true,
      waitTextExecutable: path.join(path.dirname(computerNativePath), 'wait-text'),
      runningProcess, runningApplications,
      screenLocked: () => lockEvent || screenLocked?.() === true,
      enabled: false,
      driver: process.platform === 'darwin' && fs.existsSync(computerDriverPath) ? new McpDriverAdapter({
        executable: computerDriverPath,
        ...(process.platform === 'darwin' ? {
          ...nativeWindowTools(() => require(computerNativePath)),
          verifiedInput: (...args) => require(computerNativePath).verifiedInput(...args),
        } : {}),
        hostBundleId: app.isPackaged ? 'com.tcode.desktop' : 'com.github.Electron',
        // The SDK passes dylib paths to native dlopen, which cannot read inside ASAR.
        ...(app.isPackaged ? { sdkLoader: () => import(pathToFileURL(path.join(process.resourcesPath,
          'app.asar.unpacked', 'node_modules', '@trycua', 'cua-driver', 'dist', 'index.js')).href) } : {}),
      }) : null,
      onStateChange: emitComputerState,
      onPermissionRequired: requestComputerPermissionGuidance,
      hostPermissions: () => process.platform !== 'darwin' ? {accessibility:false, screen_recording:false} : ({ accessibility: systemPreferences.isTrustedAccessibilityClient(false),
        screen_recording: systemPreferences.getMediaAccessStatus('screen') === 'granted' }),
    });
    if (managedE2E && !app.isPackaged && process.env.TCODE_COMPUTER_TEST_EVIDENCE_APP) {
      const directory = path.join(projectRoot, '.tcode', 'computer-test-evidence', 'music-input');
      computer.onTestEvidence = require('./test/input-evidence.cjs').inputEvidence({
        directory, bundleId: process.env.TCODE_COMPUTER_TEST_EVIDENCE_APP, driver: computer.driver,
      });
    }
    window = new BrowserWindow({
      ...windowOptions,
      icon: appIcon,
      ...(showPreviewInactive ? { show:false } : {}),
      title: previewClients ? 'BenchThread · 客户端与额度（隔离体验）' : testInstance ? 'BenchThread · 独立测试' : 'BenchThread', width: 1440, height: 960, minWidth: 980, minHeight: 680,
      backgroundColor: '#f7f8f7',
      webPreferences: { session: desktopSession, preload: path.join(__dirname, 'preload.cjs'), nodeIntegration: false, contextIsolation: true, sandbox: true, backgroundThrottling: false, disableDialogs: backgroundTest },
    });
    if (testInstance) window.on('page-title-updated', event => event.preventDefault());
    window.on('focus', () => window.flashFrame(false));
    window.on('blur', () => {
      if (process.platform === 'darwin') {
        try { if (!require(computerNativePath).mouseButtonDown()) return; }
        catch { return; } // The trigger, Escape and in-window outside clicks still work.
      }
      window.webContents.send('desktop:computer-panel-outside');
    });
    installNativeHandlers(screenLocked);
    desktopSession.on('will-download', (event, item, contents) => {
      // Chromium owns the file picker and streaming write. Do not accept a
      // renderer-provided local destination or buffer entire artifacts in IPC.
      const downloadUrl = item.getURL();
      const owner = contents === window.webContents ? contents : undefined;
      const report = state => {
        if (owner && !owner.isDestroyed()) owner.send('desktop:download-result', { url: downloadUrl, state });
      };
      // Only a main-process fixture may supply a destination in a hidden test.
      // preventDefault cancels the item without emitting its "done" event.
      if (backgroundTest && !item.getSavePath()) {
        event.preventDefault();
        report('cancelled');
        return;
      }
      if (!backgroundTest) item.setSaveDialogOptions({ title: '保存到本地', buttonLabel: '保存' });
      item.once('done', async (_done, state) => {
        report(state);
        if (backgroundTest || state === 'cancelled') return;
        if (state !== 'completed') {
          await dialog.showMessageBox(window, { type: 'error', message: '文件未能保存', detail: '请检查网络和目标目录后重试。' });
          return;
        }
        const result = await dialog.showMessageBox(window, { message: '文件已保存', detail: item.getSavePath(), buttons: ['在 Finder 中显示', '完成'], defaultId: 1 });
        if (result.response === 0) shell.showItemInFolder(item.getSavePath());
      });
    });
    window.on('close', event => { if (!quitting) { event.preventDefault(); window.hide(); } });
    window.webContents.on('render-process-gone', () => siteConnections?.closePages());
    window.webContents.on('did-start-navigation', (_, details, inPlace, main) => {
      if (typeof details === 'object' ? details.isMainFrame && !details.isSameDocument : main && !inPlace)
        siteConnections?.closePages();
    });
    window.webContents.on('will-navigate', (event, url) => {
      if (!origin || !isLocalNavigation(url, origin)) { event.preventDefault(); void openExternal(url); }
    });
    window.webContents.on('will-redirect', (event, url) => {
      if (!origin || !isLocalNavigation(url, origin)) event.preventDefault();
    });
    window.webContents.setWindowOpenHandler(({ url, frameName, referrer }) => {
      const target = servicePreviewTarget(url);
      if (target) {
        void projectRequests().then(request => openServicePreview({ BrowserWindow, session, request, target, parent: window, background: backgroundTest }))
          .catch(() => dialog.showMessageBox(window, { type: 'warning', message: '无法打开沙箱服务预览' }));
        return { action: 'deny' };
      }
      // 仅允许主界面的只读研究地图空窗口；不继承原生能力桥。
      if (isResearchMapPopup({ url, frameName, referrer }, origin)) {
        return { action: 'allow', overrideBrowserWindowOptions: { title: '研究地图', width: 1280, height: 900,
          ...(backgroundTest ? hiddenWindow : {}),
          webPreferences: { preload: '', nodeIntegration: false, contextIsolation: true, sandbox: true, disableDialogs: backgroundTest } } };
      }
      void openExternal(url); return { action: 'deny' };
    });
    window.webContents.on('did-create-window', child => {
      child.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
      child.webContents.on('will-navigate', event => event.preventDefault());
      child.webContents.on('will-redirect', event => event.preventDefault());
      child.webContents.on('will-attach-webview', event => event.preventDefault());
    });
    window.webContents.on('will-attach-webview', event => event.preventDefault());
    window.webContents.on('did-fail-load', (_event, code, description, url, isMainFrame) => {
      if (!isMainFrame || code === -3 || quitting) return; // Cancelled navigations are expected during reload.
      recordLifecycle('page_load_failed', { code, description });
      if (origin && isLocalNavigation(url, origin)) {
        void showStatus('界面加载失败', '请从“显示”菜单选择“重新加载”重试。已保存的会话与交互界面仍保留在本地。');
      }
    });
    window.webContents.on('render-process-gone', (_event, details) => {
      recordLifecycle('renderer_exit', { reason: String(details?.reason || 'unknown'), exit_code: Number(details?.exitCode || 0) });
      if (!quitting) recovery?.schedule('renderer-exit');
    });
    recovery = createRecoveryController({
      healthCheck: backendHealthy,
      restart: async () => {
        if (!await start()) throw new Error('BenchThread 本地服务重启失败');
      },
      onHealthy: async reason => {
        if (reason === 'renderer-exit' && origin && !quitting && !window.isDestroyed()) {
          await window.loadURL(`${origin}/desktop.html`);
        }
      },
    });
    powerMonitor.on('resume', () => {
      computer?.revoke('system_resume');
      emitComputerState();
      // macOS may report resume before sockets and network routes are usable.
      setTimeout(() => recovery?.recover('system-resume').catch(() => {}), 750);
    });
    powerMonitor.on('suspend', () => { computer?.revoke('system_suspend'); emitComputerState(); });
    powerMonitor.on('lock-screen', () => { lockEvent = true; computer?.revoke('screen_locked'); emitComputerState(); });
    powerMonitor.on('unlock-screen', () => { lockEvent = false; });
    if (!backgroundTest) {
      const icons = createTrayIcons(nativeImage);
      tray = new Tray(icons.idle);
      trayPanel = createTrayPanel({ BrowserWindow, ipcMain, screen, tray, icons,
        getState: () => computer?.publicState(), getPreview: computerPreview,
        showWindow, quit: () => requestQuit('tray_quit') });
    }
    computerPreviewPanel = createComputerPreview({ host: window, WebContentsView, ipcMain, desktopCapturer,
      getState: () => computer?.publicState(), getTargets: () => computer?.previewTargets() || [],
      stop: () => { computer?.revoke('emergency_stop'); emitComputerState(); } });
    if (computer) computer.watchWindow = key => computerPreviewPanel?.watchWindow(key);
    Menu.setApplicationMenu(backgroundTest ? null : Menu.buildFromTemplate([
      { label: 'BenchThread', submenu: [
        { label: '关于 BenchThread', click: () => dialog.showMessageBox(window, { message: 'BenchThread', detail: '关闭窗口后任务继续运行。系统唤醒或本地服务异常退出后会自动恢复；远程任务沿用原任务编号继续跟踪。' }) },
        { label: '打开运行数据目录', click: () => shell.openPath(runtimeRoot) },
        { label: '查看启动日志', click: () => shell.showItemInFolder(logPath) },
        { label: '重启本地服务…', click: async () => {
          const result = await dialog.showMessageBox(window, { message: '重启本地服务？', detail: '本地执行会中断。此操作不发送远程任务取消请求。', buttons: ['重启', '取消'], defaultId: 1, cancelId: 1 });
          if (result.response === 0 && await flushWorkflowEdits()) void start();
        } },
        { type: 'separator' }, { role: 'hide' }, { role: 'hideOthers' }, { role: 'unhide' },
        { type: 'separator' }, { label: '退出 BenchThread', accelerator: 'Command+Q', click: () => app.quit() },
      ] },
      { label: '编辑', submenu: [{ role: 'undo' }, { role: 'redo' }, { type: 'separator' }, { role: 'cut' }, { role: 'copy' }, { role: 'paste' }, { role: 'selectAll' }] },
      { label: '显示', submenu: [
        { label: '显示主窗口', accelerator: 'Command+1', click: showWindow },
        { label: '菜单栏电脑控制状态', accelerator: 'Command+Option+U', click: () => trayPanel?.toggle() },
        { label: '电脑操作预览', click: () => { showWindow(); computerPreviewPanel?.reopen(); } },
        { label: '电脑控制面板', accelerator: 'Control+Option+C', click: () => requestComputerPanelOpen() },
        { label: '重新加载', accelerator: 'Command+R', click: () => {
          if (!origin) { void start(); return; }
          void reloadDesktopPage(window.webContents, origin);
        } },
        { label: '启用全局快捷键 ⌘⇧Space', type: 'checkbox', checked: false, click: item => {
          if (item.checked) { registerShortcut(); item.checked = shortcutEnabled; }
          else { globalShortcut.unregisterAll(); shortcutEnabled = false; }
        } },
        { role: 'toggleDevTools' }, { role: 'resetZoom' }, { role: 'zoomIn' }, { role: 'zoomOut' }, { role: 'togglefullscreen' },
      ] },
      { role: 'windowMenu' },
    ]));
    void start({ coldStart: true });
  });
}
