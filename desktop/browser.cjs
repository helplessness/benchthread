// TCode-owned Chromium renderer. No preload, host cookies, files, or native IPC.
const net = require('node:net');
const ipc = require('./bridge-ipc.cjs');
const dns = require('node:dns').promises;
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const { hiddenWindow } = require('./test-ui.cjs');
const browserPage = require('./browser-page.cjs');
const {checkedRegions, maskImage} = require('./capture-privacy.cjs');
const {pageToken, quickCommand} = require('./browser-quick.cjs');

const {waitForPage, currentRead, readStillValid, provenLink, awaitSearchScript, awaitNavigation, prioritizeLink, prepareLink,
  assetBudget, noteTransport, scriptBodyBudget, scrollLanding, scrollPositions, looksLikeLogin} = require('./browser-loading.cjs');

function scrollGoal(guard, parallelPublic) {
  if (guard?.kind !== 'scroll' || guard.expected_search ||
      !guard.url?.startsWith('https://') || looksLikeLogin(guard.url)) return;
  const {url,expected_link:link,expected_scroll:dy} = guard;
  if (guard.next_history) {
    // A scroll-only plan cannot also require history. Keep the full controls if the hints conflict.
    if (parallelPublic && guard.next_history === true && !guard.scroll_only && !guard.final_scroll && link == null && dy == null)
      return {url,history:true};
    return;
  }
  if (typeof link === 'string' && link.trim() && link.length <= 160 && dy == null)
    return {url,link:link.replace(/\s+/g,' ').trim().toLowerCase()};
  const tail = !!parallelPublic && !guard.upcoming_links;
  if (link == null && Number.isInteger(dy) && dy && Math.abs(dy) <= 2400)
    return {url,dy,tail:tail && guard.scroll_only === true && !guard.final_scroll};
  if (guard.final_scroll === true && link == null && dy == null) return {url,tail};
}

function scrollReceipt(goal, sample) {
  return {goal, target:sample.target, height:sample.height, y:sample.y};
}

// A guarded return is an explicit one-entry move in the current isolated
// tab. Chromium may omit script-driven entries from canGoBack()/goBack().
// Never reload a remembered URL or skip over an unknown entry.
function moveHistory(page, args) {
  const wc = page.contents || page.window.webContents;
  const history = wc.navigationHistory;
  const back = args.action === 'back';
  const beforeURL = wc.getURL();
  const {guard} = args;
  if (!guard) {
    if (back ? history.canGoBack() : history.canGoForward()) {
      if (back) history.goBack(); else history.goForward();
      return {beforeURL};
    }
    return null;
  }
  const current = history.getActiveIndex();
  const index = current + (back ? -1 : 1);
  const target = guard.visit;
  if (guard.kind !== 'history' || page.takenOver || page.profile || page.manual || page.loadingDocument
      || page.closed || page.httpStatus !== 200 || args.page_revision !== page.revision
      || !target || typeof target.url !== 'string' || current !== guard.source_index ||
      index < 0 || index !== target.index || index >= history.length()
      || beforeURL !== guard.url || beforeURL === target.url
      || history.getEntryAtIndex(current)?.url !== beforeURL || history.getEntryAtIndex(index)?.url !== target.url
      || !target.url.startsWith('https://') || new URL(target.url).origin !== new URL(beforeURL).origin
      || looksLikeLogin(target.url)) throw new Error('stale_ref: browser history changed');
  history.goToIndex(index);
  return {beforeURL, index, destination:target.url};
}
const specialIPv6 = new net.BlockList();
// Match the backend's default-deny treatment of the special-purpose block;
// in particular `2001:2::/48` is not a public browser destination.
specialIPv6.addSubnet('2001::', 23, 'ipv6');
specialIPv6.addSubnet('3fff::', 20, 'ipv6');

function publicAddress(address) {
  if (net.isIP(address) === 4) {
    const [a, b] = address.split('.').map(Number);
    return !(a === 0 || a === 10 || a === 127 || a >= 224 || a === 169 && b === 254
      || a === 172 && b >= 16 && b <= 31 || a === 192 && [0, 168].includes(b)
      || a === 100 && b >= 64 && b <= 127 || a === 198 && [18, 19, 51].includes(b)
      || a === 203 && b === 0);
  }
  return net.isIP(address) === 6 && /^[23][0-9a-f]{3}:/i.test(address)
    && !specialIPv6.check(address, 'ipv6') && !/^2001:db8:/i.test(address);
}
// A system HTTP proxy resolves the CONNECT hostname itself. Some desktop
// proxies return benchmark addresses to the OS instead of the site's IP.
// Only the manual Bing view can use this route. Never dial a synthetic
// address directly or relax the public-address policy for Agent requests.
const bingHosts = new Set(['www.bing.com', 'cn.bing.com', 'bing.com', 'r.bing.com', 'th.bing.com', 's.cn.bing.net', 'cn.bing.net']);
const proxyPlaceholders = new net.BlockList();
proxyPlaceholders.addSubnet('198.18.0.0', 15);
proxyPlaceholders.addSubnet('2001:2::', 48, 'ipv6');
async function proxiedBing(url, blocked, manualSession) {
  if (!manualSession || url.protocol !== 'https:' || url.port || !bingHosts.has(url.hostname)) return false;
  if (!blocked.every(({ address }) => proxyPlaceholders.check(address, net.isIPv6(address) ? 'ipv6' : 'ipv4'))) return false;
  // Require a single existing local proxy, without a DIRECT fallback.
  const route = await manualSession.resolveProxy(url.href);
  return /^(?:PROXY|HTTPS) (?:127\.0\.0\.1|\[::1\]|localhost):\d{1,5}$/i.test(route);
}
// A page can request dozens of scripts and fonts from one origin at once.
// Share only an outstanding OS lookup in that page. Do not cache an answer
// (even for a few seconds), or a decision to allow a URL.
async function resolveAddresses(hostname, pending) {
  const active = pending?.get(hostname);
  if (active) return active;
  let timer;
  const lookup = Promise.race([dns.lookup(hostname, {all:true}), new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error('browser_url_blocked: DNS lookup timed out')), 15000);
  })]);
  pending?.set(hostname, lookup);
  try { return await lookup; }
  finally {
    clearTimeout(timer);
    if (pending?.get(hostname) === lookup) pending.delete(hostname);
  }
}

async function allowedURL(value, manualSession, pending) {
  const url = new URL(value);
  if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) throw new Error('browser_url_blocked');
  const hostname = url.hostname.replace(/^\[|\]$/g, '').replace(/\.$/, '');
  if (/^(localhost)$/i.test(hostname) || /\.(local|localhost|internal)$/i.test(hostname)) throw new Error('browser_url_blocked');
  const addresses = net.isIP(hostname) ? [{ address: hostname }] : await resolveAddresses(hostname, pending);
  const blocked = addresses.filter(item => !publicAddress(item.address));
  if (!addresses.length || (blocked.length && !await proxiedBing(url, blocked, manualSession))) throw new Error('browser_url_blocked');
  return url.href;
}

const LOGIN_FORM = `Array.from(document.querySelectorAll('input[type=password],input[autocomplete=one-time-code],input[autocomplete=username]')).some(el => el.getClientRects().length > 0)`;

const PUBLIC_SEARCH = {
  bing: { origin:'https://www.bing.com', path:'/search', selector:'#b_results > li.b_algo h2 a' },
  duckduckgo: { origin:'https://duckduckgo.com', path:'/', selector:'a[data-testid="result-title-a"]' },
};

function publicSearchResult(row, engine, pageURL) {
  try {
    let url = new URL(row.href, pageURL);
    if (engine === 'bing' && url.origin === PUBLIC_SEARCH.bing.origin && url.pathname === '/ck/a') {
      const encoded = url.searchParams.get('u') || '';
      if (!/^a1[A-Za-z0-9_-]+={0,2}$/.test(encoded)) return null;
      url = new URL(Buffer.from(encoded.slice(2), 'base64url').toString('utf8'));
    } else if (engine === 'duckduckgo' && url.origin === PUBLIC_SEARCH.duckduckgo.origin && url.pathname === '/l/') {
      url = new URL(url.searchParams.get('uddg'));
    }
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password ||
        url.origin === PUBLIC_SEARCH[engine].origin || !row.title || url.href.length > 512) return null;
    return {url:url.href, title:row.title};
  } catch { return null; }
}

class DesktopBrowser {
  constructor({ BrowserWindow, WebContentsView, session, dialog, shell, Menu, cursors, background = false }) {
    this.cursors = cursors;
    this.background = background;
    this.dialog = dialog; this.shell = shell; this.Menu = Menu;
    this.BrowserWindow = BrowserWindow; this.WebContentsView = WebContentsView; this.session = session;
    this.pages = new Map(); this.accountSessions = new Map(); this.accountBusy = new Set(); this.secret = crypto.randomBytes(32).toString('hex');
    this.lease = ipc.shortDirectory();
    this.root = this.lease.root;
    this.socket = path.join(this.root, 'bridge.sock');
    this.connections = new Set();
    this.seenRequests = new Set();
    this.server = net.createServer(socket => {
      this.connections.add(socket);
      socket.once('close', () => this.connections.delete(socket));
      if (!ipc.stillOwned(this.socket, this.socketIdentity)) return socket.destroy();
      const nonce = crypto.randomBytes(32).toString('hex');
      socket.write(nonce + '\n');
      let buffer = ''; socket.setTimeout(10000, () => socket.destroy());
      socket.setEncoding('utf8');
      socket.on('error', () => {});
      socket.on('data', chunk => {
        buffer += chunk;
        if (Buffer.byteLength(buffer) > 140000) return socket.destroy();
        if (!buffer.includes('\n')) return;
        socket.removeAllListeners('data');
        let request;
        try {
          const {body, proof} = JSON.parse(buffer.split('\n')[0]);
          if (typeof body !== 'string' || Buffer.byteLength(body) > 65536 ||
              typeof proof !== 'string' || !/^[a-f0-9]{64}$/.test(proof) ||
              !ipc.stillOwned(this.socket, this.socketIdentity)) throw new Error('unauthorized');
          const expected = crypto.createHmac('sha256', Buffer.from(this.secret, 'hex'))
            .update(nonce + ':' + body).digest();
          if (!crypto.timingSafeEqual(Buffer.from(proof, 'hex'), expected)) throw new Error('unauthorized');
          request = JSON.parse(body);
          if (!/^[a-f0-9]{32}$/.test(request.request_id) || this.seenRequests.has(request.request_id)
              || this.seenRequests.size >= 100000) throw new Error('unauthorized');
          this.seenRequests.add(request.request_id);
          socket.setTimeout(12 * 60 * 1000);
        } catch { socket.end(JSON.stringify({ error: 'unauthorized' }) + '\n'); return; }
        const controller = new AbortController();
        socket.once('close', () => controller.abort());
        const progress = request.login_confirmation === true ? value => socket.write(JSON.stringify(value) + '\n') : undefined;
        const result = request.account ? this.manageAccount(request) : this.execute(request, progress, controller.signal);
        result.then(result => socket.end(JSON.stringify(result) + '\n'))
          .catch(error => socket.end(JSON.stringify({ error: String(error.message).slice(0, 300) }) + '\n'));
      });
    });
  }
  async start() {
    this.socketIdentity = await ipc.listen(this.server, this.socket);
  }
  startupPayload() { return { socket_path: this.socket, secret: this.secret }; }
  async openBlank(sessionName) {
    if (typeof sessionName !== 'string' || !/^manual-browser-[\w-]{1,145}$/.test(sessionName)) throw new Error('invalid_browser_scope');
    const key = crypto.createHash('sha256').update('desktop-ui:' + sessionName).digest('hex');
    const page = await this.create(key, { session: sessionName });
    page.manual = true;
    await page.contents.loadURL('about:blank');
  }
  async reset() {
    for (const page of this.pages.values()) { this.detach(page); page.closed = true; if (page.view && !page.contents.isDestroyed()) page.contents.close(); if (!page.window.isDestroyed()) page.window.destroy(); }
    this.pages.clear();
    await Promise.all([...this.accountSessions.values()].map(session => session.clearStorageData()));
    this.accountSessions.clear();
  }
  async stop() {
    await new Promise(resolve => {
      this.server.close(resolve);
      for (const socket of this.connections) socket.destroy();
    });
    ipc.retireSocket(this.socket, this.socketIdentity);
    this.socketIdentity = null;
    this.secret = crypto.randomBytes(32).toString('hex');
    this.seenRequests.clear();
    await this.reset();
    ipc.retireDirectory(this.lease);
  }
  control(sessionName, action) {
    if (typeof sessionName !== 'string' || !/^[\w.-]{1,160}$/.test(sessionName) || !['takeover', 'release', 'return_login', 'cancel_login', 'status'].includes(action)) throw new Error('invalid_browser_control');
    const matches = [...this.pages.values()].filter(item => item.session === sessionName && !item.closed && !item.window.isDestroyed());
    if (matches.length > 1) throw new Error('ambiguous_browser_session');
    const page = matches[0];
    if (!page) throw new Error('browser_session_missing');
    if (action === 'status') return Promise.resolve({success: true, control_mode: page.takenOver ? 'human' : 'agent', waiting_login: !!page.loginWait});
    if (action === 'cancel_login') {
      if (!page.loginWait) throw new Error('browser_login_not_pending');
      page.loginWait(false);
      return this.control(sessionName, 'release');
    }
    if (action === 'return_login') {
      if (!page.loginWait || !page.takenOver) throw new Error('browser_login_not_pending');
      this.control(sessionName, 'release');
      page.loginWait(true);
      return Promise.resolve({ success: true, control_mode: 'agent' });
    }
    if (action === 'takeover' && page.takenOver) return Promise.resolve({ success: true, control_mode: 'human' });
    if (action === 'takeover' && page.parallelPublic) page.takeoverPending = true;
    const run = () => {
      if (page.closed || page.window.isDestroyed()) throw new Error('browser_session_closed');
      page.takenOver = action === 'takeover';
      if (page.takenOver) {
        page.takeoverPending = false;
        this.cursors?.hide(page);
        page.preparedLink?.release();
        page.assets?.release();
        page.linkPriority?.release();
        page.agentControl = new Promise(resolve => { page.resumeAgent = resolve; });
      } else {
        page.resumeAgent?.(); page.resumeAgent = null; page.agentControl = Promise.resolve();
      }
      if (!page.takenOver) { this.detach(page); page.revision++; page.context = null; }
      return { success: true, control_mode: page.takenOver ? 'human' : 'agent' };
    };
    if (action === 'release' && page.takenOver) return Promise.resolve(run());
    const next = page.tail.then(run, run);
    page.tail = next.catch(() => {});
    return next;
  }
  input(sessionName, payload) {
    if (typeof sessionName !== 'string' || !/^[\w.-]{1,160}$/.test(sessionName) || !payload || typeof payload !== 'object') throw new Error('invalid_browser_input');
    const page = [...this.pages.values()].reverse().find(item => item.session === sessionName && !item.closed && !item.window.isDestroyed());
    if (!page) throw new Error('browser_session_missing');
    const run = async () => {
      if (!page.takenOver) throw new Error('browser_human_control_required');
      const wc = page.contents || page.window.webContents;
      const action = String(payload.action || '');
      if (page.loginBlocking && action === 'observe') return { success: true };
      if (action === 'observe') {
        return this.action(page, { action: 'observe' });
      } else if (action === 'click') {
        const x = Number(payload.x); const y = Number(payload.y);
        if (!Number.isFinite(x) || !Number.isFinite(y) || x < 0 || y < 0 || x > 10000 || y > 10000) throw new Error('invalid_browser_input');
        wc.sendInputEvent({ type: 'mouseDown', x, y, button: 'left', clickCount: 1 });
        wc.sendInputEvent({ type: 'mouseUp', x, y, button: 'left', clickCount: 1 });
      } else if (action === 'scroll') {
        const deltaX = Number(payload.deltaX || 0); const deltaY = Number(payload.deltaY || 0);
        if (!Number.isFinite(deltaX) || !Number.isFinite(deltaY)) throw new Error('invalid_browser_input');
        wc.sendInputEvent({ type: 'mouseWheel', x: 0, y: 0, deltaX: Math.max(-2000, Math.min(2000, deltaX)), deltaY: Math.max(-2000, Math.min(2000, deltaY)) });
      } else if (action === 'key') {
        const key = String(payload.key || '').slice(0, 64);
        const keyCode = ({ Enter: 'Return', ArrowDown: 'Down', ArrowUp: 'Up', ArrowLeft: 'Left', ArrowRight: 'Right' })[key] || key;
        if (!keyCode) throw new Error('invalid_browser_input');
        wc.sendInputEvent({ type: 'keyDown', keyCode }); wc.sendInputEvent({ type: 'keyUp', keyCode });
      } else if (action === 'text') {
        const value = String(payload.text || '').slice(0, 4000);
        if (!value) throw new Error('invalid_browser_input');
        await wc.insertText(value);
      } else throw new Error('invalid_browser_input');
      return page.loginBlocking ? { success: true } : { success: true, ...await this.action(page, { action: 'observe' }) };
    };
    const next = page.tail.then(run, run); page.tail = next.catch(() => {}); return next;
  }
  async manageAccount({account, profile, url}) {
    if (!/^[a-f0-9]{64}$/.test(profile) || !['login','logout'].includes(account)) throw new Error('invalid_browser_account');
    if (this.background && account === 'login') throw new Error('interactive_login_unavailable_in_background_test');
    if (this.accountBusy.has(profile)) throw new Error('browser_account_busy');
    this.accountBusy.add(profile);
    try {
      if (account === 'logout') {
        for (const page of [...this.pages.values()]) {
          if (page.profile === profile) await this.action(page, {action:'close'});
        }
        const isolated = this.accountSessions.get(profile);
        if (isolated) {
          await isolated.clearStorageData();
          await isolated.clearCache();
          this.accountSessions.delete(profile);
        }
        return {ok:true, state:'local_session_cleared'};
      }
      await allowedURL(url);
      const key = 'account:' + profile;
      let page = this.pages.get(key);
      if (!page) {
        page = await this.create(key, {session:'account-' + profile}, profile);
        const host = new URL(url).hostname;
        const sameSite = host.replace(/^(www|passport)\./, '');
        const renderHost = value => page.window.setTitle(`BenchThread 登录 — ${new URL(value).hostname || host}`);
        page.window.setTitle(`BenchThread 登录 — ${host}`);
        for (const event of ['will-navigate', 'will-redirect']) {
          page.contents.on(event, (navigation, target) => {
            const next = new URL(typeof target === 'string' ? target : navigation.url);
            if (next.protocol !== 'https:' || next.hostname !== sameSite && !next.hostname.endsWith('.' + sameSite)) {
              navigation.preventDefault();
            }
          });
        }
        page.contents.on('did-navigate', (_event, value) => renderHost(value));
      }
      page.takenOver = true;
      page.window.show();
      // Opening an interactive window is not proof the user is authenticated.
      void this.navigate(page.contents, url).catch(() => {});
      return {ok:true, state:'login_window_opened'};
    } finally {
      this.accountBusy.delete(profile);
    }
  }
  async create(key, args, profile = '', verifiedOpen) {
    if (this.pages.size >= 4) throw new Error('browser_session_limit: close an existing browser session');
    const existing = profile && this.accountSessions.get(profile);
    // A random, non-persistent partition can reuse cacheable resources within
    // one public session. Never share HTTP cache with accounts or later tasks.
    const isolated = existing || this.session.fromPartition(`tcode-browser-${crypto.randomBytes(16).toString('hex')}`,
      { cache: !profile && !args.public_read_fallback && !args.channel });
    if (profile) this.accountSessions.set(profile, isolated);
    isolated.setPermissionRequestHandler((_wc, _permission, callback) => callback(false));
    isolated.setPermissionCheckHandler(() => false);
    // Start one connection while Chromium constructs the hidden renderer.
    // Only execute() can supply the checked initial destination. The actual
    // GET and every redirect still go through their normal URL checks.
    if (verifiedOpen && !profile && args.parallel_public && args.action === 'open' &&
        args.screenshot_mode === 'never' && !args.channel && !args.public_read_fallback &&
        args.guard?.kind === 'open' && args.guard.url === args.url &&
        verifiedOpen.startsWith('https://') && !looksLikeLogin(verifiedOpen)) {
      try { isolated.preconnect?.({url:new URL(verifiedOpen).origin, numSockets:1}); }
      catch { /* A transport hint is never required for navigation. */ }
    }
    if (!existing) isolated.on('will-download', (event, item) => {
      if (this.background || profile || args.parallel_public) return event.preventDefault();
      if (!page.takenOver || !page.downloadsEnabled) return event.preventDefault();
      const record = { id: crypto.randomUUID(), name: item.getFilename(), state: 'progressing', received: 0, total: item.getTotalBytes() };
      page.downloads.unshift(record); page.downloads.length = Math.min(page.downloads.length, 50);
      item.on('updated', (_event, state) => { record.state = state; record.received = item.getReceivedBytes(); });
      item.once('done', (_event, state) => { record.state = state; record.path = item.getSavePath(); });
    });
    // Track resource IDs within this temporary page. Pending data can extend
    // the search for a missing target. It is never a readiness requirement.
    const dataRequests = new Set();
    const scriptRequests = new Set();
    const largeScripts = new Map();
    let resourceLookups = new Map();
    if (!profile && !args.channel && !args.public_read_fallback) {
      isolated.webRequest.onResponseStarted?.(details => {
        const budget = scriptBodyBudget(page, details);
        if (budget) largeScripts.set(details.id, budget);
      });
      const finished = ({id, statusCode}, failed) => {
        dataRequests.delete(id);
        scriptRequests.delete(id);
        largeScripts.delete(id);
        page.assets?.finish(id);
        if (page.mainRead && page.mainRead.id === id) {
          if (failed || statusCode !== 200) page.mainRead = null;
          else page.mainRead.finished = true;
        }
      };
      isolated.webRequest.onCompleted?.(details => finished(details, false));
      isolated.webRequest.onErrorOccurred?.(details => finished(details, true));
    }
    isolated.webRequest.onBeforeRequest(async (details, callback) => {
      if (args.public_read_fallback && (!['GET', 'HEAD'].includes(details.method)
          || (details.resourceType === 'mainFrame' && (new URL(details.url).origin !== new URL(args.url).origin
              || looksLikeLogin(details.url))))) {
        if (details.resourceType === 'mainFrame') page.publicReadBlocked = true;
        return callback({cancel:true});
      }
      // Data/blob resources remain inside the sandbox; never allow them as a document.
      if (['image', 'font', 'stylesheet'].includes(details.resourceType) && /^(data|blob):/.test(details.url)) return callback({});
      // Keep an outgoing burst in its original document's lookup group.
      // A commit can clear the ID sets while these callbacks are suspended.
      const lookups = resourceLookups;
      const asset = page.assets?.defer(details);
      if (asset) {
        await asset;
        if (page.closed || page.contents.isDestroyed()) return callback({cancel:true});
      }
      if (details.resourceType === 'script' && details.method === 'GET' && !profile && !args.channel &&
          !args.public_read_fallback && !page.closed && !page.manual && !page.takenOver && page.loadingDocument &&
          !page.awaitingCommit && scriptRequests.size < 128 && details.frame === page.contents.mainFrame &&
          page.contents.getURL().startsWith('https://') && details.url.startsWith(new URL(page.contents.getURL()).origin + '/'))
        scriptRequests.add(details.id);
      const data = details.resourceType === 'xhr' && !profile && !args.channel && !args.public_read_fallback &&
          !page.closed && !page.manual && !page.takenOver && dataRequests.size < 128 &&
          page.contents.getURL().startsWith('https://') && details.url.startsWith(new URL(page.contents.getURL()).origin + '/');
      if (data) {
        dataRequests.add(details.id);
        // The navigation event releases the short handoff. Re-check the
        // frame before letting the in-progress navigation take priority.
        const handoff = page.preparedLink?.defer(details);
        if (handoff) {
          await handoff;
          if (page.closed || page.contents.isDestroyed()) return callback({cancel:true});
        }
        const pause = page.linkPriority?.defer(details);
        if (pause) {
          await pause;
          if (page.closed || page.contents.isDestroyed()) return callback({cancel:true});
        }
      }
      const shareLookup = !profile && !page.manual && !page.takenOver && !args.channel && !args.public_read_fallback &&
        (['script', 'font', 'stylesheet', 'image'].includes(details.resourceType) ||
         (data && details.method === 'GET'));
      if (details.resourceType === 'mainFrame') page.mainRead = null;
      const follow = details.resourceType === 'mainFrame' && details.method === 'GET' && page.linkPriority &&
        page.awaitingCommit && !profile && !args.channel && !args.public_read_fallback && !page.manual && !page.takenOver;
      const read = follow && (page.mainRead = {id:details.id, url:details.url, sequence:page.navigationSequence});
      allowedURL(details.url, page.manual && page.takenOver ? isolated : undefined,
        shareLookup ? lookups : undefined).then(() => {
        if (read) read.allowed = true;
        callback({});
      }).catch(() => {
        if (details.resourceType === 'mainFrame') page.navigationError = 'browser_url_blocked';
        callback({ cancel: true });
      });
    });
    const window = new this.BrowserWindow({ title: 'BenchThread 浏览器', width: 1200, height: 850, show: false,
      ...(this.background || args.parallel_public ? hiddenWindow : {}),
      webPreferences: { session: isolated, sandbox: true, contextIsolation: true, nodeIntegration: false,
        webSecurity: true, allowRunningInsecureContent: false, devTools: false, disableDialogs: this.background || !!args.parallel_public } });
    const view = this.WebContentsView ? new this.WebContentsView({ webPreferences: { session: isolated, sandbox: true, contextIsolation: true, nodeIntegration: false, webSecurity: true, devTools: false, backgroundThrottling: false, disableDialogs: this.background || !!args.parallel_public } }) : null;
    const contents = view ? view.webContents : window.webContents;
    if (view) { window.contentView.addChildView(view); view.setBounds({ x: 0, y: 0, width: 1200, height: 850 }); }
    contents.on('will-attach-webview', event => event.preventDefault());
    const page = { window, view, contents, profile, host: null, session: args.session, revision: 0, context: null, closed: false, takenOver: false, forceClose: false, fitWidth: false, history: [], downloads: [], downloadsEnabled: false, navigationPending: false, navigationError: '', agentControl: Promise.resolve(), resumeAgent: null, results: new Map(), tail: Promise.resolve() };
    page.parallelPublic = !!args.parallel_public;
    if (page.parallelPublic) contents.setAudioMuted(true);
    contents.setWindowOpenHandler(({ url }) => page.parallelPublic ? { action: 'deny' } : this.openInNewPage(page, url));
    window.on('close', event => {
      if (page.forceClose) return;
      event.preventDefault();
      if (key.startsWith('account:')) { void this.action(page, {action:'close'}); return; }
      page.takenOver = false; page.resumeAgent?.(); page.resumeAgent = null;
      window.hide();
    });
    window.on('closed', () => {
      this.cursors?.remove(page);
      page.assets?.release();
      page.closed = true;
      if (this.pages.get(key) === page) this.pages.delete(key);
      if (!profile) { void isolated.clearStorageData(); void isolated.clearCache?.(); }
    });
    page.dataRequests = dataRequests;
    page.scriptRequests = scriptRequests;
    page.largeScripts = largeScripts;
    page.navigationSequence = 0;
    contents.on('did-start-navigation', (event, _url, sameDocument, mainFrame) => {
      if ((event.isMainFrame ?? mainFrame) && !(event.isSameDocument ?? sameDocument)) {
        page.navigationSequence++;
        page.mainRead = null;
        page.earlyRead = null;
        page.awaitingCommit = page.loadingDocument = true;
      }
    });
    contents.on('did-redirect-navigation', (event, _url, _sameDocument, mainFrame) => {
      if (event.isMainFrame ?? mainFrame) {
        page.mainRead = null;
        page.linkPriority?.release();
      }
    });
    contents.on('did-fail-load', (_event, _code, _reason, _url, mainFrame) => {
      if (mainFrame) page.mainRead = null;
    });
    const loaded = () => {
      page.loadingDocument = page.awaitingCommit = false;
      page.earlyRead = null;
      page.assets?.ready();
    };
    contents.on('dom-ready', loaded);
    contents.on('did-stop-loading', loaded);
    contents.on('did-navigate', (_event, _url, status) => {
      page.assets?.release();
      dataRequests.clear();
      scriptRequests.clear();
      largeScripts.clear();
      resourceLookups = new Map();
      page.awaitingCommit = false;
      page.earlyRead = null;
      page.quickLast = null;
      page.httpStatus = status; page.context = null; page.revision++;
      page.documentNumber = (page.documentNumber || 0) + 1;
      page.documentId = crypto.randomUUID();
      page.assetPlan?.commit();
      page.navigationError = '';
      page.failedURL = '';
      const history = contents.navigationHistory;
      if (page.manual && history.getActiveIndex() === 1 && history.getEntryAtIndex(0)?.url === 'about:blank') {
        history.removeEntryAtIndex(0);
      }
    });
    contents.on('did-navigate-in-page', () => { page.revision++; });
    contents.on('did-finish-load', () => {
      if (page.manual && contents.getURL() === 'about:blank') return;
      page.history.unshift({ url: contents.getURL(), title: contents.getTitle(), time: Date.now() });
      page.history.length = Math.min(page.history.length, 100);
      if (page.fitWidth && page.host) void this.fit(page).catch(() => {});
    });
    contents.debugger.attach('1.3');
    this.pages.set(key, page);
    // A slow page must retain its own identity even if its first pointer
    // action comes after a faster sibling has already finished.
    if (page.parallelPublic) this.cursors?.reserve(page);
    return page;
  }
  detach(page) {
    this.cursors?.hide(page);
    page.quickLast = null;
    if (page.host && !page.host.isDestroyed()) page.host.contentView.removeChildView(page.view);
    page.host = null;
  }
  showActionPoint(page, point) {
    if (!this.cursors || page.takenOver || page.manual || page.profile || page.closed) return;
    const host = page.host;
    if (!point || !host || host.isDestroyed() || !host.isVisible() || !page.view) {
      this.cursors.move(page, null, point);
      return;
    }
    try {
      const windowId = Number(host.getMediaSourceId().split(':')[1]);
      const frame = host.getBounds(), content = host.getContentBounds(), view = page.view.getBounds();
      const x = (content.x - frame.x + view.x + point.x * view.width) / frame.width;
      const y = (content.y - frame.y + view.y + point.y * view.height) / frame.height;
      this.cursors.move(page, { pid: process.pid, windowId }, { x, y });
    } catch { this.cursors.hide(page); }
  }
  async fit(page) {
    page.contents.setZoomFactor(1);
    const width = await this.evaluate(page, 'Math.max(document.documentElement.scrollWidth, document.body?.scrollWidth || 0, innerWidth)');
    page.contents.setZoomFactor(Math.max(0.25, Math.min(1, page.view.getBounds().width / width)));
  }
  async navigate(wc, url, { documentReady = false, onCommit = false, manualSession } = {}) {
    let timer, onReady, expired = false, started = false;
    try {
      const opening = allowedURL(url, manualSession).then(target => {
        if (expired) return;
        started = true;
        if (!documentReady) return wc.loadURL(target);
        return new Promise((resolve, reject) => {
          onReady = resolve;
          wc.once('dom-ready', onReady);
          if (onCommit) wc.once('did-navigate', onReady);
          wc.loadURL(target).then(resolve, reject);
        });
      });
      await Promise.race([opening, new Promise((_, reject) => {
        timer = setTimeout(() => {
          expired = true;
          if (started && !wc.isDestroyed()) wc.stop();
          reject(new Error('browser_navigation_timeout: 页面加载超时，请检查网络或换个网址重试'));
        }, 30000);
      })]);
    } finally {
      clearTimeout(timer);
      if (onReady) wc.removeListener('dom-ready', onReady);
      if (onReady && onCommit) wc.removeListener('did-navigate', onReady);
    }
  }
  openInNewPage(page, url) {
    if (page.host && !page.host.isDestroyed()) page.host.webContents.send('desktop:browser-new-tab', url);
    return { action: 'deny' };
  }
  async panel(sessionName, host, payload) {
    const page = [...this.pages.values()].reverse().find(item => item.session === sessionName && !item.closed);
    const action = payload.action;
    if (this.background && ['print', 'menu', 'reveal-download'].includes(action)) throw new Error('native_ui_unavailable_in_background_test');
    if (!page || !page.view || (!page.takenOver && !['state', 'detach', 'close'].includes(action))) throw new Error('browser_human_control_required');
    const wc = page.contents;
    let preview;
    if (action === 'close') return this.action(page, {action:'close'});
    if (action === 'quick') {
      const run = async () => {
        const quickResult = await quickCommand(this, page, host, payload);
        return {...await this.panel(sessionName, host, {action:'state'}), quickResult};
      };
      const next = page.tail.then(run, run);
      page.tail = next.catch(() => {});
      return next;
    }
    if (!['state','menu','attach'].includes(action)) page.quickLast = null;
    if (action === 'menu') {
      const selection = await new Promise(resolve => {
        const entry = (label, action) => ({ label, click: () => resolve(action) });
        const menu = this.Menu.buildFromTemplate([
          entry('本地快捷指令', 'quick'), entry('在页面中查找', 'find'), entry('打印', 'print'), { type: 'separator' },
          { label: `缩放 ${Math.round(wc.getZoomFactor() * 100)}%`, submenu: [entry('缩小', 'zoom-out'), entry('重置为 100%', 'zoom-reset'), entry('放大', 'zoom-in'), entry('适应宽度', 'fit')] },
          entry('保存页面截图', 'screenshot'), { type: 'separator' },
          entry('下载', 'downloads'), entry('历史记录', 'history'), entry('浏览器设置', 'settings'),
        ]);
        const anchor = payload.bounds;
        const rendererZoom = host.webContents.getZoomFactor();
        const position = anchor && Number.isFinite(anchor.x) && Number.isFinite(anchor.y)
          ? { x: Math.round(Math.max(0, Math.min(host.getContentBounds().width, anchor.x * rendererZoom))), y: Math.round(Math.max(0, Math.min(host.getContentBounds().height, anchor.y * rendererZoom))) }
          : {};
        menu.popup({ window: host, ...position, callback: () => resolve(null) });
      });
      if (['print', 'screenshot', 'fit'].includes(selection)) return this.panel(sessionName, host, { action: selection });
      if (selection?.startsWith('zoom-')) return this.panel(sessionName, host, { action: 'zoom', factor: selection === 'zoom-reset' ? 1 : Math.max(.25, Math.min(2, wc.getZoomFactor() + (selection === 'zoom-in' ? .1 : -.1))) });
      return { ...await this.panel(sessionName, host, { action: 'state' }), menuAction: selection };
    }
    if (action === 'attach') {
      const bounds = payload.bounds;
      if (!bounds || !['x', 'y', 'width', 'height'].every(key => Number.isFinite(bounds[key]) && bounds[key] >= 0 && bounds[key] <= 20000)) throw new Error('invalid_browser_bounds');
      if (page.host !== host) { this.detach(page); host.contentView.addChildView(page.view); page.host = host; }
      for (const other of this.pages.values()) if (other !== page && other.host === host) this.detach(other);
      const scale = host.webContents.getZoomFactor();
      const [width, height] = host.getContentSize();
      const x = Math.min(width, Math.round(bounds.x * scale)); const y = Math.min(height, Math.round(bounds.y * scale));
      const nextBounds = { x, y, width: Math.max(0, Math.min(width - x, Math.round(bounds.width * scale))), height: Math.max(0, Math.min(height - y, Math.round(bounds.height * scale))) };
      const currentBounds = page.view.getBounds();
      const changed = Object.keys(nextBounds).some(key => currentBounds[key] !== nextBounds[key]);
      if (changed) page.view.setBounds(nextBounds);
      if (!page.view.getVisible()) page.view.setVisible(true);
      if (page.fitWidth && changed) await this.fit(page);
    } else if (action === 'detach') {
      // Preserve the last frame under a renderer menu. Never capture an
      // Agent takeover or a login session, and never persist this image.
      const frame = payload.preview && page.manual && page.takenOver && page.host === host
        ? wc.capturePage().catch(() => null) : null;
      this.detach(page);
      if (frame) {
        const image = await frame;
        if (image && !image.isEmpty() && !page.closed && !page.host) {
          preview = image.toJPEG(88).toString('base64');
        }
      }
    }
    else if (action === 'navigate' || (action === 'reload' && page.failedURL)) {
      const url = action === 'navigate' ? payload.url : page.failedURL;
      const request = {};
      page.navigationPending = request;
      page.navigationError = '';
      page.failedURL = '';
      try {
        await this.navigate(wc, url, { manualSession: page.manual ? wc.session : undefined });
      } catch (error) {
        if (page.navigationPending === request && !page.closed) {
          page.navigationError ||= error.message === 'browser_url_blocked' ? 'browser_url_blocked'
            : error.message?.startsWith('browser_navigation_timeout') ? 'browser_navigation_timeout' : 'browser_load_failed';
          if (URL.canParse(url)) {
            const target = new URL(url);
            if (['http:', 'https:'].includes(target.protocol) && !target.username && !target.password) page.failedURL = target.href;
          }
        }
      } finally {
        if (page.navigationPending === request) page.navigationPending = false;
      }
    }
    else if (action === 'back') { if (wc.navigationHistory.canGoBack()) wc.navigationHistory.goBack(); }
    else if (action === 'forward') { if (wc.navigationHistory.canGoForward()) wc.navigationHistory.goForward(); }
    else if (action === 'reload') wc.reload();
    else if (action === 'zoom') {
      if (!Number.isFinite(payload.factor) || payload.factor < 0.25 || payload.factor > 2) throw new Error('invalid_browser_zoom');
      page.fitWidth = false;
      wc.setZoomFactor(payload.factor);
    } else if (action === 'fit') { page.fitWidth = true; await this.fit(page); }
    else if (action === 'find') {
      const text = String(payload.text || '').slice(0, 200);
      if (text) wc.findInPage(text, { forward: payload.forward !== false }); else wc.stopFindInPage('clearSelection');
    } else if (action === 'print') await new Promise((resolve, reject) => wc.print({}, (ok, reason) => ok ? resolve() : reject(new Error(reason || 'print_cancelled'))));
    else if (action === 'screenshot') {
      const image = await wc.capturePage();
      const saved = await this.dialog.showSaveDialog(host, { defaultPath: 'browser-screenshot.png', filters: [{ name: 'PNG', extensions: ['png'] }] });
      if (!saved.canceled && saved.filePath) await fs.promises.writeFile(saved.filePath, image.toPNG());
    } else if (action === 'downloads-enabled') page.downloadsEnabled = payload.enabled === true;
    else if (action === 'reveal-download') {
      const item = page.downloads.find(item => item.id === payload.id && item.state === 'completed');
      if (!item?.path) throw new Error('download_not_ready');
      this.shell.showItemInFolder(item.path);
    } else if (action === 'clear-data') {
      await wc.session.clearStorageData(); await wc.session.clearCache(); page.history = []; wc.reload();
    } else if (action !== 'state') throw new Error('invalid_browser_panel_action');
    const blank = page.manual && wc.getURL() === 'about:blank';
    return { url: blank ? '' : wc.getURL(), title: blank ? '' : wc.getTitle(), pageToken: pageToken(page), preview, loading: wc.isLoading() || !!page.navigationPending,
      error: page.navigationError, failedURL: page.failedURL || '', canGoBack: wc.navigationHistory.canGoBack(), canGoForward: wc.navigationHistory.canGoForward(), zoom: wc.getZoomFactor(), fitWidth: page.fitWidth, history: page.history, downloads: page.downloads.map(({ path, ...item }) => item), downloadsEnabled: page.downloadsEnabled, attached: page.host === host };
  }
  async evaluate(page, expression, current) {
    if (!page.context) {
      const { frameTree } = await this.command(page, 'Page.getFrameTree');
      const result = await this.command(page, 'Page.createIsolatedWorld', { frameId: frameTree.frame.id, worldName: 'tcode-browser-control' });
      page.context = result.executionContextId;
    }
    if (current && !current()) return null;
    const result = await this.command(page, 'Runtime.evaluate', { contextId: page.context, expression, returnByValue: true, awaitPromise: true });
    if (result.exceptionDetails) throw new Error('browser_dom_action_failed: observe again before retrying');
    return result.result.value;
  }
  async readJSON(page, target) {
    if (target && page.contents.getURL() !== target) {
      page.httpStatus = undefined;
      await this.navigate(page.contents, target, {documentReady:true});
      if (page.contents.getURL() !== target || page.httpStatus !== 200) return null;
    }
    return this.evaluate(page, `(()=>{try{
      if(!/json/i.test(document.contentType))return null;
      const value=document.body?.innerText;
      return value?.length<524288?JSON.parse(value):null;
    }catch{return null;}})()`);
  }
  async bilibiliSubtitle(page, rule, video, afterLogin) {
    const cid = video?.data?.pages?.[0]?.cid;
    if (video?.code !== 0 || video.data.bvid !== rule.bvid || !Number.isSafeInteger(cid) || cid <= 0) {
      return {error:'browser_channel_no_evidence'};
    }
    const prefix = 'https://api.bilibili.com';
    const info = await this.readJSON(page, `${prefix}/x/player/wbi/v2?bvid=${rule.bvid}&cid=${cid}`);
    const tracks = info?.code === 0 && info?.data?.subtitle?.subtitles;
    if (!Array.isArray(tracks) || !tracks.length) {
      const auth = await this.readJSON(page, prefix + '/x/web-interface/nav');
      if (auth?.data?.isLogin === false && [-101,0].includes(auth?.code)) {
        return {login_required:true, login_url:rule.login_url, error:'browser_login_required'};
      }
      return {error:'browser_channel_no_evidence'};
    }
    const url = `https://www.bilibili.com/video/${rule.bvid}/`;
    const items = [];
    for (const track of tracks.slice(0, Math.min(rule.limit,2))) {
      let target;
      try { target = new URL(track.subtitle_url, prefix); } catch { continue; }
      if (target.protocol !== 'https:' || target.username || target.password || target.port ||
          !['aisubtitle.hdslb.com','subtitle.hdslb.com'].includes(target.hostname)) continue;
      const captions = await this.readJSON(page, target.href);
      if (!Array.isArray(captions?.body)) continue;
      const text = captions.body.filter(line => typeof line?.content === 'string').map(line => line.content).join('\n').trim().slice(0,12000);
      if (text) items.push({url,title:String(video.data.title || rule.bvid).slice(0,200),text,data:{
        kind:'platform_caption', language:String(track.lan || '').slice(0,40), part:1,
      }});
    }
    return items.length ? {url,title:String(video.data.title || rule.bvid).slice(0,200),page_revision:page.revision,items,partial:true,
      ...(afterLogin ? {login_verified:true} : {})} : {error:'browser_channel_no_evidence'};
  }
  async command(page, method, params = {}) {
    let timer;
    try {
      return await Promise.race([(page.contents || page.window.webContents).debugger.sendCommand(method, params), new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error('browser_observation_timeout: 页面观察超时，未能确认本次操作结果')), 8000);
      })]);
    } finally { clearTimeout(timer); }
  }
  async execute(request, progress, signal) {
    const { args = {}, owner, call_id: callId, profile = '' } = request;
    if (typeof owner !== 'string' || !owner || owner.length > 512 || typeof args.session !== 'string' || !/^[\w.-]{1,160}$/.test(args.session)) throw new Error('invalid_browser_scope');
    if (profile && ((!args.channel_read && args.action !== 'close') || !/^[a-f0-9]{64}$/.test(profile) || this.accountBusy.has(profile))) throw new Error('invalid_browser_account');
    const key = crypto.createHash('sha256').update(owner + ':' + args.session + (profile ? ':' + profile : '')).digest('hex');
    if (args.public_read_fallback) {
      if (args.action !== 'open' || profile || args.channel || this.pages.has(key)) return {error:'browser_public_access_restricted'};
      if (args.public_search_engine) {
        const search = PUBLIC_SEARCH[args.public_search_engine];
        const target = new URL(args.url);
        if (!search || target.origin !== search.origin || target.pathname !== search.path ||
            [...target.searchParams.keys()].join(',') !== 'q' || !target.searchParams.get('q') || target.hash)
          return {error:'browser_public_access_restricted'};
      }
      await allowedURL(args.url);
      const isolated = await this.create(key, args, '');
      isolated.contents.setWindowOpenHandler(() => ({action:'deny'}));
      try {
        if (signal?.aborted) return {error:'browser_connection_lost'};
        try { return await this.action(isolated, args); }
        catch (error) {
          if (isolated.publicReadBlocked) return {error:'browser_public_access_restricted'};
          throw error;
        }
      } finally {
        await this.action(isolated, {action:'close'});
      }
    }
    let page = this.pages.get(key);
    if (!page) {
      if (args.close_parallel && args.action === 'close') return { closed: true };
      if (!['open', 'navigate'].includes(args.action)) throw new Error('browser_session_missing: open first');
      const destination = await allowedURL(args.url);
      if (profile && this.accountBusy.has(profile)) throw new Error('browser_account_busy');
      // A second open can finish DNS validation first. Reuse its queue,
      // never replace the page under a still-running call.
      if (signal?.aborted) return { error: 'browser_session_closed' };
      page = this.pages.get(key) || await this.create(key, args, profile,
        typeof callId === 'string' && callId ? destination : undefined);
    }
    const controlled = () => page.takenOver || page.takeoverPending || page.manual;
    if (page.parallelPublic && !args.parallel_public && !args.close_parallel) return { error: 'browser_session_missing' };
    if ((args.parallel_public || args.close_parallel) &&
        (!page.parallelPublic || controlled() || (args.close_parallel && args.action !== 'close')))
      return { error: 'browser_human_control_active' };
    if (page.loginBlocking) return { error: 'browser_login_pending' };
    const run = async () => {
      if (page.parallelPublic && controlled()) return { error: 'browser_human_control_active' };
      if (page.parallelPublic && signal?.aborted) return { error: 'browser_session_closed' };
      if (page.loginBlocking) return { error: 'browser_login_pending' };
      if (page.closed || page.window.isDestroyed()) throw new Error('browser_session_closed');
      if (!callId || typeof callId !== 'string') throw new Error('browser_call_id_required');
      if (page.results.has(callId)) return page.results.get(callId);
      // Record before dispatch: replay after an unknown outcome must never repeat an input.
      page.results.set(callId, { error: 'browser_action_outcome_unknown: observe before any new action' });
      while (page.results.size > 100) page.results.delete(page.results.keys().next().value);
      const priority = prioritizeLink(page, args);
      const prepared = page.preparedLink;
      if (!priority || args.guard?.href !== prepared?.href) prepared?.release();
      if (!args.guard || args.screenshot_mode !== 'never') page.assets?.release();
      const assets = page.assetPlan = assetBudget(page, args);
      let result;
      try { result = await this.action(page, args); }
      finally {
        prepared?.release();
        priority?.release();
        page.mainRead = page.assetPlan = null;
        if (!result || result.error || result.restricted || !assets?.count) assets?.release();
      }
      if (priority?.count && result._browser_timing) result._browser_timing.deferred_reads = priority.count;
      if (prepared?.count && result._browser_timing) result._browser_timing.prepared_reads = prepared.count;
      if (assets?.count && result._browser_timing) result._browser_timing.queued_assets = assets.count;
      if (assets?.startupWaits && result._browser_timing) result._browser_timing.startup_waits = assets.startupWaits;
      if (assets?.fontPromotions && result._browser_timing) result._browser_timing.promoted_fonts = assets.fontPromotions;
      prepareLink(page, args, result);
      if (result.login_required && progress && ['open', 'navigate'].includes(args.action)) page.loginBlocking = true;
      page.results.set(callId, result); return result;
    };
    const next = page.tail.then(run, run); page.tail = next.catch(() => {});
    let timer;
    let result;
    const discard = () => {
      if (this.pages.get(key) !== page || page.closed || controlled()) return;
      page.closed = true;
      this.detach(page);
      this.pages.delete(key);
      if (page.view && !page.contents.isDestroyed()) page.contents.close();
      if (!page.window.isDestroyed()) page.window.destroy();
    };
    if (page.parallelPublic && signal?.aborted) discard();
    else if (page.parallelPublic) signal?.addEventListener('abort', discard, { once: true });
    try {
      result = await Promise.race([next, new Promise((_, reject) => {
        timer = setTimeout(() => {
          const error = new Error('browser_observation_timeout: 浏览器操作超时，未能确认结果；本次浏览器会话已停止');
          discard();
          reject(error);
        }, 11 * 60 * 1000);
      })]);
    } finally {
      clearTimeout(timer);
      if (page.parallelPublic) signal?.removeEventListener('abort', discard);
    }
    if (!result.login_required || !progress || !['open', 'navigate'].includes(args.action)) return result;
    const target = new URL(args.url);
    const cancel = () => page.loginWait?.(false);
    const deadline = Date.now() + 10 * 60 * 1000;
    try {
      if (target.origin + target.pathname === result.login_page) return result;
      while (!signal?.aborted && !page.closed && Date.now() < deadline) {
        if (result.login_url) {
          await this.navigate(page.contents, result.login_url, {documentReady:true});
          if (signal?.aborted || page.closed) return {error:'browser_login_cancelled'};
        }
        const returned = await new Promise(resolve => {
          page.loginWait = resolve;
          timer = setTimeout(cancel, Math.max(0, deadline - Date.now()));
          signal?.addEventListener('abort', cancel, {once:true});
          progress({ login_wait: true, site: target.hostname });
        });
        clearTimeout(timer);
        signal?.removeEventListener('abort', cancel);
        if (!returned || signal?.aborted || page.closed) return {error:'browser_login_cancelled'};
        if (page.takenOver) continue;
        const loaded = await this.action(page, {action:page.contents?.getURL() === target.href ? 'observe' : 'navigate', url:target.href,
          verify_selector:args.verify_selector, verify_text:args.verify_text, channel_read:args.channel_read}, target.href);
        if (signal?.aborted || page.closed) return {error:'browser_login_cancelled'};
        if (loaded.login_required) continue;
        if (loaded.error) return loaded;
        page.results.set(callId, loaded);
        return loaded;
      }
      return {error:'browser_login_cancelled'};
    } finally {
      clearTimeout(timer);
      signal?.removeEventListener('abort', cancel);
      page.loginWait = null;
      page.loginBlocking = false;
      if (page.takenOver && !page.closed) await this.control(page.session, 'release');
    }
  }
  // The first sample was collected synchronously after scrollBy. A
  // provisional document must keep both its identity and the same three
  // viewport rectangles. Host timers are interruptible by DOM readiness.
  async confirmScrollTail(page, source, tail, valid) {
    const {effect, target, sequence, proof, wc} = tail;
    const first = effect.initialSample;
    const current = () => valid() && page.parallelPublic && page.earlyRead === proof &&
      !page.takeoverPending && !page.loginBlocking && page.contents === wc &&
      page.navigationSequence === sequence && wc.getTitle() === source.title;
    if (!current() || !first?.target || first.height !== source.height ||
        first.y !== effect.initial || effect.before !== source.y || effect.delta !== source.scroll) return;
    const goal = {...target, y:effect.expected, visit:source};
    const probe = browserPage.script(browserPage.scrollSample,{layoutOnly:true,goal});
    const metrics = {scroll_samples:1,scroll_requests:0,scroll_probe_ms:0,scroll_seeded:true,
      scroll_goal:target.dy ? 'scroll' : 'position'};
    let extra = first.pending || first.reserved || !target.dy;
    if (first.fonts) metrics.saw_pending_fonts = true;
    do {
      await waitForPage(page, () => !current(), 16);
      if (!current()) return;
      const start = performance.now();
      const sample = await this.evaluate(page, probe, current);
      metrics.scroll_probe_ms += performance.now()-start;
      metrics.scroll_requests++;
      if (!current() || sample?.target !== first.target || sample.y !== first.y || sample.height !== first.height) return;
      metrics.scroll_samples++;
      if (sample.fonts) metrics.saw_pending_fonts = true;
      extra ||= sample.pending || sample.reserved;
    } while (extra && metrics.scroll_samples < 3);
    return {receipt:scrollReceipt(goal,first), metrics};
  }
  async waitForDocument(page, goal, timeout = 30000) {
    const deadline = performance.now() + timeout;
    // A parallel takeover is queued behind this action. Do not make the
    // sampler wait for that queue to advance before it can yield control.
    const done = () => !page.loadingDocument || page.takenOver || page.takeoverPending || page.closed;
    // Keep the real loading flag intact. Only an isolated, committed HTTPS
    // document can give a provisional read. A follow-up to a scroll must
    // prove the very same layout and the next target, never infer a form.
    let probes = 0;
    while (goal && !done() && probes++ < 4) {
      if (page.awaitingCommit) {
        await waitForPage(page, () => done() || !page.awaitingCommit, Math.max(1, deadline-performance.now()));
        if (done() || performance.now() >= deadline) break;
      }
      const url = page.contents.getURL();
      const id = page.documentId, revision = page.revision;
      const source = goal.source;
      if (!id || id === goal.previous || page.profile || page.manual || page.navigationError || page.httpStatus !== 200 ||
          (source && (source.id !== id || source.url !== url || source.revision + 1 !== revision)) ||
          !url.startsWith('https://') || looksLikeLogin(url) || new URL(url).origin !== goal.origin) break;
      const valid = () => !done() && !page.awaitingCommit && page.documentId === id &&
        !page.profile && !page.manual && !page.navigationError && page.httpStatus === 200 &&
        page.revision === revision && page.contents.getURL() === url;
      const remaining = deadline - performance.now();
      if (remaining <= 0) break;
      try {
        if (source && goal.tail) {
          const result = await this.confirmScrollTail(page, source, goal.tail, valid);
          if (!result || !valid() || performance.now() >= deadline) break;
          const {effect} = goal.tail;
          effect.receipt = result.receipt;
          effect.scrollTiming = {...result.metrics, target_verified:true, continued_scroll:true};
          // A terminal receipt proves only a position. It cannot authorize
          // any later scroll, click, form or navigation.
          page.earlyRead = {id, url, revision:revision+1, title:source.title, h1:source.h1,
            viewport:source.viewport, width:source.width, height:source.height, y:result.receipt.y,
            ...(goal.scroll ? {scroll:goal.scroll, continued:true} : {position:true})};
          return page.earlyRead;
        }
        const check = {url, scroll:goal.scroll, literal:goal.literal, link:goal.link};
        const follows = row => row && row.title === source.title && row.h1 === source.h1 &&
          row.viewport === source.viewport && row.width === source.width && row.height === source.height &&
          Math.abs(row.y-source.y-source.scroll) <= 1 && (!row.href || !looksLikeLogin(row.href));
        let sample;
        if (source) {
          // The parser already yielded a usable, committed document before
          // this scroll. Background renderer timers can slip by hundreds of
          // ms. Keep both identity checks and the stability period in the
          // host, and let DOM readiness interrupt the second check.
          const expression = browserPage.script(browserPage.readableDocument, check);
          const first = await this.evaluate(page, expression, valid);
          if (!valid()) break;
          if (first) {
            if (!follows(first) || deadline-performance.now() < 55) break;
            await waitForPage(page, () => !valid(), 55);
            if (!valid()) break;
            sample = await this.evaluate(page, expression, valid);
            if (!sample || sample.y !== first.y || sample.href !== first.href) break;
          }
        }
        // A missing target can still be rendered by a deferred script.
        if (!sample) {
          sample = await this.evaluate(page, browserPage.script(browserPage.readableDocument,
            {...check, waitMs:remaining, stableMs:55}), valid);
        }
        if (!valid() || performance.now() >= deadline) break;
        if (source && !follows(sample)) break;
        if (sample && sample.title === page.contents.getTitle()) {
          // action() advances the observation revision immediately after settle.
          page.earlyRead = {...sample, id, url, revision:revision + 1, scroll:goal.scroll, literal:goal.literal};
          return page.earlyRead;
        }
      } catch {
        // A replaced execution context is not a reason to retry the action.
        page.context = null;
        break;
      }
    }
    if (page.loadingDocument && !done()) await waitForPage(page, done, Math.max(1, deadline-performance.now()));
    if (page.closed || page.contents.isDestroyed?.()) throw new Error('browser_session_closed');
    if (page.loadingDocument && (page.takenOver || page.takeoverPending)) throw new Error('browser_human_control_active');
    if (page.loadingDocument) throw new Error('browser_navigation_timeout');
  }
  async settle(page, action, effect, revision, layoutOnly = false, goal, guard) {
    if (!page.contents) return;
    const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
    const wc = page.contents;
    if (action === 'scroll' && effect) {
      // Wait for lazy content and layout anchoring, then read back the actual
      // offset. A correction is absolute, bounded and never replays the wheel.
      const id = page.documentId, sequence = page.navigationSequence;
      const sameDocument = () => !page.closed && !page.takenOver && !page.takeoverPending && !page.loadingDocument &&
        wc === page.contents && id === page.documentId && sequence === page.navigationSequence &&
        (!guard || (!page.manual && !page.profile && !page.awaitingCommit && wc.getURL() === guard.url));
      const readOnly = !!effect.sameScroll;
      const current = effect.sameScroll || (() => sameDocument() && page.revision === revision + 1);
      const start = performance.now(), deadline = start + 850;
      const fontsOnly = layoutOnly && effect.guardedURL?.startsWith('https://') &&
        !looksLikeLogin(effect.guardedURL) && !page.manual && !page.profile &&
        page.httpStatus === 200 && Math.abs(effect.initial-effect.expected) <= 1 &&
        Math.abs(effect.expected-effect.before-effect.delta) <= 1;
      const target = fontsOnly && id && guard?.url === effect.guardedURL && Math.abs(effect.delta) <= 2400 &&
        !page.awaitingCommit && current() && scrollGoal(guard, page.parallelPublic);
      if (target) target.y = effect.expected;
      if (target?.link && page.parallelPublic && !effect.landing && !readOnly) target.allowOffset = true;
      const probe = browserPage.script(browserPage.scrollSample, {layoutOnly,goal:target || undefined});
      let inline = target && effect.initialSample;
      delete effect.initialSample;
      let last = {y:effect.initial,height:effect.height}, prior, stable = 0, matched = 0;
      let correctionTried = false, readNow = !!target;
      const metrics = effect.scrollTiming = {scroll_samples:0,scroll_requests:0,scroll_probe_ms:0};
      if (target) metrics.scroll_goal = target.link ? 'link' : target.dy ? 'scroll' : target.history ? 'history' : 'position';
      if (inline) metrics.scroll_seeded = true;
      do {
        if (!readNow) {
          await pause(Math.min(target && (last.target || last.offset) ? 16 : last.pending && !(fontsOnly && last.layout) ? 75 : 32,
            Math.max(1,deadline-performance.now())));
        }
        readNow = false;
        if (!current()) return;
        // Keep the host timer. A pre-history scroll still needs three
        // matching heading/viewport samples: the wheel receipt, one fresh
        // probe and the independently timed observation. Never omit a
        // requested control, or authorize the history move from a receipt.
        const finalSample = target?.tail && metrics.scroll_samples === 1;
        const historySample = target?.history && !guard.upcoming_links && metrics.scroll_samples === 2 &&
          matched === 1 && !prior.pending && !prior.reserved && !metrics.layout_shift;
        if (!readOnly && (finalSample || historySample) && !effect.landing && !effect.adjusted &&
            metrics.scroll_seeded && last.target && !last.pending && !last.reserved) {
          effect.receipt = {...scrollReceipt(target,last), confirm:true};
          effect.sameScroll = () => sameDocument() && page.httpStatus === 200 &&
            !page.navigationError && page.revision === revision + 2;
          return;
        }
        let sample = inline;
        inline = null;
        if (!sample) {
          const started = performance.now();
          sample = await this.evaluate(page, probe, current);
          metrics.scroll_probe_ms += performance.now()-started;
          metrics.scroll_requests++;
        }
        if (!sample || !current()) return;
        metrics.scroll_samples++;
        if (sample.images) metrics.images_pending = true;
        if (sample.fonts) metrics.saw_pending_fonts = true;
        if (sample.height !== last.height || sample.y !== last.y) metrics.layout_shift = true;
        // Font swaps can anchor the viewport a few pixels off target.
        // Waiting for every font won't move it back. Only a hidden public
        // page with two matching offset measurements may correct early.
        if (target?.allowOffset && !correctionTried && sample.offset && sample.offset === last.offset &&
            sample.y === last.y && sample.height === last.height &&
            (metrics.saw_pending_fonts || sample.height !== effect.height)) {
          correctionTried = true;
          const correction = browserPage.script(browserPage.correctScrollOffset,
            {goal:target, y:sample.y, height:sample.height, offset:sample.offset});
          const adjusted = await this.evaluate(page, correction, current);
          if (!current()) return;
          if (adjusted) {
            effect.adjusted = true;
            metrics.offset_corrected = true;
            prior = undefined;
            last = {y:effect.expected,height:sample.height};
            stable = matched = 0;
            readNow = true;
            continue;
          }
        }
        // This proof only ends the wait. Feedback still reads the offset,
        // and any subsequent action binds its own fresh control and version.
        matched = target && sample.target && sample.target === last.target &&
          last.y === sample.y && last.height === sample.height ? matched + 1 : 0;
        const local = target?.link && sample.localTarget && sample.localTarget === last.localTarget &&
          sample.localTarget === prior?.localTarget && last.y === sample.y && prior.y === sample.y &&
          Math.max(prior.height,last.height,sample.height)-Math.min(prior.height,last.height,sample.height) <= sample.maxGrowth;
        stable = last.y === sample.y && last.height === sample.height && last.layout === sample.layout ? stable + 1 : 0;
        prior = last;
        last = sample;
        if (local || matched >= (sample.reserved || sample.pending || target?.link || target?.history ? 2 : 1)) {
          if (local && matched < 2) metrics.viewport_verified = true;
          metrics.target_verified = true;
          if (target.tail && !effect.landing && !effect.adjusted) effect.receipt = scrollReceipt(target,sample);
          if (sample.fonts) effect.fontsPending = true;
          break;
        }
        if (stable >= (sample.reserved ? 4 : 2) && !sample.pending &&
            (!target || (performance.now()-start >= 64 && (!sample.target || metrics.scroll_samples >= 4)))) break;
        if (fontsOnly && sample.layout && stable >= 4 && Math.abs(sample.y-effect.expected) <= 1 &&
            current() && wc.getURL() === effect.guardedURL) {
          effect.fontsPending = true;
          break;
        }
      } while (performance.now() < deadline);
      if (performance.now() >= deadline) metrics.scroll_budget_elapsed = true;
      if (!readOnly && !correctionTried && last && current() && Math.abs(effect.initial-effect.expected) <= 1 && Math.abs(last.y-effect.expected) > 1) {
        if (Math.abs(last.y-effect.expected) <= 256) {
          effect.adjusted = true;
          await this.evaluate(page, 'if(scrollY===' + Number(last.y) + ')window.scrollTo({top:' + Number(effect.expected) + ',behavior:"instant"})',current);
          await pause(35);
        } else if (layoutOnly && !page.manual && !page.profile && effect.guardedURL &&
            stable >= (last.reserved ? 4 : 2) && !last.pending && last.height !== effect.height &&
            Math.abs(last.y-effect.before) <= 1 && Math.abs(effect.delta) <= 2400 &&
            Math.abs(effect.expected-effect.before-effect.delta) <= 1) {
          // Never widen the ordinary drift tolerance. Only a proven layout
          // reset on the same guarded page qualifies. Feedback rechecks y.
          effect.restored = await this.evaluate(page, browserPage.script(browserPage.restoreScroll, {
            url:effect.guardedURL, y:last.y, height:last.height, target:effect.expected,
          }), current);
          if (effect.restored) await pause(35);
        }
      }
      return;
    }
    if (['fill', 'type'].includes(action)) await pause(32);
    if (['click', 'press', 'back', 'forward'].includes(action)) {
      // Give asynchronous form handlers a chance to start navigation. The
      // URL/field is still verified by the caller before a dependent step.
      await waitForPage(page, () => (effect?.earlyLink ? page.awaitingCommit : page.loadingDocument) ||
        wc.getURL() !== effect?.beforeURL, 300);
    }
    await this.waitForDocument(page, goal);
  }
  async checkHistoryPosition(page, saved, state, retry) {
    const wc = page.contents, id = page.documentId, revision = page.revision, sequence = page.navigationSequence;
    const current = () => page.parallelPublic && !page.closed && !page.takenOver && !page.manual && !page.profile &&
      !page.loadingDocument && !page.navigationError && !page.awaitingCommit && page.httpStatus === 200 &&
      page.contents === wc && page.documentId === id && page.revision === revision && sequence === page.navigationSequence &&
      performance.now() < saved.until && !wc.isDestroyed?.() && wc.navigationHistory.getActiveIndex() === saved.index &&
      wc.getURL() === saved.url && wc.getTitle() === saved.title;
    if (!current() || state.restricted || state.h1 !== saved.h1 || state.viewport?.height !== saved.viewport) return false;
    const landed = y => Math.abs(saved.y-y) <= 1;
    // Chromium can finish restoring the history position after DOM ready.
    // Give that restoration priority over any bounded absolute adjustment.
    const probe = browserPage.script(browserPage.scrollSample,{layoutOnly:true});
    let last, stable = 0;
    for (let i=0; i<7; i++) {
      if (i) await new Promise(resolve => setTimeout(resolve,i<3 ? 20 : 60));
      if (!current()) return false;
      const sample = await this.evaluate(page,probe,current);
      if (!sample || !current()) return false;
      if (landed(sample.y)) return landed(state.viewport.y) ? true : retry && 'observe';
      if (!retry) return false;
      stable = last && last.height === sample.height && last.y === sample.y && last.layout === sample.layout ? stable+1 : 0;
      if (stable >= (sample.pending || sample.reserved || sample.y === 0 ? 2 : 1) &&
          (!sample.pending || sample.layout) && (Math.abs(sample.y-saved.y) <= Math.min(96,saved.viewport/8) || sample.y === 0)) {
        const moved = await this.evaluate(page,browserPage.script(browserPage.restoreScroll,{
          url:saved.url,y:sample.y,height:sample.height,target:saved.y,landing:saved,history:true,
        }),current);
        if (!moved || !current()) return false;
        await new Promise(resolve => setTimeout(resolve,20));
        return current() && 'restored';
      }
      last = sample;
    }
    return false;
  }
  async checkScrollPosition(page, effect, state, revision, retry) {
    const wc = page.contents;
    const current = () => !page.closed && !page.takenOver && !page.manual && !page.profile &&
      !page.loadingDocument && !page.navigationError && page.revision === revision &&
      page.httpStatus === 200 && !wc.isDestroyed?.() && wc.getURL() === effect.guardedURL;
    const probe = browserPage.script(browserPage.scrollSample, {});
    const read = () => this.evaluate(page, probe, current);
    if (!current()) return false;
    const sample = await read();
    if (!sample || !current()) return false;
    const same = Math.abs(sample.y - state.viewport.y) <= 1;
    if (same && state.scroll.matched && Math.abs(sample.y-effect.before-effect.delta) <= 1) return true;
    if (effect.scrollTiming?.offset_corrected) return false;
    const landing = effect.landing;
    // A different position after capture invalidates the old frame. Only
    // the exact saved history position plus a proven reflow can be repaired.
    if (!retry || !landing || effect.adjusted || effect.restored || state.restricted ||
        sample.pending || landing.id !== page.documentId || state.history_index !== landing.index ||
        state.h1 !== landing.h1 || wc.getTitle() !== landing.title || state.viewport.height !== landing.viewport ||
        landing.height === sample.height || Math.abs(sample.y - landing.y) > 1 ||
        Math.abs(effect.initial-effect.expected) > 1 || Math.abs(effect.delta) > 2400 ||
        Math.abs(effect.expected-effect.before-effect.delta) > 1) return same && !state.scroll.matched;
    for (let i=0; i<2; i++) {
      await new Promise(resolve => setTimeout(resolve, 35));
      if (!current()) return false;
      const next = await read();
      if (!next || next.pending || next.y !== sample.y || next.height !== sample.height) return false;
    }
    if (!current() || performance.now() >= landing.until || wc.navigationHistory?.getActiveIndex?.() !== landing.index)
      return false;
    effect.restored = await this.evaluate(page, browserPage.script(browserPage.restoreScroll, {
      url:landing.url, y:sample.y, height:sample.height, target:effect.expected, landing,
    }), current);
    if (!effect.restored || !current()) return false;
    await new Promise(resolve => setTimeout(resolve,35));
    return current() ? 'restored' : false;
  }
  async observePage(page, action, interactive, expectedLink, hints = {}, timing, receipt) {
    const normalize = s => (s || '').replace(/\s+/g, ' ').trim().toLowerCase();
    const expected = normalize(expectedLink);
    const literal = hints.wait_for_text;
    const search = !!hints.expected_search;
    const scroll = hints.expected_scroll;
    const previousContent = hints.previousContent;
    const visit = hints.kind === 'history' ? hints.visit : null;
    const upcoming = hints.upcoming_links;
    const targeted = !!(expected || search || visit || scroll || previousContent);
    const deadline = Date.now() + (literal ? 8000 : targeted ? 5500 : 2200);
    let softDeadline;
    let painted = false;
    for (;;) {
      const revision = page.revision;
      let state;
      try {
        const options = expected || search || upcoming || literal || previousContent || receipt ?
          {revision, expected, search, upcoming, literal, previousContent, receipt} : revision;
        state = await this.evaluate(page, browserPage.script(browserPage.observe, options));
      } catch (error) {
        // A navigation can replace the isolated JS context between reading
        // its id and evaluating. Retry the read only, never an input.
        if (!interactive || page.closed || Date.now() >= deadline ||
            !/context|navigation|frame was detached|browser_dom_action_failed/i.test(String(error.message))) throw error;
        page.context = null;
      }
      if (!interactive || !page.contents) return state;
      if (receipt && (page.takenOver || page.takeoverPending)) throw new Error('browser_human_control_active');
      const proof = currentRead(page);
      const rechecked = state?.scroll_rechecked === true;
      if (receipt?.confirm && !rechecked) return null;
      if (rechecked) {
        delete state.scroll_rechecked;
        if (timing) timing.scroll_rechecked = true;
      }
      const early = proof && state && !state.restricted && !state.pending_content && proof.h1 === state.h1 &&
        (!(proof.continued || proof.position) || (receipt && rechecked && page.parallelPublic && action === 'scroll')) &&
        (literal ? proof.literal === literal && state.wait_text_matched :
          proof.y === state.viewport?.y && proof.viewport === state.viewport?.height &&
          Math.abs(proof.height-proof.viewport-state.viewport.max_y) <= 1 &&
          (scroll && proof.scroll === scroll || proof.position && hints.final_scroll === true ||
           expected && proof.link === expected &&
           !state.ambiguous_links?.includes(expected) && state.elements?.some(el =>
             el.tag === 'a' && !el.excluded && el.href === proof.href && normalize(el.text) === expected)));
      const loading = (page.loadingDocument && !early) || revision !== page.revision;
      if (state && !loading) {
        // CSS transitions in offscreen views may be waiting for the first
        // composite. Paint only the isolated renderer, without showing it.
        if (state.pending_controls && !painted) {
          painted = true;
          await this.command(page, 'Page.captureScreenshot', {
            format:'jpeg', quality:10, fromSurface:true, clip:{x:0,y:0,width:1,height:1,scale:1},
          }).catch(() => {});
          continue;
        }
        const busy = state.pending_content ?? state.headings?.some(h => /^(searching|loading|正在(?:搜索|加载)|搜索中|加载中)[. …]*$/i.test(h));
        const shell = !state.elements?.length && (!state.text?.trim() || state.pending_controls);
        const moving = ['click','press','open','navigate','back','forward'].includes(action);
        // Some pages keep a "Searching…" indicator while progressively
        // rendering results. A visible exact match is ready for binding.
        // The next tool must still revalidate the candidate and destination.
        const ready = expected ? state.elements?.some(el => el.tag === 'a' && !el.excluded
          && /^https?:/.test(el.href) && normalize(el.text) === expected)
          : search && state.elements?.some(el => el.kind === 'search' && el.in_view);
        const stale = state.route_pending || (visit && (state.h1 !== visit.h1 || page.contents.getTitle() !== visit.title));
        const y = state.viewport?.y + scroll;
        const needsSpace = scroll && (y < -1 || y > state.viewport?.max_y + 1);
        const missing = ((expected || search) && !ready) || needsSpace;
        // An immediate second history move needs the verified document
        // identity, but does not depend on a regenerated list of results.
        const transit = visit && hints.next_history && !stale && !shell;
        const pending = literal ? !state.wait_text_matched : stale || missing || (moving && !transit && !ready && (shell || busy));
        // A hydrated site can have hundreds of navigation links before it
        // has a single result. Wait on the requested control, not network idle.
        softDeadline ??= Date.now() + 950;
        const fetching = missing && page.dataRequests?.size > 0;
        if (fetching) softDeadline = Date.now() + 1100;
        const until = literal || busy || shell || stale || fetching ? deadline : Math.min(softDeadline, deadline);
        if (!pending || Date.now() >= until || page.httpStatus >= 400 || state.restricted) {
          if (missing && (shell || busy || fetching)) state.target_pending = true;
          return state;
        }
        const start = performance.now();
        try {
          // Only wake on the missing condition. Hidden or ineligible
          // lookalikes must not cause a tight read/observe loop.
          const found = expected && state.elements?.some(el => el.tag === 'a' && normalize(el.text) === expected);
          await this.evaluate(page, browserPage.script(browserPage.waitForContent, {
            timeout:Math.max(1, Math.min(literal ? 2000 : found ? 180 : 800, until-Date.now())),
            expected:!found && missing ? expected : '', literal, retryOnly:!!(found && missing),
            search:!!(missing && search), busy:!!busy, visit:stale && visit ? {title:visit.title, h1:visit.h1} : null,
            previousContent, scroll,
          }));
          // A rendered lookalike that is not eligible for the guarded form
          // can wake the cheap probe early. Bound the re-read rate.
          if (performance.now() - start < 10) await new Promise(resolve => setTimeout(resolve, 32));
          continue;
        } catch (error) {
          if (!/context|navigation|frame was detached|browser_dom_action_failed/i.test(String(error.message))) throw error;
          page.context = null;
        } finally {
          if (timing) timing.target_wait_ms = (timing.target_wait_ms || 0) + performance.now() - start;
        }
      }
      if (page.closed || Date.now() >= deadline) throw new Error('browser_observation_timeout');
      if (page.loadingDocument) await waitForPage(page, () => !page.loadingDocument, deadline-Date.now());
      else await new Promise(resolve => setTimeout(resolve, 40));
    }
  }
  async action(page, args, verifyTarget) {
    const wc = page.contents || page.window.webContents;
    const action = args.action;
    const started = performance.now();
    const previousDocument = page.documentNumber;
    const previousSequence = page.navigationSequence;
    const landing = page.scrollLanding;
    page.scrollLanding = null;
    const saved = page.scrollPositions;
    page.scrollPositions = null;
    const positions = saved && saved.id === page.documentId && saved.revision === page.revision ? saved : null;
    if (args.wait_for_text != null && (typeof args.wait_for_text !== 'string' ||
        !args.wait_for_text.trim() || args.wait_for_text.length > 160 || /[\u0000-\u001F]/.test(args.wait_for_text) ||
        !['wait','click','press','open','navigate','observe'].includes(action) || args.guard || page.profile ||
        page.manual || page.takenOver || verifyTarget || args.channel_read || args.public_read_fallback))
      return {error:'invalid_browser_wait_target'};
    let effect, reflowWait, scrollTarget;
    const revisionBefore = page.revision;
    if (action === 'close') { page.loginWait?.(false); page.resumeAgent?.(); page.resumeAgent = null; this.detach(page); page.closed = true; for (const [key, item] of this.pages) if (item === page) this.pages.delete(key); if (page.view) wc.close(); page.forceClose = true; page.window.close(); return { closed: true }; }
    if (args.guard && page.takenOver) throw new Error('browser_human_control_active');
    if (page.takenOver && !['observe', 'snapshot', 'screenshot', 'text', 'get', 'wait'].includes(action)) {
      await page.agentControl;
      if (page.closed) throw new Error('browser_session_closed');
    }
    const interactive = !verifyTarget && !args.channel_read && !args.public_read_fallback && !page.profile && !page.manual;
    const scroll = args.guard?.expected_scroll;
    const goalURL = args.guard?.url || args.url || (args.wait_for_text && wc.getURL());
    const goal = interactive && !page.takenOver && ['open','navigate','click','press','back','forward'].includes(action)
      && (args.wait_for_text || (args.screenshot_mode === 'never' && Number.isInteger(scroll) && scroll && Math.abs(scroll) <= 2400))
      && /^https:\/\//i.test(goalURL) ? {origin:new URL(goalURL).origin, previous:page.documentId,
        scroll, literal:args.wait_for_text} : undefined;
    const proof = currentRead(page);
    const earlyScroll = proof && proof.scroll && action === 'scroll' && args.guard?.kind === 'scroll' &&
      args.delta_y === proof.scroll && !args.delta_x;
    const earlyLink = interactive && provenLink(page, args, proof);
    if (page.loadingDocument && page.earlyRead && !earlyScroll && !earlyLink) await this.waitForDocument(page);
    if (['open', 'navigate'].includes(action)) {
      page.httpStatus = undefined;
      await this.navigate(wc, args.url, { documentReady: true, onCommit:!!goal });
    }
    else if (!['observe', 'snapshot', 'screenshot', 'text', 'get', 'wait', 'fill', 'type', 'click', 'press', 'scroll', 'back', 'forward', 'reload'].includes(action)) throw new Error('unsupported_desktop_browser_action');
    else if (['fill', 'type', 'click', 'press', 'scroll'].includes(action)) {
      // The text model may place a complete returned ref in the CSS field.
      // Treat it as a versioned ref, never as a CSS fallback for a stale one.
      const ref = args.ref || (/^r\d+-e\d+$/.test(args.selector || '') ? args.selector : '');
      const embeddedRevision = /^r(\d+)-e\d+$/.exec(ref);
      const revision = args.page_revision ?? (embeddedRevision ? Number(embeddedRevision[1]) : null);
      if ((ref || args.guard || (action === 'scroll' && revision != null)) &&
          (revision !== page.revision || (ref && Number(embeddedRevision?.[1]) !== revision))) {
        throw new Error('stale_ref: 页面已更新，请使用最新页面版本和元素编号');
      }
      if (!ref && !args.selector && !['scroll', 'press'].includes(action)) throw new Error('browser_target_required');
      if (args.guard && ((page.loadingDocument && !earlyScroll && !earlyLink) || page.takenOver || page.profile || page.manual || !page.contents || wc.getURL() !== args.guard.url ||
          (!ref && action !== 'scroll'))) throw new Error('stale_ref');
      if (action === 'scroll' && interactive && !args.channel && !args.delta_x &&
          args.screenshot_mode === 'never' && page.httpStatus === 200 && page.documentId && !page.awaitingCommit &&
          Math.abs(args.delta_y) <= 2400) scrollTarget = scrollGoal(args.guard, page.parallelPublic);
      const interact = early => this.evaluate(page, browserPage.script(browserPage.interact, {
        action, ref, selector:args.selector, text:args.text, delta_x:args.delta_x, delta_y:args.delta_y, guard:args.guard,
        scrollGoal:scrollTarget,
        early, cursor: Boolean(this.cursors && !page.profile && !page.manual && !args.channel && !args.public_read_fallback),
      }), args.guard ? () => !page.takenOver && !page.takeoverPending && page.revision === revision && !page.closed &&
        (early ? page.navigationSequence === previousSequence && readStillValid(page, proof) : !page.loadingDocument) : undefined);
      effect = await interact(earlyScroll || earlyLink ? proof : undefined);
      if ((earlyLink || earlyScroll) && effect?.error === 'stale_ref' && effect.reflow) {
        // Only the explicit pre-dispatch result can take this path. Do not
        // repeat input on a timeout, missing response or changed target.
        const beforeWait = performance.now();
        await new Promise(resolve => setTimeout(resolve,65));
        reflowWait = performance.now()-beforeWait;
        const measured = {...proof, ...effect.reflow};
        effect = await interact(measured);
        if (earlyScroll && effect && !effect.error) effect.source = measured;
        if (earlyLink && effect && !effect.error) effect.linkRechecked = true;
      }
      if (args.guard && !effect) throw new Error('stale_ref');
      if (effect?.error) throw new Error(effect.error + ': action was not dispatched');
      if (effect?.pointer) {
        this.showActionPoint(page, effect.pointer);
        delete effect.pointer;
      }
      if (landing && action === 'scroll' && landing.revision === revisionBefore &&
          effect.guardedURL === landing.url && Math.abs(effect.before - landing.last) <= 1 &&
          effect.height === landing.height && performance.now() < landing.until) effect.landing = landing;
      if (earlyLink) effect.earlyLink = true;
      if (effect?.previousContent) effect.previousDocument = previousDocument;
      if (action === 'press') {
        const keys = { Enter: 'Return', Return: 'Return', Tab: 'Tab', Escape: 'Escape', Backspace: 'Backspace', ArrowDown: 'Down', ArrowUp: 'Up' };
        const keyCode = keys[args.key]; if (!keyCode) throw new Error('unsupported_browser_key');
        if (args.guard) {
          const context = page.context;
          const same = () => context && context === page.context && page.contents === wc && !page.closed &&
            !page.takenOver && !page.profile && !page.manual && !page.awaitingCommit && !page.loadingDocument &&
            page.revision === revision && page.documentNumber === previousDocument &&
            page.navigationSequence === previousSequence && wc.getURL() === args.guard.url;
          if (keyCode !== 'Return' || !same() ||
              !await this.evaluate(page, 'globalThis.tcodePressReady?.() === true', same) || !same())
            throw new Error('stale_ref: action was not dispatched');
        }
        if (keyCode === 'Return') {
          // Deliver Enter to the page's own Chromium input target without focusing the OS window.
          const enter = { key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13 };
          await this.command(page, 'Input.dispatchKeyEvent', { ...enter, type: 'keyDown', text: '\r' });
          await this.command(page, 'Input.dispatchKeyEvent', { ...enter, type: 'keyUp' });
        } else {
          wc.sendInputEvent({ type: 'keyDown', keyCode }); wc.sendInputEvent({ type: 'keyUp', keyCode });
        }
      }
      page.revision++;
    } else if (action === 'back' || action === 'forward') {
      effect = moveHistory(page, args);
      if (!effect) return {error:'browser_history_unavailable'};
      const other = positions?.other, visit = args.guard?.visit;
      if (other && visit && args.screenshot_mode === 'never' && performance.now() < other.until &&
          other.url === visit.url && other.index === visit.index && other.title === visit.title && other.h1 === visit.h1)
        effect.savedPosition = other;
    }
    else if (action === 'reload') await this.navigate(wc, wc.getURL());
    else if (action === 'wait' && !args.wait_for_text) await new Promise(resolve => setTimeout(resolve, /^\d+$/.test(String(args.text || '')) ? Math.min(Number(args.text), 15000) : 1000));
    // Account checkpoints and public-read fallback keep their own evidence
    // boundary. Ordinary interactions wait on the main document, never on all
    // fonts, lazy images and third-party frames.
    const dispatched = performance.now();
    let searchRecovery = 0, linkRecovery = 0, scrollDocumentWait = 0, followProof;
    if (interactive) {
      if (earlyScroll && page.loadingDocument) {
        const next = args.guard.expected_link;
        const link = typeof next === 'string' && next.length <= 160 && next.replace(/\s+/g, ' ').trim().toLowerCase();
        const distance = Number.isInteger(scroll) && Math.abs(scroll) <= 2400 ? scroll : 0;
        const tail = scrollTarget?.tail && !effect.landing && effect.initialSample?.target &&
          (scrollTarget.dy || proof.continued) && {target:scrollTarget,effect,proof,wc,sequence:previousSequence};
        const follow = args.screenshot_mode === 'never' && (link || distance || tail) &&
          Math.abs(effect.initial - effect.expected) <= 1 && Math.abs(effect.expected - proof.y - proof.scroll) <= 1;
        followProof = await this.waitForDocument(page, follow ? {source:effect.source || proof, origin:new URL(proof.url).origin,
          link, scroll:link ? undefined : distance, tail} : undefined);
        scrollDocumentWait = performance.now()-dispatched;
        if (scrollDocumentWait > 100 || (tail && !followProof)) delete effect.initialSample;
      }
      try {
        // The wheel has already been dispatched. A navigation here invalidates
        // the receipt, including any pending absolute position correction.
        const guardedScroll = action === 'scroll' && args.guard?.kind === 'scroll' ? args.guard : undefined;
        const changed = () => guardedScroll && (page.closed || page.takenOver || page.takeoverPending || page.manual || page.profile ||
          wc !== page.contents || previousDocument !== page.documentNumber || previousSequence !== page.navigationSequence ||
          page.revision !== revisionBefore + 1 || wc.getURL() !== guardedScroll.url);
        if (changed()) throw new Error('browser_observation_timeout');
        // The landing was proved twice on the same provisional document.
        // The normal layout sampler cannot run while loadingDocument is true.
        // Go straight to the independent DOM readback in that case only.
        const measured = guardedScroll && page.parallelPublic && page.loadingDocument &&
          (followProof?.scroll || followProof?.position) && followProof === page.earlyRead && !page.awaitingCommit &&
          followProof.id === page.documentId && followProof.revision === page.revision + 1;
        if (!measured) await this.settle(page, action, effect, revisionBefore,
          args.screenshot_mode === 'never' && !!args.guard && !args.channel, goal, guardedScroll);
        if (changed()) throw new Error('browser_observation_timeout');
      } catch (error) {
        const start = performance.now();
        if (error.message !== 'browser_navigation_timeout') throw error;
        if (await awaitSearchScript(page, args, previousDocument)) searchRecovery = performance.now() - start;
        else if (await awaitNavigation(page, args, effect, {number:previousDocument, sequence:previousSequence}))
          linkRecovery = performance.now() - start;
        else throw error;
      }
    } else {
      await new Promise(resolve => setTimeout(resolve, 500));
      if (!verifyTarget && !['open', 'navigate'].includes(action) && wc.isLoading()) await new Promise(resolve => {
        const timer = setTimeout(done, 15000);
        function done() { clearTimeout(timer); wc.removeListener('did-stop-loading', done); resolve(); }
        wc.once('did-stop-loading', done);
      });
    }
    page.revision++;
    if ((verifyTarget || looksLikeLogin(wc.getURL())) && await this.evaluate(page, LOGIN_FORM)) {
      const url = new URL(wc.getURL());
      return {login_required:true, login_page:url.origin + url.pathname, error:'browser_login_required'};
    }
    if (args.public_read_fallback) {
      if ([401, 402, 403, 429].includes(page.httpStatus))
        return {error:'browser_public_access_restricted'};
      if (!page.httpStatus || page.httpStatus < 200 || page.httpStatus >= 300)
        return {error:'browser_document_http_error'};
      if (new URL(wc.getURL()).origin !== new URL(args.url).origin || looksLikeLogin(wc.getURL()))
        return {error:'browser_public_access_restricted'};
      const data = await this.evaluate(page, `(()=>({
        restricted: (${LOGIN_FORM}) || Boolean(document.querySelector('iframe[src*="captcha" i], [data-paywall], meta[content="paywalled"]')),
        text: (document.body?.innerText || '').trim().slice(0, 4000)
      }))()`);
      if (data.restricted || /verify (?:you are|that you are) human|captcha|subscribe to (?:read|continue)|(?:sign|log) in to (?:read|continue)|验证码|付费墙|登录后(?:阅读|继续)/i.test(data.text))
        return {error:'browser_public_access_restricted'};
      if (args.public_search_engine) {
        const engine = args.public_search_engine;
        const search = PUBLIC_SEARCH[engine];
        const rows = await this.evaluate(page, `Array.from(document.querySelectorAll(${JSON.stringify(search.selector)}))
          .filter(el=>el.getClientRects().length).slice(0,20)
          .map(el=>({title:(el.innerText||'').trim().slice(0,160),href:el.href.slice(0,4096)}))`);
        const results = [...new Map(rows.map(row=>publicSearchResult(row, engine, wc.getURL()))
          .filter(Boolean).map(row=>[row.url,row])).values()].slice(0,10);
        return {url:wc.getURL(), title:wc.getTitle(), public_search_results:results, page_revision:page.revision};
      }
      if (!data.text) return {error:'browser_document_empty'};
      return {url:wc.getURL(), title:wc.getTitle(), text:data.text, page_revision:page.revision};
    }
    if (args.channel_read?.json_kind && wc.getURL() === new URL(args.url).href) {
      const rule = args.channel_read;
      const data = await this.readJSON(page);
      if (rule.json_kind === 'bilibili_subtitle') return this.bilibiliSubtitle(page, rule, data, !!verifyTarget);
      if (page.httpStatus === 401 || page.httpStatus === 400 && String(data?.error_code) === '400016') {
        return {login_required:true, login_url:rule.login_url,error:'browser_login_required'};
      }
      if (page.httpStatus !== 200 || !data) return {error:'browser_channel_no_evidence'};
      const rows = rule.json_kind === 'hot_posts' ? data.list : data.data?.items;
      const items = [];
      for (const row of Array.isArray(rows) ? rows.slice(0, rule.limit) : []) {
        if (rule.json_kind === 'hot_posts') {
          let post;
          try { post = JSON.parse(row.data); } catch { continue; }
          if (!/^\/\d+\/\d+$/.test(post?.target)) continue;
          const text = String(post.text || post.description || '').replace(/<[^>]*>/g,' ').trim().slice(0,2000);
          if (text) items.push({url:'https://xueqiu.com'+post.target,title:String(post.title||text).slice(0,200),text});
        } else {
          const symbol = row?.code || row?.symbol;
          if (!/^[A-Z0-9.-]{1,16}$/.test(symbol) || typeof row.name !== 'string' || !row.name.trim()) continue;
          items.push({url:'https://xueqiu.com/S/'+symbol,title:row.name.slice(0,120),symbol});
        }
      }
      return items.length ? {url:wc.getURL(),title:'雪球',page_revision:page.revision,items,partial:true,
        ...(verifyTarget ? {login_verified:true} : {})} : {error:'browser_channel_no_evidence'};
    }
    if (interactive && page.httpStatus === 429) return {error:'browser_rate_limited'};
    if (['open', 'navigate'].includes(action) &&
        (!Number.isInteger(page.httpStatus) || page.httpStatus < 200 || page.httpStatus >= 300)) {
      return {error: Number.isInteger(page.httpStatus) ?
        `browser_document_http_error: HTTP ${page.httpStatus}` : 'browser_document_not_committed'};
    }
    if (args.channel_read) {
      const requested = new URL(args.url);
      const current = new URL(wc.getURL());
      const path = value => value.replace(/\/$/, '');
      if (current.origin !== requested.origin || path(current.pathname) !== path(requested.pathname)
          || [...requested.searchParams].some(([name, value]) => current.searchParams.get(name) !== value)
          || !Number.isInteger(page.httpStatus) || page.httpStatus < 200 || page.httpStatus >= 300) {
        return {error:'browser_channel_target_mismatch'};
      }
      const code = `(()=>{const rule=${JSON.stringify(args.channel_read)}, out=[], seen=new Set();
        const visible=el=>el?.getClientRects().length && getComputedStyle(el).visibility!=='hidden';
        for(const el of document.querySelectorAll(rule.selector)){
          if(!visible(el))continue;
          const tweet=rule.tweet?el.closest('article')?.querySelector('[data-testid="tweetText"]'):null;
          const title=(rule.tweet?(tweet?.innerText||''):(el.innerText||el.getAttribute('aria-label')||el.title||el.querySelector('img[alt]')?.alt||'')).trim().slice(0,300);
          if(!title)continue;
          const target=new URL(rule.link_host ? el.href : location.href);
          if(target.protocol!=='https:'||target.username||target.password)continue;
          if(rule.link_host && (target.hostname!==rule.link_host||target.port||!(new RegExp('^'+rule.link_path+'$')).test(target.pathname)))continue;
          const url=target.origin+target.pathname;
          const key=rule.link_host?url:title;
          if(seen.has(key))continue;
          const body=rule.body?Array.from(document.querySelectorAll(rule.body)).find(visible):null;
          const text=rule.body ? (body?.innerText||'').trim().slice(0,3600) : '';
          if(rule.body&&!text)continue;
          seen.add(key);out.push({url,title,...(text?{text}:{})});
          if(out.length>=rule.limit)break;
        }return out;})()`;
      const deadline = Date.now() + 4200;
      let items;
      do {
        items = await this.evaluate(page, code);
        if (items?.length) {
          return {url:current.origin+current.pathname+requested.search, title:wc.getTitle(),
            page_revision:page.revision, items, partial:true, ...(verifyTarget ? {login_verified:true} : {})};
        }
        await new Promise(resolve => setTimeout(resolve, 350));
      } while (Date.now() < deadline);
      return {error:'browser_channel_no_evidence'};
    }
    if (verifyTarget) {
      const selector = typeof args.verify_selector === 'string' ? args.verify_selector.trim() : '';
      const expected = typeof args.verify_text === 'string' ? args.verify_text.trim() : '';
      if (wc.getURL() !== verifyTarget || !Number.isInteger(page.httpStatus) ||
          page.httpStatus < 200 || page.httpStatus >= 300 || !selector || selector.length > 250 ||
          /^(html|body|\*)$/i.test(selector) || expected.length < 4 || expected.length > 250 ||
          !await this.evaluate(page, `(()=>{try {
            const node = document.querySelector(${JSON.stringify(selector)});
            return !!node?.getClientRects().length && node.innerText?.includes(${JSON.stringify(expected)});
          } catch { return false; }})()`)) {
        return {error:'browser_login_unverified'};
      }
      // Return only the evidence requested at the checkpoint, not account page
      // screenshots or unrelated form values seen right after sign-in.
      return {url:verifyTarget, title:wc.getTitle(), page_revision:page.revision, text:expected, login_verified:true};
    }
    const settled = performance.now();
    const timing = {dispatch_ms:dispatched-started, settle_ms:settled-dispatched, observation_ms:0, capture_ms:0};
    if (reflowWait) timing.reflow_wait_ms = reflowWait;
    if (scrollDocumentWait) timing.scroll_document_wait_ms = scrollDocumentWait;
    if (earlyLink) timing.early_link = true;
    if (effect?.linkRechecked) timing.link_rechecked = true;
    if (searchRecovery) timing.search_recovery_ms = searchRecovery;
    if (linkRecovery) timing.link_recovery_ms = linkRecovery;
    if (effect?.restored) timing.scroll_restored = true;
    if (effect?.scrollTiming) Object.assign(timing, effect.scrollTiming);
    if (effect?.fontsPending) timing.fonts_pending = true;
    const result = await this.feedback(page, args, interactive, effect, 1, timing);
    if (interactive && !result.error) {
      page.scrollLanding = scrollLanding(page, args, result, effect);
      page.scrollPositions = scrollPositions(page, args, result, positions);
      const nav = result.documentTiming;
      if (nav) {
        noteTransport(page, nav);
        const {multiplexed, ...metrics} = nav;
        if (previousDocument !== page.documentNumber) Object.assign(timing, metrics);
      }
      result._browser_timing = {...timing, host_ms:performance.now()-started};
    }
    delete result.documentTiming;
    return result;
  }
  async feedback(page, args, interactive, effect, retries = 1, timing = {observation_ms:0, capture_ms:0}) {
    const wc = page.contents || page.window.webContents;
    const action = args.action;
    const before = performance.now();
    const hints = args.guard ? {...args.guard} : {wait_for_text:args.wait_for_text};
    if (effect?.previousContent && page.documentNumber === effect.previousDocument &&
        wc.getURL().split('#')[0] !== effect.beforeURL.split('#')[0]) {
      hints.previousContent = effect.previousContent;
    }
    const state = await this.observePage(page, action, interactive, hints.expected_link, hints, timing, effect?.receipt);
    timing.observation_ms += performance.now()-before;
    if (effect?.sameScroll && !effect.sameScroll()) return {error:'browser_observation_timeout'};
    if (effect?.receipt?.confirm) {
      if (!state) {
        // Re-read only. The input has already been consumed and the first
        // measurement can no longer seed a second attempt.
        delete effect.receipt;
        const resume = performance.now();
        await this.settle(page,action,effect,page.revision,true,undefined,args.guard);
        if (!effect.sameScroll()) return {error:'browser_observation_timeout'};
        timing.settle_ms += performance.now()-resume;
        effect.scrollTiming.scroll_samples += timing.scroll_samples;
        effect.scrollTiming.scroll_requests += timing.scroll_requests;
        effect.scrollTiming.scroll_probe_ms += timing.scroll_probe_ms;
        Object.assign(timing,effect.scrollTiming);
        if (effect.fontsPending) timing.fonts_pending = true;
        return this.feedback(page,args,interactive,effect,retries,timing);
      }
      timing.target_verified = timing.settled_inline = true;
      timing.scroll_samples++;
    }
    const observationRevision = page.revision;
    if (action === 'screenshot' && interactive && !page.takenOver && !state.restricted && !looksLikeLogin(wc.getURL()))
      state.visual_read_allowed = true;
    if (state.visual_read_allowed) state.document_id = page.documentId;
    if (interactive && page.httpStatus === 429) return {error:'browser_rate_limited'};
    if (interactive && state.route_pending) return {error:'browser_observation_timeout'};
    if (interactive) {
      state.http_status = page.httpStatus;
      if (args.wait_for_text && (state.wait_text_matched !== true || page.httpStatus !== 200 || state.restricted)) {
        state.wait_text_matched = false;
        state.wait_warning = '未核实目标文字。仅重新观察页面，不要重复触发此前的点击或提交。';
      }
      const index = wc.navigationHistory?.getActiveIndex?.();
      if (Number.isInteger(index) && index >= 0) state.history_index = index;
    }
    if (interactive && state.viewport && effect) {
      if (action === 'scroll') {
        const actual = state.viewport.y - effect.before;
        state.scroll = {before:effect.before, requested:effect.delta, actual, after:state.viewport.y,
          matched:Math.abs(actual - effect.delta) <= 1, at_boundary:Math.abs(effect.expected - effect.before - effect.delta) > 1};
      } else if (['click','press','back','forward'].includes(action)) {
        state.url_changed = wc.getURL() !== effect.beforeURL;
        if (effect.destination) {
          state.history_matched = state.url_changed && wc.getURL() === effect.destination
            && effect.index === state.history_index && page.httpStatus === 200 && !state.restricted
            && wc.getTitle() === args.guard.visit.title && state.h1 === args.guard.visit.h1;
          if (state.history_matched && effect.savedPosition) {
            const start = performance.now();
            const status = await this.checkHistoryPosition(page,effect.savedPosition,state,retries);
            timing.observation_ms += performance.now()-start;
            if (!status) return {error:'browser_observation_timeout'};
            if (status !== true) {
              if (status === 'restored') timing.scroll_restored = true;
              return this.feedback(page,args,interactive,effect,0,timing);
            }
          }
        }
      } else if (['fill','type'].includes(action)) {
        state.value_matched = effect.valueMatched;
      }
    }
    if (['open', 'navigate'].includes(action) && !state.text?.trim() && !state.elements?.length) {
      return {error:'browser_document_empty'};
    }
    if (action === 'get') {
      const requested = String(args.text || '').toLowerCase();
      state.text = requested === 'url' ? wc.getURL() : requested === 'title' ? wc.getTitle() : JSON.stringify({ url: wc.getURL(), title: wc.getTitle() });
    } else if (action === 'text' && (args.ref || args.selector)) {
      const target = args.ref ? `globalThis.tcodeRefs?.get(${JSON.stringify(args.ref)})` : `document.querySelector(${JSON.stringify(args.selector)})`;
      state.text = await this.evaluate(page, `(()=>{const el=${target};return (el?.innerText||el?.textContent||'').trim().slice(0,18000)})()`);
    }
    let screenshot = ''; let screenshotWarning = '';
    const captureStart = performance.now();
    try {
      if (!interactive || args.screenshot_mode !== 'never') {
        const lossless = state.visual_read_allowed && args.lossless_read === true;
        const format = lossless ? { format: 'png' } : { format: 'jpeg', quality: 65 };
        const probe = browserPage.script(browserPage.captureLayout, null);
        const layout = await this.evaluate(page, probe);
        if (!layout || page.takenOver || page.loginBlocking) throw new Error('capture_privacy_unverified');
        const raw = await this.command(page, 'Page.captureScreenshot', { ...format, fromSurface: true, captureBeyondViewport: false });
        const regions = checkedRegions(layout, await this.evaluate(page, probe));
        if (page.takenOver || page.loginBlocking || page.revision !== observationRevision) throw new Error('capture_privacy_unverified');
        screenshot = maskImage(raw.data, regions, format.format, undefined, layout);
        if (regions.length) state.capture_privacy = 'masked';
        if (lossless && screenshot.length > 10 * 1024 * 1024) throw new Error('browser_image_too_large');
      }
    }
    catch {
      screenshot = '';
      delete state.visual_read_allowed;
      screenshotWarning = '未取得可安全使用的截图，无法据此确认视觉内容或位置';
    }
    if (!interactive || args.screenshot_mode !== 'never') timing.capture_ms += performance.now()-captureStart;
    const proof = currentRead(page);
    if (proof) timing.early_read = true;
    if (proof?.position && timing.scroll_rechecked) timing.early_position = true;
    if (interactive && (observationRevision !== page.revision || (page.loadingDocument && !currentRead(page)))) {
      // A redirect landed during capture. Never pair a stale frame or
      // element table with the destination URL.
      if (!retries || page.takenOver || page.closed || !['open', 'navigate','click','press','observe','snapshot','screenshot'].includes(action))
        return {error:'browser_observation_timeout'};
      await this.settle(page, 'observe');
      if (looksLikeLogin(wc.getURL())) return {error:'browser_login_required'};
      return this.feedback(page, args, true, effect, retries - 1, timing);
    }
    if (interactive && action === 'scroll' && effect?.guardedURL && state.scroll &&
        (args.screenshot_mode !== 'never' || effect.scrollTiming?.offset_corrected || (effect.landing && !state.scroll.matched))) {
      const checkStart = performance.now();
      const position = await this.checkScrollPosition(page, effect, state, observationRevision, retries);
      timing.observation_ms += performance.now()-checkStart;
      if (!position) return {error:'browser_observation_timeout'};
      if (position === 'restored') {
        timing.scroll_restored = true;
        // Discard the original observation and screenshot. Never replay input.
        return this.feedback(page, args, true, effect, 0, timing);
      }
    }
    return { url: wc.getURL(), title: wc.getTitle(), page_revision: page.revision, ...state, screenshot, screenshot_warning: screenshotWarning };
  }
}
module.exports = { DesktopBrowser, publicAddress, allowedURL, prioritizeLink, awaitSearchScript };
