// Discovery and credentials always use pinned TLS. On approved LAN addresses
// only, authenticated polling can reuse the same short-lived verified channel.
// No Electron cookies, environment proxy, redirects, or trust supplied by a site.
const { lookup } = require('node:dns/promises');
const { BlockList, isIP } = require('node:net');
const https = require('node:https');
const { createHash } = require('node:crypto');
const tls = require('node:tls');
const fs = require('node:fs');
const path = require('node:path');

class SiteError extends Error {
  constructor(message, status) { super(message); this.status = status; }
}
class SiteNetworkError extends SiteError {}
class SiteTimeout extends SiteNetworkError {}
// Only transport failures and explicitly temporary HTTP statuses qualify.
// A malformed response, TLS failure or cancelled account is never transient.
function transient(error) {
  return error instanceof SiteNetworkError || [408, 429, 500, 502, 503, 504].includes(error?.status);
}
function expect(ok, message = '服务器响应无法核实') {
  if (!ok) throw new SiteError(message);
}

function canonical(value) {
  const error = '请填写 HTTPS 站点地址（域名或已获准的内网 IPv4），不含路径、账号或参数';
  expect(typeof value === 'string' && value.length <= 320 &&
    /^https:\/\/[^:/\\?#%@\s]+(?::[1-9]\d{0,4})?\/?$/iu.test(value) &&
    !/[\p{C}]/u.test(value), error);
  let url;
  try { url = new URL(value); } catch { throw new SiteError(error); }
  const name = url.hostname;
  // WHATWG URL also accepts shortened, octal and Unicode IPv4 spellings.
  // A literal may only name a dedicated LAN site, in exact dotted decimal form.
  if (isIP(name) === 4) {
    expect(value.slice(8).split(/[:/]/, 1)[0] === name && internal.check(name, 'ipv4'), error);
    return url.origin;
  }
  expect(name.length <= 253 && /\.[a-z][a-z0-9-]*$/.test(name) && !isIP(name) &&
    name.split('.').every(s => /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(s)) &&
    !/(^|\.)(localhost|internal\.metadata|metadata\.google\.internal|metadata\.azure\.com|instance-data\.ec2\.internal)$/.test(name),
  error);
  return url.origin;
}

function networks(rows) {
  const set = new BlockList();
  for (const row of rows) {
    const [address, bits] = row.split('/');
    expect(row === address + '/' + Number(bits) && isIP(address), '本机内网配置有误');
    set.addSubnet(address, Number(bits), isIP(address) === 4 ? 'ipv4' : 'ipv6');
  }
  return set;
}
const blocked = networks(['0.0.0.0/8', '100.64.0.0/10', '127.0.0.0/8', '169.254.0.0/16',
  '192.0.0.0/24', '192.0.2.0/24', '192.88.99.0/24', '198.18.0.0/15', '198.51.100.0/24',
  '203.0.113.0/24', '224.0.0.0/3', '168.63.129.16/32', '2001::/23', '2001:db8::/32',
  '2002::/16', '3fff::/20']);
const globalV6 = networks(['2000::/3']);
const internal = networks(['10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', 'fc00::/7']);

function addresses(rows, rule, localFixture = false) {
  const approved = networks(rule?.networks || []);
  expect(rows.length > 0, '无法解析站点地址');
  for (const { address } of rows) {
    const family = isIP(address);
    const kind = family === 6 ? 'ipv6' : 'ipv4';
    if (localFixture && address === '127.0.0.1') continue;
    const privateNet = internal.check(address, kind);
    expect(family && !address.includes('%') && !blocked.check(address, kind) &&
      (family === 4 || globalV6.check(address, kind) || /^f[cd]/i.test(address)) &&
      (privateNet ? approved.check(address, kind) : !rule?.networks?.length),
    '站点地址未获准。内网部署需要管理员单独配置信任范围');
  }
  return rows[0].address;
}

function privateFile(file, max = 512 * 1024) {
  const stat = fs.lstatSync(file, { throwIfNoEntry: false });
  if (!stat) return null;
  expect(stat.isFile() && stat.nlink === 1 && stat.size <= max &&
    (!process.getuid || (stat.uid === process.getuid() && !(stat.mode & 0o077))), '本机站点设置权限不正确');
  return fs.readFileSync(file);
}

// Read only from the desktop operator's profile. CA is inline PEM, never a
// renderer-supplied file path. Private-network grants do not cover public DNS.
function policy(root, origin) {
  const raw = privateFile(path.join(root, 'site-trust.json'));
  if (!raw) return;
  const config = JSON.parse(raw);
  expect(config.version === 1 && Array.isArray(config.sites), '请核对本机站点信任配置');
  const matching = config.sites.filter(item => item.origin === origin);
  if (!matching.length) return;
  const rule = matching[0];
  expect(matching.length === 1 && rule.purpose === 'account' &&
    (!rule.ca || (typeof rule.ca === 'string' && rule.ca.includes('BEGIN CERTIFICATE'))) &&
    Array.isArray(rule.networks) && rule.networks.length < 100, '请核对本机站点信任配置');
  return rule;
}

// Only the operator's protected file can select a managed browser. No paths,
// flags, authorization callbacks or browser IDs are accepted from the page.
function browserBundle(root, url) {
  const value = policy(root, new URL(url).origin)?.macOSBrowserBundleId;
  if (value === undefined) return;
  expect(typeof value === 'string' && value.length <= 160 &&
    /^[A-Za-z0-9][A-Za-z0-9-]*(?:\.[A-Za-z0-9][A-Za-z0-9-]*)+$/.test(value),
    '请检查本站的浏览器配置');
  return value;
}

function pinnedAgent(url, ip, ca, keepAlive) {
  const agent = new https.Agent({ keepAlive, maxFreeSockets: 2, maxCachedSessions: 0 });
  agent.createConnection = (options, done) => {
    const signal = options.connectGuard;
    const socket = tls.connect({
      host: ip, port: Number(url.port || 443), servername: isIP(url.hostname) ? undefined : url.hostname,
      ca: ca || undefined, rejectUnauthorized: true, minVersion: 'TLSv1.2',
      checkServerIdentity: (_, certificate) => tls.checkServerIdentity(url.hostname, certificate),
    });
    const abort = () => socket.destroy(new Error('aborted'));
    function failure(error) {
      signal.removeEventListener('abort', abort);
      done(error);
    }
    socket.once('error', failure);
    signal.addEventListener('abort', abort, { once: true });
    if (signal.aborted) abort();
    socket.once('secureConnect', () => {
      const pinned = new BlockList();
      const kind = isIP(ip) === 4 ? 'ipv4' : 'ipv6';
      pinned.addAddress(ip, kind);
      if (!socket.authorized || !socket.remoteAddress || !pinned.check(socket.remoteAddress, kind)) {
        socket.destroy(new SiteError('站点证书或网络目标无法核实'));
        return;
      }
      // After handshake the request owns cancellation. A finished request's
      // timeout must never close a socket another operation is now using.
      signal.removeEventListener('abort', abort);
      socket.off('error', failure);
      done(null, socket);
    });
  };
  if (keepAlive) {
    const keep = agent.keepSocketAlive.bind(agent);
    agent.keepSocketAlive = socket => {
      const until = Date.parse(socket.getPeerCertificate()?.valid_to);
      if (!(until > Date.now() + 30000) || !keep(socket)) return false;
      socket.setTimeout(14000);
      return true;
    };
  }
  return agent;
}

function direct(url, ip, agent, route, method, payload, bearer, signal, stream) {
  return new Promise((resolve, reject) => {
    const part = route === '/api/v1/space/part';
    const binary = route === '/api/v1/space/read';
    if (part) expect(Buffer.isBuffer(payload?.bytes) && payload.bytes.length > 0 &&
      payload.bytes.length <= 524288 && /^[a-f0-9]{64}\.[a-f0-9]{64}\.\d{1,4}\.\d{1,10}$/.test(payload.header));
    const body = part ? payload.bytes : payload ? Buffer.from(stream ? payload : JSON.stringify(payload)) : null;
    const headers = { Accept: 'application/json', Host: url.host, Connection: agent.keepAlive ? 'keep-alive' : 'close' };
    if (body) Object.assign(headers, { 'Content-Type': 'application/json', 'Content-Length': body.length });
    if (part) {
      headers['Content-Type'] = 'application/octet-stream';
      headers['X-Artifact-Part'] = payload.header;
    }
    if (binary) headers.Accept = 'application/octet-stream';
    if (stream) {
      headers.Accept = 'application/x-ndjson';
      headers['X-TCode-Inference'] = stream.permit;
    }
    if (bearer) headers.Authorization = 'Bearer ' + bearer;
    const req = https.request({ hostname: url.hostname, port: url.port || 443, agent,
      method, path: route, headers, signal, connectGuard: signal }, res => {
      if (stream && res.statusCode === 200 && /^application\/x-ndjson\b/i.test(res.headers['content-type'] || '')) {
        const decoder = new TextDecoder('utf-8', { fatal: true });
        let remaining = 6 * 1024 * 1024, line = '';
        res.on('error', reject);
        res.on('data', chunk => {
          try {
            remaining -= chunk.length;
            expect(remaining >= 0);
            const lines = (line + decoder.decode(chunk, { stream: true })).split('\n');
            line = lines.pop();
            expect(line.length <= 1024 * 1024);
            for (const value of lines) stream.frame(JSON.parse(value));
          } catch { res.destroy(new SiteError('推理响应不完整', 502)); }
        });
        res.on('end', () => {
          try {
            expect(res.complete && !line && !decoder.decode());
            resolve(null);
          } catch { reject(new SiteError('推理响应不完整', 502)); }
        });
        return;
      }
      const parts = [];
      let bytes = 0;
      res.on('error', reject);
      res.on('data', chunk => {
        bytes += chunk.length;
        if (bytes > (binary ? 524288 : (route.startsWith('/api/v1/space/') || route.startsWith('/api/v1/compute/') || route === '/api/v1/workbench') ? 2097152 : route === '/api/v1/inference/models' ? 262144 : 65536)) res.destroy(new SiteError('站点响应过大'));
        else parts.push(chunk);
      });
      res.on('end', () => {
        if (binary && res.statusCode === 200) {
          if (!res.complete || !/^application\/octet-stream\b/i.test(res.headers['content-type'] || '') ||
              res.headers['content-encoding']) return reject(new SiteError('文件分段无效', 502));
          return resolve({ data: Buffer.concat(parts).toString('base64') });
        }
        if (computeRoute(route, method)) {
          if (!res.complete || !/^application\/json\b/i.test(res.headers['content-type'] || '') ||
              res.headers['content-encoding']) return reject(new SiteError('站点回执不完整', 502));
          try {
            const value = JSON.parse(Buffer.concat(parts).toString());
            const status = res.statusCode;
            if (status === 200 || status === 201 && route === '/api/v1/compute/jobs' && method === 'POST')
              return resolve({ status, value });
            if (status === 503 && method === 'POST' && route === '/api/v1/compute/jobs' &&
                value?.reason_code === 'temporarily_unavailable' && value.acceptance === 'rejected' &&
                value.request_id && value.request_id === payload?.request_id)
              return resolve({ status, reason: value.reason_code, acceptance: 'rejected', request_id: value.request_id });
            if ([202, 400, 401, 403, 404, 409, 413, 422, 429, 503, 507].includes(status))
              return resolve({ status, reason: /^[a-z_]{1,48}$/.test(value?.reason_code) ? value.reason_code : 'unavailable' });
          } catch { /* A bad receipt cannot authorize a retry. */ }
          return reject(new SiteError('请按原任务核对结果', 502));
        }
        if (res.statusCode !== 200 || !/^application\/json\b/i.test(res.headers['content-type'] || '')) {
          reject(new SiteError(res.statusCode === 401 ? '授权已失效，请重新登录' : '站点拒绝了本次操作', res.statusCode));
          return;
        }
        try { resolve(JSON.parse(Buffer.concat(parts).toString())); }
        catch { reject(new SiteError('无法识别的站点响应')); }
      });
    });
    req.on('error', reject);
    req.end(body);
  });
}

const computeKey = '[A-Za-z0-9][A-Za-z0-9_.-]{0,127}';
const readJob = new RegExp('^/api/v1/compute/(?:targets(?:/' + computeKey +
  ')?|requests/' + computeKey + '|jobs(?:\\?after=\\d{1,16}&limit=10|/' + computeKey +
  '(?:/(?:artifacts|events|actions/' + computeKey + '))?)?)$');
const writeJob = new RegExp('^/api/v1/compute/jobs(?:/' + computeKey + '/actions)?$');
function computeRoute(route, method) {
  return typeof route === 'string' && !/\s/.test(route) &&
    (method === 'GET' ? readJob.test(route) : method === 'POST' && writeJob.test(route));
}

// Both the typed device endpoints and the installed Web client pass through
// the same address policy, trust store, peer check and credential-specific pool.
async function siteChannel(root, origin, guard, pools, bearer, resolve = lookup, localFixture = false) {
  const url = new URL(canonical(origin));
  expect(origin === url.origin);
  const rule = policy(root, origin);
  expect(!url.port || rule || +url.port >= 1024, '站点端口未获准');
  const literal = isIP(url.hostname) === 4;
  if (literal) {
    expect(rule?.networks.length === 1 && rule.networks[0] === url.hostname + '/32',
      '该内网地址尚未获准。请向管理员索取本站的信任配置');
    expect(rule.ca, '请先配置本站的内网证书');
  }
  const rows = literal ? [{ address: url.hostname }] : await Promise.race([
    resolve(url.hostname, { all: true, verbatim: false }),
    new Promise((_, reject) => guard.addEventListener('abort', () => reject(guard.reason), { once: true })),
  ]);
  const ip = addresses(rows, rule, localFixture && url.hostname.endsWith('.test') && rule?.ca);
  guard.throwIfAborted();
  let agent;
  if (literal && bearer && pools) {
    const scope = createHash('sha256').update(JSON.stringify([origin, ip, rule.ca, bearer])).digest('hex');
    agent = pools.get(scope);
    if (!agent) {
      if (pools.size >= 12) pools.delete(pools.keys().next().value);
      agent = pinnedAgent(url, ip, rule.ca, true);
      pools.set(scope, agent);
    }
  } else agent = pinnedAgent(url, ip, rule?.ca, false);
  return { url, ip, agent };
}

function transport(root, { resolve = lookup, localFixture = false } = {}) {
  // The pool belongs to this profile. Partition by the actual bearer without
  // storing it. No shared DNS entries or cross-credential socket reuse.
  const pools = new Map();
  return async (origin, route, { body, bearer, method = body ? 'POST' : 'GET', signal, stream } = {}) => {
    if (stream) expect(route === '/api/v1/inference/requests' && method === 'POST' &&
      bearer && typeof body === 'string' && /^[A-Za-z0-9_-]{43}$/.test(stream.permit) && typeof stream.frame === 'function');
    const url = new URL(canonical(origin));
    expect(origin === url.origin && (route.startsWith('/api/v1/compute/')
      ? !!bearer && !stream && computeRoute(route, method)
      : /^\/(?:\.well-known|api)\/[A-Za-z0-9/-]+$/.test(route)));
    const literal = isIP(url.hostname) === 4;
    // A pinned private host may sit behind a slow VPN. Do not retry writes
    // when the response is late. A caller's shorter budget still wins.
    const timer = AbortSignal.timeout(stream ? 195000 : literal ? 24000 : 12000);
    const guard = signal ? AbortSignal.any([signal, timer]) : timer;
    guard.throwIfAborted();
    try {
      const { ip, agent } = await siteChannel(root, origin, guard, stream ? null : pools, bearer, resolve, localFixture);
      return await direct(url, ip, agent, route, method, body, bearer, guard, stream);
    } catch (error) {
      if (error instanceof SiteError) throw error;
      if (/CERT|SSL|TLS|ISSUER|SELF_SIGNED|UNABLE_TO_VERIFY_LEAF_SIGNATURE|ERR_OSSL/.test(error?.code)) throw new SiteError('证书验证失败，请核对域名和信任链');
      if (timer.aborted && !signal?.aborted) throw new SiteTimeout('连接站点超时，请检查网络后重试');
      if (!signal?.aborted && /^(E(?:HOSTUNREACH|CONNRESET|CONNREFUSED|PIPE|NETUNREACH|TIMEDOUT|AI_AGAIN|NOTFOUND|NETDOWN|HOSTDOWN)|ERR_STREAM_PREMATURE_CLOSE)$/.test(error?.code))
        throw new SiteNetworkError('连接暂时中断，请稍后重试');
      throw new SiteError('暂时无法连接站点，请检查网络后重试');
    }
  };
}

module.exports = { transport, siteChannel, browserBundle, canonical, addresses, privateFile, SiteError, SiteTimeout, transient, expect, computeRoute };
