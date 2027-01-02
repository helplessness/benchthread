// Desktop main only. No key contents, OS file paths or native capability go to the phone or renderer.
const os = require('node:os');

const endpoint = '/api/desktop/mobile';
const lan = /^(?:10\.|192\.168\.|172\.(?:1[6-9]|2\d|3[01])\.)/;

function addresses(interfaces = os.networkInterfaces()) {
  return [...new Set(Object.values(interfaces).flat().filter(row =>
    row && !row.internal && row.family === 'IPv4' && lan.test(row.address)).map(row => row.address))];
}

function mobileControls({ requests, unlocked, choose, interfaces, powerMonitor, powerSaveBlocker,
                          deployment, supportsComputer=true }) {
  let asleep = false, switched = false, locked = false;
  const active = new Set();
  // The OS lease belongs to this desktop process. Do not keep the display
  // on or prevent a deliberate sleep. A failed status check releases it too.
  const awake = new Map();
  function release(channel) {
    const lease = awake.get(channel);
    if (!lease) return;
    awake.delete(channel);
    clearTimeout(lease.timer);
    powerSaveBlocker.stop(lease.id);
  }
  function updateLease(channel, result, request) {
    if (!result.keepAwake || !result.enabled || !result.devices?.length || result.paused || asleep || switched) {
      release(channel);
      return;
    }
    if (awake.has(channel)) return;
    const lease = { id: powerSaveBlocker.start('prevent-app-suspension') };
    awake.set(channel, lease);
    async function watch() {
      try {
        const status = await request(endpoint, 'POST', { action: 'status', channel });
        if (awake.get(channel) !== lease) return;
        updateLease(channel, status, request);
        if (awake.get(channel) === lease) lease.timer = setTimeout(watch, 15000);
      } catch {
        if (awake.get(channel) === lease) release(channel);
      }
    }
    lease.timer = setTimeout(watch, 15000);
  }
  // stop may finish /auth earlier than a start still checking the local user.
  // A cancelled intent must not open a public connector later.
  let quickRevision = 0, openingQuick = false, progress;
  let changes = Promise.resolve();
  let configRevision = 0, saving = 0;
  const canPair = () => {
    try { return !asleep && !switched && !locked && unlocked() === true; }
    catch { return false; }
  };

  function power() {
    if (!canPair()) { quickRevision++; configRevision++; deployment?.cancel(); }
    if (asleep || switched) for (const name of awake.keys()) release(name);
    if (!active.size && !saving) return;
    const body = { action: 'power', unlocked: canPair(), suspended: asleep || switched };
    changes = changes.catch(() => {}).then(async () => {
      const request = await requests();
      await request(endpoint, 'POST', body);
    }).catch(() => {});
  }

  powerMonitor.on('lock-screen', () => { locked = true; power(); });
  powerMonitor.on('unlock-screen', () => { locked = false; power(); });
  powerMonitor.on('suspend', () => { asleep = true; power(); });
  powerMonitor.on('resume', () => { asleep = false; power(); });
  powerMonitor.on('user-did-resign-active', () => { switched = true; power(); });
  powerMonitor.on('user-did-become-active', () => { switched = false; power(); });

  async function act(payload, verify) {
    const action = payload?.action;
    verify();
    const channel = payload?.channel ?? 'lan';
    if (!['lan', 'quick'].includes(channel)) throw new Error('请选择连接方式');
    if (action === 'route-cancel') {
      configRevision++;
      deployment?.cancel();
      if (saving) {
        const request = await requests();
        await request(endpoint,'POST',{action:'route-cancel', channel:'quick'});
      }
      return {cancelled:true};
    }
    const edit = configRevision;
    const official = ['official-request', 'official-activate', 'official-refresh',
      'official-rotate', 'official-release'].includes(action);
    if (channel === 'quick' && action === 'stop') quickRevision++;
    const revision = quickRevision;
    const startingQuick = channel === 'quick' && action === 'start';
    if ((action === 'choices' || action === 'status') && !canPair()) return { locked: true };
    const request = await requests(!['status', 'remove', 'stop'].includes(action));
    const body = { action };
    if (channel === 'quick') body.channel = channel;
    verify();
    if (action === 'route-deploy') {
      if (!deployment || channel !== 'quick') throw new Error('请在桌面端操作。');
      const guard = () => {
        verify(); request.check();
        if (edit !== configRevision) throw new Error('已取消。请核对当前设置。');
        if (!canPair()) throw new Error('请先解锁电脑');
      };
      guard();
      const state = await request(endpoint,'POST',{action:'status', channel});
      guard();
      const current = state.routeMode === 'cloudflare' ? state.directory : '';
      if (state.routeMode === 'official' || state.routeExternal ||
          (!current && (state.enabled || state.recovering || state.devices?.length)))
        throw new Error('请先关闭远程访问并解绑。');
      const result = await deployment.start(payload,{verify:guard,current,
        apply:async change => {
          guard();
          saving++;
          try {
            return await request(endpoint,'POST',{...change, channel, unlocked:true,
              configRevision:state.configRevision});
          } finally { saving--; }
        }});
      guard();
      return result.accounts ? result : {...result, supportsComputer, addresses:addresses(interfaces?.())};
    }
    if (['invite', 'start', 'decide'].includes(action) && payload.access !== undefined) {
      if (!['view', 'chat', 'continue', 'agent'].includes(payload.access)) throw new Error('请选择手机权限');
      body.access = payload.access;
      if (payload.options) {
        const { scope, approvals, computer, screen, delete_sessions = false } = payload.options;
        if (!['session', 'workspace', 'all'].includes(scope) ||
            ![approvals, computer, screen, delete_sessions].every(value => typeof value === 'boolean') ||
            (computer && !supportsComputer) || (screen && !computer) ||
            (payload.access !== 'agent' && (approvals || computer || screen || delete_sessions))) {
          throw new Error('请确认设备权限');
        }
        body.options = { scope, approvals, computer, screen };
        if ('delete_sessions' in payload.options) body.options.delete_sessions = delete_sessions;
      }
    }
    if (action === 'invite' || (action === 'start' && payload.selection)) {
      const { session, workspace, generation, created } = payload.selection || {};
      body.selection = { session, workspace, generation, created };
    }
    if (action === 'start' && channel === 'quick') {
      if (!canPair()) throw new Error('请先解锁电脑');
      if (payload.consent !== true || !body.selection?.session) {
        throw new Error('请先选择会话并确认远程访问');
      }
      // A fixed managed connector. No executable, origin, key, options or
      // previously paired LAN devices may be supplied by the renderer.
      body.consent = true;
    } else if (action === 'start') {
      if (!canPair()) throw new Error('请解锁电脑后再开启局域网访问');
      const { address, hostname, port } = payload;
      if (!addresses(interfaces?.()).includes(address) || typeof hostname !== 'string'
          || !Number.isInteger(port) || port < 1024 || port > 65535 || payload.dedicated !== true) {
        throw new Error('请确认本机专用地址和端口');
      }
      if (Array.isArray(payload.restore) && payload.restore.every(id => typeof id === 'string')) {
        body.restore = [...payload.restore].sort();
      }
      if (!body.selection?.session && !body.restore?.length) throw new Error('请选择本机会话');
      const chain = await choose('选择手机已信任的 HTTPS 证书链', ['pem', 'crt']);
      verify(); request.check();
      if (!chain || !canPair()) return { cancelled: true };
      const key = await choose('选择与证书匹配的专用私钥', ['key', 'pem']);
      verify(); request.check();
      if (!key) return { cancelled: true };
      if (!addresses(interfaces?.()).includes(address)) throw new Error('网络已变化，请重新选择地址');
      Object.assign(body, { address, hostname, port, chain, key });
    } else if (official) {
      if (channel !== 'quick' || !Number.isSafeInteger(payload.configRevision) || payload.configRevision < 0 ||
          Object.keys(payload).some(key => !['action','channel','configRevision'].includes(key)))
        throw new Error('请在远程访问中重新核对托管入口。');
      body.configRevision = payload.configRevision;
    } else if (action === 'route-save' || action === 'route-check') {
      if (channel !== 'quick') throw new Error('请在远程访问中设置。');
      if (payload.mode === 'existing') {
        if (typeof payload.directory !== 'string' || typeof payload.token !== 'string' ||
            payload.directory.length > 260 || payload.token.length > 128)
          throw new Error('请填写有效的地址和独立发布令牌。');
        Object.assign(body, { mode:'existing', directory:payload.directory, token:payload.token });
      } else if (payload.mode === 'independent') body.mode = 'independent';
      else if (payload.mode !== undefined || action === 'route-save') throw new Error('请选择寻址方式。');
    } else if (action === 'awake') {
      if (!powerSaveBlocker || typeof payload.enabled !== 'boolean') throw new Error('当前电脑不支持防休眠');
      body.enabled = payload.enabled;
    } else if (action === 'decide' || action === 'remove') {
      if (typeof payload.id !== 'string') throw new Error('请选择要处理的设备');
      body.id = payload.id;
      if (action === 'decide') body.approve = payload.approve === true;
      if (action === 'decide' && payload.remember === true) body.remember = true;
    } else if (!['status', 'choices', 'stop', 'invite', 'restore-apps'].includes(action)) {
      throw new Error('不支持的移动访问操作');
    }
    await changes;
    verify();
    if (official && edit !== configRevision) throw new Error('配置已取消，请重新核对托管入口。');
    if (startingQuick && revision !== quickRevision) return { cancelled: true };
    body.unlocked = canPair();
    if (!body.unlocked && !['status', 'stop', 'remove'].includes(action)) {
      throw new Error('请先解锁电脑');
    }
    // During DNS propagation the original caller already polls. Don't
    // start a second stream of status requests from the progress indicator.
    if (action === 'status' && channel === 'quick' && openingQuick && progress) {
      return { enabled: false, progress };
    }
    if (startingQuick) {
      if (openingQuick) throw new Error('正在开启远程访问，请稍候');
      openingQuick = true;
    }
    if (action === 'start') active.add(channel);
    let result;
    try {
      if (action === 'route-save' || official) saving++;
      try { result = await request(endpoint, 'POST', body); }
      finally { if (action === 'route-save' || official) saving--; }
      if (startingQuick && result.progress) {
        // DNS sometimes takes longer than fetch's HTTP header deadline.
        // Keep one connector and the original identity/selection throughout.
        while (result.progress && revision === quickRevision) {
          progress = result.progress;
          await new Promise(resolve => setTimeout(resolve, 750));
          if (revision !== quickRevision) break;
          verify(); request.check();
          result = await request(endpoint, 'POST', { action:'status', channel });
        }
        if (revision === quickRevision) {
          verify(); request.check();
          if (!result.enabled || result.paused || !canPair()) {
            throw new Error(result.problem || '准备已中断，请重新打开移动访问');
          }
          const { consent, ...invite } = body;
          result = await request(endpoint, 'POST', { ...invite, action:'invite' });
        }
      }
      if (startingQuick && revision !== quickRevision) {
        // A delayed POST can even arrive after stop on another HTTP connection.
        if (result.enabled || result.progress) await request(endpoint, 'POST', { action: 'stop', channel });
        active.delete(channel);
        return { cancelled: true };
      }
    } catch (error) {
      if (startingQuick && progress && revision === quickRevision) {
        // A detached caller must not leave a public unpaired listener.
        await request(endpoint, 'POST', { action:'stop', channel }).catch(() => {});
        active.delete(channel);
      }
      throw error;
    } finally {
      if (startingQuick) { openingQuick = false; progress = undefined; }
    }
    if (action === 'awake' || awake.has(channel)) updateLease(channel, result, request);
    if (action === 'stop') active.delete(channel);
    else if (result.enabled || result.progress) active.add(channel);
    else if (result.enabled === false && !openingQuick) active.delete(channel);
    for (const opened of result.activeChannels || []) active.add(opened);
    verify();
    if (!canPair()) return { locked: true };
    return { ...result, ...(!supportsComputer && { supportsComputer:false }), addresses: addresses(interfaces?.()) };
  }
  act.hostState = safe => { locked = !safe; power(); };
  return act;
}

module.exports = { addresses, mobileControls };
