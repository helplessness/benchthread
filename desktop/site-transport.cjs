// Discovery and credentials always use pinned TLS. On approved LAN addresses
// only, authenticated polling can reuse the same short-lived verified channel.
// No Electron cookies, environment proxy, redirects, or trust supplied by a site.
const { lookup } = require('node:dns/promises');
const { BlockList, isIP } = require('node:net');
const https = require('node:https');
const { createHash, X509Certificate } = require('node:crypto');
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
  const error = '请填写服务器地址，例如 192.168.1.10:8080，或 HTTPS 域名';
  if (typeof value === 'string' && !value.includes('://')) value = 'https://' + value;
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

const untrusted = new Set(['DEPTH_ZERO_SELF_SIGNED_CERT', 'SELF_SIGNED_CERT_IN_CHAIN',
  'UNABLE_TO_VERIFY_LEAF_SIGNATURE', 'UNABLE_TO_GET_ISSUER_CERT_LOCALLY']);
const keyId = cert => createHash('sha256').update(cert.publicKey.export({ type: 'spki', format: 'der' }))
  .digest('hex').match(/../g).join(':').toUpperCase();
const pinFile = (root, origin) => path.join(root, 'site-pin-' + createHash('sha256').update(origin).digest('hex') + '.pem');

// Only a verified candidate can be offered for pinning. A rejected chain
// can stop a saved connection too, without giving the UI a pin to accept.
class CertificateFailure extends SiteError {}
class CertificateReview extends CertificateFailure {
  constructor(origin, cert, previous) {
    super(previous ? '服务器身份已变化，请重新核对证书' : '请先核对服务器证书');
    this.origin = origin;
    this.fingerprint = keyId(cert);
    this.previous = previous;
    this.pem = cert.toString();
  }
  remember(root) {
    const file = pinFile(root, this.origin);
    const disk = privateFile(file, 32768);
    expect((disk ? keyId(new X509Certificate(disk)) : undefined) === this.previous, '站点信任已变化，请重新核对');
    require('./site-store.cjs').atomic(file, this.pem);
  }
}

function forgetTrust(root, origin) {
  const file = pinFile(root, origin);
  if (privateFile(file, 32768)) fs.unlinkSync(file);
}

function candidate(url, peer) {
  if (!peer?.raw || tls.checkServerIdentity(url.hostname, peer)) return;
  const cert = new X509Certificate(peer.raw);
  if (!(Date.parse(cert.validFrom) <= Date.now() && Date.now() < Date.parse(cert.validTo))) return;
  if (cert.keyUsage && !cert.keyUsage.includes('1.3.6.1.5.5.7.3.1')) return;
  return cert;
}

function pinnedAgent(root, url, ip, ca, keepAlive, pin) {
  // Retain up to one Chromium origin's HTTP/1 slots. Each socket still
  // expires before the server idle timeout, scoped to one credential.
  const agent = new https.Agent({ keepAlive, maxFreeSockets: 6, maxCachedSessions: 0 });
  agent.createConnection = (options, done) => {
    const signal = options.connectGuard;
    const pinned = new BlockList();
    const kind = isIP(ip) === 4 ? 'ipv4' : 'ipv6';
    pinned.addAddress(ip, kind);
    const matches = socket => socket.remoteAddress && pinned.check(socket.remoteAddress, kind);
    const expected = pin && keyId(pin);
    const connect = (leaf, renewed = false, retried = false) => {
      if (signal.aborted) return done(signal.reason);
      const socket = tls.connect({
        host: ip, port: Number(url.port || 443), servername: isIP(url.hostname) ? undefined : url.hostname,
        ca: leaf?.toString() || ca || undefined, allowPartialTrustChain: !!leaf,
        rejectUnauthorized: true, minVersion: 'TLSv1.2',
        checkServerIdentity: (_, cert) => tls.checkServerIdentity(url.hostname, cert),
      });
      // Capture only the public leaf before Node rejects an unknown private issuer.
      // HTTP has no socket until secureConnect and all identity checks succeed.
      let peer;
      socket.prependOnceListener('secure', () => {
        if (matches(socket)) peer = socket.getPeerCertificate(true);
      });
      // One replacement handshake on a stalled LAN path. The HTTP client
      // has no socket until done() so even a pending upload is never replayed.
      let completed = false;
      const expire = !retried && isIP(url.hostname) ? setTimeout(() => {
        if (!completed && !peer && !signal.aborted)
          socket.destroy(Object.assign(new Error('connect timeout'), { code: 'ETIMEDOUT' }));
      }, 4500) : undefined;
      const abort = () => socket.destroy(new Error('aborted'));
      const failure = error => {
        completed = true;
        clearTimeout(expire);
        signal.removeEventListener('abort', abort);
        if (!retried && !signal.aborted && !peer && isIP(url.hostname) &&
            ['ETIMEDOUT', 'ECONNRESET', 'EPIPE'].includes(error.code)) return connect(leaf, renewed, true);
        if (!ca && !signal.aborted && untrusted.has(error.code)) {
          const next = candidate(url, peer);
          if (next) {
            if (expected !== keyId(next)) return done(new CertificateReview(url.origin, next, expected));
            // A new certificate for the same key still goes through a fresh verified handshake.
            if (leaf && !renewed && !leaf.raw.equals(next.raw)) return connect(next, true);
          }
        }
        done(error);
      };
      socket.once('error', failure);
      signal.addEventListener('abort', abort, { once: true });
      if (signal.aborted) abort();
      socket.once('secureConnect', () => {
        if (completed) return;
        clearTimeout(expire);
        if (!socket.authorized || !matches(socket)) {
          socket.destroy(new SiteError('站点证书或网络目标无法核实'));
          return;
        }
        if (pin) {
          const verified = candidate(url, socket.getPeerCertificate(true));
          if (!verified || keyId(verified) !== expected) {
            socket.destroy(verified ? new CertificateReview(url.origin, verified, expected)
              : new CertificateFailure('服务器身份已变化，请重新核对证书'));
            return;
          }
          if (!verified.raw.equals(pin.raw)) {
            try {
              // Persist a renewed leaf only after a fully authenticated TLS
              // handshake. Never recreate a forgotten pin or roll back a newer one.
              const file = pinFile(root, url.origin);
              const disk = privateFile(file, 32768);
              const current = disk && new X509Certificate(disk);
              expect(current && keyId(current) === expected, '站点信任已变化，请重新连接');
              if (current.raw.equals(pin.raw) && Date.parse(verified.validTo) >= Date.parse(current.validTo))
                require('./site-store.cjs').atomic(file, verified.toString());
            } catch (err) {
              socket.destroy(err);
              return;
            }
          }
        }
        completed = true;
        signal.removeEventListener('abort', abort);
        socket.off('error', failure);
        // Keep records below the typical tunneled LAN packet size.
        if (isIP(url.hostname)) socket.setMaxSendFragment?.(1024);
        done(null, socket);
      });
    };
    connect(pin);
  };
  if (keepAlive) {
    // Honour the peer's idle window only on this credential-specific pool.
    // Older sites do not advertise it and may close connections after 5 s.
    const idle = new WeakMap();
    const add = agent.addRequest.bind(agent);
    agent.addRequest = (request, options) => {
      request.once('response', response => {
        const value = /\btimeout=(\d+)\b/i.exec(response.headers['keep-alive'] || '');
        if (response.socket) idle.set(response.socket, value ? Math.min(20000, Number(value[1]) * 1000 - 1500) : 3500);
      });
      return add(request, options);
    };
    const keep = agent.keepSocketAlive.bind(agent);
    agent.keepSocketAlive = socket => {
      const until = Date.parse(socket.getPeerCertificate()?.valid_to);
      if (!(until > Date.now() + 30000) || !keep(socket)) return false;
      const ms = idle.get(socket) ?? 3500;
      if (ms <= 0) return false;
      socket.setTimeout(ms);
      return true;
    };
  }
  return agent;
}

function direct(url, ip, agent, route, method, payload, bearer, signal, stream, assigned) {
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
        const maximum = binary ? 524288 :
          (route.startsWith('/api/v1/space/') || route.startsWith('/api/v1/compute/') || route === '/api/v1/workbench') ? 2097152 :
          ['/v1/desktop/download','/v1/desktop/resources'].includes(route) ? 1048576 :
          route === '/api/v1/inference/models' ? 262144 : 65536;
        if (bytes > maximum) res.destroy(new SiteError('站点响应过大'));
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
            if (status === 200) return resolve({ status, value });
            if ([202, 400, 401, 403, 404, 409, 413, 422, 429, 503, 507].includes(status))
              return resolve({ status, reason: /^[a-z_]{1,48}$/.test(value?.reason_code) ? value.reason_code : 'unavailable' });
          } catch { /* A bad receipt cannot authorize a retry. */ }
          return reject(new SiteError('请按原任务核对结果', 502));
        }
        if (res.statusCode !== 200 || !/^application\/json\b/i.test(res.headers['content-type'] || '')) {
          const signingIn = route === '/api/devices/login' || route === '/api/devices/register';
          const message = signingIn && ({
            400: '请核对邮箱、密码长度和邀请信息', 401: '邮箱或密码不正确',
            403: route.endsWith('register') ? '邀请不可用，请核对邮箱和邀请码' : '此账号尚未加入可用空间',
            409: '账号可能已存在，请尝试登录', 429: '尝试次数过多，请稍后再试',
          })[res.statusCode];
          reject(new SiteError(message || (res.statusCode === 401 ? '登录已失效，请重新登录' : '站点拒绝了本次操作'), res.statusCode));
          return;
        }
        try { resolve(JSON.parse(Buffer.concat(parts).toString())); }
        catch { reject(new SiteError('无法识别的站点响应')); }
      });
    });
    if (assigned) req.once('socket', assigned);
    req.on('error', reject);
    req.end(body);
  });
}

// The desktop backend can only recover an existing link by its original
// request ID. A site session's own Web application owns its job lifecycle.
function computeRoute(route, method) {
  return method === 'GET' && typeof route === 'string' && !/\s/.test(route) &&
    /^\/api\/v1\/compute\/requests\/[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$/.test(route);
}

// Both the typed device endpoints and the installed Web client pass through
// the same address policy, trust store, peer check and credential-specific pool.
async function siteChannel(root, origin, guard, pools, bearer, resolve = lookup, localFixture = false) {
  const url = new URL(canonical(origin));
  expect(origin === url.origin);
  const managed = policy(root, origin);
  expect(!url.port || managed || +url.port >= 1024, '站点端口未获准');
  const literal = isIP(url.hostname) === 4;
  const rule = managed || (literal ? { networks: [url.hostname + '/32'] } : undefined);
  if (literal && managed) {
    expect(rule.networks.length === 1 && rule.networks[0] === url.hostname + '/32' && rule.ca,
      '请检查管理员配置的站点地址和证书');
  }
  const saved = !managed && privateFile(pinFile(root, origin), 32768);
  const pin = saved ? new X509Certificate(saved) : undefined;
  const rows = literal ? [{ address: url.hostname }] : await Promise.race([
    resolve(url.hostname, { all: true, verbatim: false }),
    new Promise((_, reject) => guard.addEventListener('abort', () => reject(guard.reason), { once: true })),
  ]);
  const ip = addresses(rows, rule, localFixture && url.hostname.endsWith('.test') && rule?.ca);
  guard.throwIfAborted();
  let agent;
  if (literal && bearer && pools) {
    const scope = createHash('sha256').update(JSON.stringify([origin, ip, rule.ca, pin?.fingerprint256, bearer])).digest('hex');
    agent = pools.get(scope);
    if (!agent) {
      if (pools.size >= 12) pools.delete(pools.keys().next().value);
      agent = pinnedAgent(root, url, ip, rule.ca, true, pin);
      pools.set(scope, agent);
    }
  } else agent = pinnedAgent(root, url, ip, rule?.ca, false, pin);
  return { url, ip, agent };
}

// The task list and the transport must agree on the end-to-end read limit.
const siteReadTimeout = hostname => isIP(hostname) === 4 ? 24000 : 12000;

function transport(root, { resolve = lookup, localFixture = false, pools = new Map(), desktopIssuer } = {}) {
  // The profile's installed Web pages may reuse an idle socket from the
  // task index. siteChannel keys literal IPs by origin, trust and bearer.
  return async (origin, route, { body, bearer, method = body ? 'POST' : 'GET', signal, stream } = {}) => {
    if (stream) expect(route === '/api/v1/inference/requests' && method === 'POST' &&
      bearer && typeof body === 'string' && /^[A-Za-z0-9_-]{43}$/.test(stream.permit) && typeof stream.frame === 'function');
    const url = new URL(canonical(origin));
    expect(origin === url.origin && (route.startsWith('/api/v1/compute/')
      ? !!bearer && !stream && computeRoute(route, method)
      : /^\/(?:\.well-known|api)\/[A-Za-z0-9/-]+$/.test(route) ||
        (origin === desktopIssuer && method === 'POST' && !stream &&
          /^\/v1\/desktop\/(?:sessions|state|authorize|select|logout|resources|download)$/.test(route))));
    // A pinned private host may sit behind a slow VPN. Do not retry writes
    // when the response is late. A caller's shorter budget still wins.
    const timer = AbortSignal.timeout(stream ? 195000 : siteReadTimeout(url.hostname));
    const guard = signal ? AbortSignal.any([signal, timer]) : timer;
    guard.throwIfAborted();
    let noSocket = route === '/api/devices/refresh';
    const networkError = error => {
      if (noSocket) error.beforeDelivery = true;
      return error;
    };
    try {
      const { ip, agent } = await siteChannel(root, origin, guard, stream ? null : pools, bearer, resolve, localFixture);
      return await direct(url, ip, agent, route, method, body, bearer, guard, stream,
        noSocket ? () => { noSocket = false; } : undefined);
    } catch (error) {
      if (error instanceof SiteError) throw error;
      if (/CERT|SSL|TLS|ISSUER|SELF_SIGNED|UNABLE_TO_VERIFY_LEAF_SIGNATURE|ERR_OSSL/.test(error?.code)) {
        const trust = untrusted.has(error.code) || ['ERR_TLS_CERT_ALTNAME_INVALID', 'CERT_REVOKED',
          'CERT_UNTRUSTED', 'CERT_REJECTED', 'UNABLE_TO_GET_ISSUER_CERT'].includes(error.code);
        const Reason = trust ? CertificateFailure : SiteError;
        throw new Reason('证书验证失败，请核对域名和信任链');
      }
      if (timer.aborted && !signal?.aborted) throw networkError(new SiteTimeout('连接站点超时，请检查网络后重试'));
      if (!signal?.aborted && /^(E(?:HOSTUNREACH|CONNRESET|CONNREFUSED|PIPE|NETUNREACH|TIMEDOUT|AI_AGAIN|NOTFOUND|NETDOWN|HOSTDOWN)|ERR_STREAM_PREMATURE_CLOSE)$/.test(error?.code))
        throw networkError(new SiteNetworkError('连接暂时中断，请稍后重试'));
      throw new SiteError('暂时无法连接站点，请检查网络后重试');
    }
  };
}

module.exports = { CertificateFailure, CertificateReview, forgetTrust, transport, siteReadTimeout, siteChannel, browserBundle, canonical, addresses, privateFile, SiteError, SiteTimeout, transient, expect, computeRoute };
