// One deployment, one isolated Wrangler login. Neither token is exposed to the renderer.
const { spawn } = require('node:child_process');
const { randomBytes, createHash } = require('node:crypto');
const fs = require('node:fs');
const { lookup } = require('node:dns/promises');
const { createServer } = require('node:net');
const path = require('node:path');
const os = require('node:os');
const readline = require('node:readline');
const { stripVTControlCharacters } = require('node:util');

const scopes = ['account:read', 'workers_scripts:write', 'd1:write'];
const accountId = /^[a-f0-9]{32}$/;
const cancelled = '已取消登录，原设置不变。';
const portBusy = '登录端口 8976 正在使用，请结束另一次登录后再试。';

function environment(source, home) {
  const keep = ['PATH', 'LANG', 'SystemRoot', 'WINDIR', 'TMP', 'TEMP', 'TMPDIR'];
  if (!home) keep.push('HOME', 'USERPROFILE', 'CLOUDFLARE_ACCOUNT_ID', 'CLOUDFLARE_API_TOKEN');
  const env = Object.fromEntries(keep.filter(k => source[k]).map(k => [k,source[k]]));
  if (home) Object.assign(env, {
    HOME:home, USERPROFILE:home, XDG_CONFIG_HOME:home, XDG_DATA_HOME:home, XDG_CACHE_HOME:home,
    LOCALAPPDATA:home, APPDATA:home, TMP:home, TEMP:home, TMPDIR:home,
    CLOUDFLARE_AUTH_USE_KEYRING:'false', WRANGLER_WRITE_LOGS:'false',
    WRANGLER_LOG_PATH:path.join(home,'login.log'), WRANGLER_SEND_METRICS:'false',
    WRANGLER_HIDE_BANNER:'true', NO_COLOR:'1', CI:'1',
  });
  return env;
}

function authorizationURL(line) {
  const value = stripVTControlCharacters(line).match(/https:\/\/dash\.cloudflare\.com\/oauth2\/auth\?[^\s]+/)?.[0];
  if (!value) return;
  const url = new URL(value), q = url.searchParams;
  const requested = (q.get('scope') || '').split(' ').sort();
  if (q.get('redirect_uri') !== 'http://localhost:8976/oauth/callback' || q.get('response_type') !== 'code' ||
      q.get('code_challenge_method') !== 'S256' || !q.get('code_challenge') || !q.get('state') ||
      requested.join() !== [...scopes,'offline_access'].sort().join()) return;
  return url.href;
}

// Wrangler prints the sign-in URL before listen() reports EADDRINUSE. Don't
// send the user to a browser whose callback is already owned by another app.
async function checkCallback() {
  const addresses = await lookup('localhost', {all:true}).catch(()=>[]);
  if (!addresses.length || addresses.some(({address})=>!['127.0.0.1','::1'].includes(address)))
    throw new Error('无法确认本机登录地址，请检查 localhost 设置。');
  for (const host of new Set(addresses.map(a=>a.address))) {
    await new Promise((resolve,reject)=>{
      const probe = createServer(socket=>socket.destroy());
      probe.once('error', err=>{
        if (host==='::1' && ['EADDRNOTAVAIL','EAFNOSUPPORT'].includes(err.code) && addresses.some(a=>a.family===4))
          return resolve();
        reject(new Error(err.code==='EADDRINUSE' ? portBusy : '本机无法接收登录，请检查回调端口 8976。'));
      });
      probe.listen({host, port:8976, exclusive:true}, ()=>probe.close(resolve));
    });
  }
}

async function wranglerLogin({home,open,signal,source=process.env,exe=process.execPath,cli}) {
  const env = { ...environment(source,home), ELECTRON_RUN_AS_NODE:'1' };
  if (signal.aborted) throw new Error(cancelled);
  await checkCallback();
  if (signal.aborted) throw new Error(cancelled);
  fs.mkdirSync(path.join(home,'.wrangler'), {mode:0o700});
  const entry = cli || path.join(__dirname,'node_modules','wrangler','wrangler-dist','cli.js');
  if (!fs.existsSync(entry)) throw new Error('缺少 Cloudflare 登录组件，请更新桌面依赖。');
  return new Promise((resolve,reject) => {
    const child = spawn(exe,['--require',path.join(__dirname,'wrangler-node.cjs'),
      entry,'login','--browser=false','--use-keyring=false','--scopes',...scopes],{
      env, cwd:home, windowsHide:true, stdio:['ignore','pipe','pipe'],
    });
    let link, problem, started = false;
    const cancel = () => { problem ||= new Error(cancelled); child.kill(); };
    signal.addEventListener('abort',cancel,{once:true});
    const timer = setTimeout(() => {
      problem = new Error('登录超时，请重新登录 Cloudflare。');
      child.kill();
    },150_000);
    const read = line => {
      if (/EADDRINUSE|port is already in use/.test(line))
        problem = new Error(portBusy);
      if (started || signal.aborted || problem) return;
      try {
        const url = authorizationURL(line);
        if (!url) return;
        started = true;
        link = Promise.resolve(open(url)).catch(() => {
          problem = new Error('无法打开系统浏览器，请检查默认浏览器。');
          child.kill();
        });
      } catch {
        problem = new Error('未能打开 Cloudflare 授权页。');
        child.kill();
      }
    };
    for (const input of [child.stdout,child.stderr]) readline.createInterface({input}).on('line',read);
    child.on('error', () => { problem = new Error('无法启动 Cloudflare 登录。'); });
    child.once('close', async code => {
      clearTimeout(timer);
      signal.removeEventListener('abort',cancel);
      await link;
      if (signal.aborted || problem || code !== 0 || !started) {
        reject(problem || new Error('登录未完成，请重试或使用高级设置。'));
      } else resolve();
    });
    if (signal.aborted) cancel();
  });
}

function deployCommand({python,backendExecutable,projectRoot,source=process.env}, home, input) {
  // All account API calls happen in a short-lived dedicated process. Its output
  // is restricted to an account list, directory address or localised error.
  const env = environment(source,home);
  const args = backendExecutable ? [] : ['-IB',path.join(projectRoot,'tcode_agent','server','mobile','worker_admin.py')];
  return new Promise((resolve,reject) => {
    const fail = () => reject(new Error('部署未能确认，请检查网络后重试。'));
    const child = spawn(backendExecutable || python,[...args,'--mobile-directory-deploy'],{
      cwd: home || projectRoot, env, windowsHide:true, stdio:['pipe','pipe','ignore'],timeout:145_000,
    });
    let response = '';
    child.stdout.setEncoding('utf8');
    child.stdout.on('data', data => {
      if (response.length < 256*1024) response += data;
      else child.kill();
    });
    child.stdin.on('error',() => {});
    child.on('error',fail);
    child.on('close', code => {
      if (code !== 0) return fail();
      try {
        const value = JSON.parse(response || '{}');
        if (value.error) return reject(new Error(value.error));
        resolve(value);
      } catch { fail(); }
    });
    child.stdin.end(JSON.stringify({...input,oauth:!!home}));
  });
}

function deployments(options) {
  const login = options.login || wranglerLogin;
  const run = options.run || ((home,data) => deployCommand(options,home,data));
  let pending, closing = false;
  function clear(job) {
    if (pending === job) pending = undefined;
    clearTimeout(job.timer);
    if (job.home) fs.rmSync(job.home,{recursive:true,force:true,maxRetries:3});
  }
  const cancel = () => {
    const job = pending;
    if (!job) return;
    job.signal.abort();
    if (job.waiting) clear(job);
  };
  const shutdown = () => {
    closing = true;
    const job = pending;
    if (!job) return;
    // app.exit() skips will-quit. Do not leave the temporary login on disk
    // waiting for a network response after the desktop has exited.
    job.signal.abort();
    clear(job);
  };
  async function start(request, {verify,current,apply}) {
    if (closing) throw new Error(cancelled);
    const oauth = request.method === 'login';
    if (request.method === 'select') {
      if (!pending?.waiting || !pending.accounts.includes(request.account) || current !== pending.current)
        throw new Error('登录已失效，请重新登录。');
      clearTimeout(pending.timer);
      pending.waiting = false;
    } else {
      if (pending) throw new Error('已有部署在进行中。');
      if (!oauth && request.method !== 'token') throw new Error('请选择登录方式。');
      const home = oauth ? fs.mkdtempSync(path.join(fs.realpathSync(options.temp || os.tmpdir()),'bt-wrangler-')) : '';
      if (home && process.platform !== 'win32') fs.chmodSync(home,0o700);
      pending = {home,current,signal:new AbortController()};
    }
    const job = pending;
    const check = () => {
      if (job.signal.signal.aborted) throw new Error(cancelled);
      verify();
    };
    try {
      let account = request.account || '';
      if (oauth) {
        await login({home:job.home,open:options.open,signal:job.signal.signal});
        check();
        const {accounts} = await run(job.home,{accounts:true});
        check();
        if (!accounts?.length || accounts.some(a=>!accountId.test(a.id)))
          throw new Error('没有可用的 Cloudflare 账户。');
        if (accounts.length > 1) {
          job.accounts = accounts.map(a=>a.id);
          job.waiting = true;
          job.timer = setTimeout(cancel,120_000);
          return {accounts};
        }
        account = accounts[0].id;
      }
      if (account && !accountId.test(account)) throw new Error('请核对 32 位账户 ID。');
      check();
      const publisher = randomBytes(32).toString('base64url');
      const digest = createHash('sha256').update(publisher).digest('hex');
      const input = {account,current,digest};
      let result = await run(job.home,input);
      if (result.needsSubdomain && !current) {
        check();
        const register = 'bt-' + randomBytes(8).toString('hex');
        if (!await options.confirmSubdomain?.(register)) throw new Error('未开通子域名，原设置不变。');
        check();
        result = await run(job.home,{...input,register});
      }
      let applying = false;
      try {
        check();
        if (!/^https:\/\/[a-z0-9-]+\.[a-z0-9-]+\.workers\.dev$/.test(result.directory) ||
            (current && current !== result.directory)) throw new Error('寻址地址与原设置不符。');
        const change = current ? {action:'route-check'} :
          {action:'route-save',mode:'cloudflare',directory:result.directory,token:publisher};
        // A new workers.dev route can take time to resolve. Retry only a
        // confirmed pre-write check, never a deployment or ambiguous commit.
        for (let attempt=0; ; attempt++) {
          check();
          applying = true;
          try { return await apply(change); }
          catch (err) {
            if (!err?.notApplied || !err?.temporary || attempt >= 3) throw err;
            applying = false;
            await new Promise(resolve => setTimeout(resolve, 1500 * (attempt + 1)));
          }
        }
      } catch (err) {
        // Only discard unclaimed, newly allocated registrations. The previous issuer stays usable.
        if (!current && (!applying || err?.notApplied)) await run(job.home,{...input,discard:true}).catch(()=>{});
        throw err;
      }
    } finally {
      if (!job.waiting) clear(job);
    }
  }
  return {start,cancel,shutdown};
}

module.exports = {deployments,authorizationURL,wranglerLogin,environment,deployCommand};
