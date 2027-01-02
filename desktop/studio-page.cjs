// The installed Web bundle runs in an isolated frame, without desktop preload.
// A page owns one ephemeral loopback origin and one approved station binding.
// Never accept a renderer-selected upstream, a forwarded cookie or a remote asset.
const http = require('node:http');
const https = require('node:https');
const { isIPv4 } = require('node:net');
const { randomBytes } = require('node:crypto');
const fs = require('node:fs/promises');
const path = require('node:path');
const { pipeline } = require('node:stream/promises');
const { expect, siteChannel, SiteError } = require('./site-transport.cjs');

const localHeader = 'x-tcode-installed-page';
const secret = () => randomBytes(32).toString('hex');
const mime = {
  '.js': 'text/javascript', '.mjs': 'text/javascript', '.css': 'text/css',
  '.woff2': 'font/woff2', '.woff': 'font/woff', '.ttf': 'font/ttf',
  '.png': 'image/png', '.jpg': 'image/jpeg', '.svg': 'image/svg+xml', '.ico': 'image/x-icon',
  '.wasm': 'application/wasm', '.json': 'application/json', '.gif': 'image/gif',
};
const documentHeaders = {
  'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer',
  'Permissions-Policy': 'camera=(), microphone=(), geolocation=(), display-capture=(), clipboard-read=()',
};
const apiHeaders = { ...documentHeaders, 'Content-Security-Policy': "default-src 'none'; sandbox; frame-ancestors 'none'" };

function routeAllowed(route, method, socket) {
  if (typeof route !== 'string' || route.length > 16384 || /[#\\\s]/.test(route)) return false;
  const [name] = route.split('?');
  if (socket) return method === 'GET' && /^\/ws\/chat\?protocol_version=[a-zA-Z0-9_.%-]{1,48}$/.test(route);
  if (!['POST','GET','HEAD','PUT','PATCH','DELETE'].includes(method) || !name.startsWith('/api/') ||
      /\/\/|%(?:2e|2f|5c|25|00)|\/\.\.?(?:\/|$)/i.test(name)) return false;
  if (name.startsWith('/api/auth/')) return method === 'GET' && ['/api/auth/me','/api/auth/context'].includes(name) ||
    method === 'POST' && (name === '/api/auth/socket' ||
      /^\/api\/auth\/external\/resources\/inference\/(choices|select|preview|status)$/.test(name));
  return !/^\/api\/(?:admin|desktop|devices|tenants|invitations|registration|artifact-services|mcp\/config|config\/(?:web-models|websearch|internet-content|reload)|v1\/(?:inference|integrations|mcp))(?:\/|$)/.test(name);
}

function problem(out, code) {
  if (out.destroyed) return;
  if (out.headersSent || !out.writeHead) return out.destroy();
  out.writeHead(code, { ...apiHeaders, 'Content-Type': 'application/json' });
  out.end('{"detail":"站点连接暂不可用，请稍后重试"}');
}

async function asset(base, file) {
  const resolved = await fs.realpath(path.join(base, file));
  expect(resolved.startsWith(base + path.sep));
  return fs.readFile(resolved);
}

// A successful status can precede a stalled or broken body. Keep a small
// detail private to this request until complete, even for chunked gzip.
// Large responses switch to streaming and can never restart mid-stream.
async function readDetail(incoming, signal) {
  const chunks = [];
  let size = 0;
  const timer = setTimeout(() => {
    incoming.destroy(Object.assign(new Error('stalled detail body'), { code: 'ETIMEDOUT' }));
  }, 1800);
  try {
    for await (const part of incoming.iterator({ destroyOnReturn: false })) {
      signal.throwIfAborted();
      chunks.push(part);
      size += part.length;
      if (size >= 65536) return { bytes: Buffer.concat(chunks, size), stream: true };
      timer.refresh();
    }
    return { bytes: Buffer.concat(chunks, size), stream: false };
  } finally {
    clearTimeout(timer);
  }
}

async function createPage({ root, assets, owner, station, binding, authorize, valid, sharedPools, localFixture = false }) {
  expect(/^http:\/\/127\.0\.0\.1:\d+$/.test(owner));
  const endpoint = new URL(station);
  expect(endpoint.protocol === 'https:' && endpoint.origin === station);
  const base = await fs.realpath(assets);
  const gate = secret(), page = secret(), pools = sharedPools || new Map();
  const stop = new AbortController(), connections = new Set();
  const pendingReads = new Map();
  let origin;
  const alive = () => !stop.signal.aborted && valid();
  const server = http.createServer({ headersTimeout: 10000, requestTimeout: 90000 },
    (req, res) => void serve(req, res).catch(() => problem(res, 503)));
  server.on('connection', channel => {
    connections.add(channel);
    channel.once('close', () => connections.delete(channel));
    channel.on('error', () => channel.destroy());
  });
  server.on('upgrade', (req, local, head) => {
    void serve(req, local, head).catch(() => local.destroy());
  });

  async function serve(req, out, head) {
    const socket = head !== undefined;
    const { method, url: route, headers } = req;
    if (!alive() || headers[localHeader] !== gate || 'http://' + headers.host !== origin ||
        headers.authorization || headers.cookie || (headers.origin && headers.origin !== origin))
      return problem(out, 403);
    if (!socket && method === 'GET' && route === '/') {
      const source = (await asset(base, 'index.html')).toString('utf8');
      const meta = '<meta name="tcode-endpoint" content="' + endpoint.origin + '">' +
        '<meta name="tcode-site" content="1"><meta name="tcode-studio" content="' + owner + '">';
      const policy = "default-src 'self'; base-uri 'none'; object-src 'none'; form-action 'none'; " +
        "script-src 'self' 'wasm-unsafe-eval'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; " +
        "font-src 'self' data:; media-src 'self' blob:; worker-src 'self' blob:; frame-src 'self' blob:; " +
        "frame-ancestors " + owner + "; connect-src 'self' " + origin.replace(/^http/, 'ws');
      out.writeHead(200, { ...documentHeaders, 'Content-Type': 'text/html; charset=utf-8', 'Content-Security-Policy': policy });
      return out.end(source.replace('<head>', '<head>' + meta));
    }
    if (!socket && method === 'GET' && route === '/molstar.html') {
      const data = await asset(base, 'molstar.html');
      out.writeHead(200, { ...documentHeaders, 'Content-Type': 'text/html; charset=utf-8',
        'Content-Security-Policy': "frame-ancestors 'self' " + owner + "; object-src 'none'; base-uri 'self'" });
      return out.end(data);
    }
    if (!socket && method === 'GET' && route === '/mcp-viewer.html') {
      // srcdoc would inherit the Studio's script policy. Only this opaque,
      // non-networked child can run a self-contained, user-opened result.
      const policy = "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; " +
        "style-src 'unsafe-inline'; img-src data: blob:; font-src data:; media-src data: blob:; " +
        "base-uri 'none'; form-action 'none'; connect-src 'none'; frame-ancestors 'self' " + owner;
      out.writeHead(200, { ...documentHeaders, 'Content-Type': 'text/html; charset=utf-8',
        'Content-Security-Policy': policy });
      return out.end(`<!doctype html><meta charset="utf-8"><script>
        function receive(event) {
          if (event.source !== parent || event.origin !== ${JSON.stringify(origin)} ||
              event.data?.type !== 'tcode-result-document' || typeof event.data.html !== 'string') return;
          removeEventListener('message', receive);
          document.open(); document.write(event.data.html); document.close();
        }
        addEventListener('message', receive);
      </script>`);
    }
    if (!socket && method === 'GET' && (route === '/favicon.ico' || /^\/(?:assets|vendor)\/[\w@./+-]+$/.test(route)) &&
        !route.includes('..') && Object.hasOwn(mime, path.extname(route))) {
      const data = await asset(base, route.slice(1));
      out.writeHead(200, { ...documentHeaders, 'Content-Type': mime[path.extname(route)] });
      return out.end(data);
    }
    if (!routeAllowed(route, method, socket)) return problem(out, 403);
    if ((socket || !['GET','HEAD'].includes(method)) && headers.origin !== origin) return problem(out, 403);
    if (socket && (headers.upgrade?.toLowerCase() !== 'websocket' || headers['sec-websocket-version'] !== '13' ||
        !/^tcode-v1,\s*[a-zA-Z0-9_-]{43}$/.test(headers['sec-websocket-protocol'] || ''))) return out.destroy();
    const disconnect = new AbortController();
    out.once('close', () => disconnect.abort());
    const signal = AbortSignal.any([stop.signal, disconnect.signal]);
    await forward(req, out, head, signal);
  }

  async function forward(req, out, head, signal, previousMs) {
    const retried = previousMs !== undefined;
    const started = performance.now();
    const socket = head !== undefined;
    const { method, url: route, headers } = req;
    const read = !socket && (method === 'GET' || method === 'HEAD') &&
      !headers['transfer-encoding'] && !Number(headers['content-length'] || 0);
    if (signal.aborted || !alive()) return problem(out, 401);
    let access;
    try { access = await authorize(signal); }
    catch (error) { return problem(out, error.status === 401 ? 401 : 503); }
    const guard = AbortSignal.any([signal, AbortSignal.timeout(24000)]);
    const resolve = localFixture && endpoint.hostname.endsWith('.test')
      ? async () => [{ address: '127.0.0.1' }] : undefined;
    const { url, agent } = await siteChannel(root, station, guard, socket ? null : pools, access, resolve, !!resolve);
    if (!alive()) return problem(out, 401);
    guard.throwIfAborted();
    const fields = { Host: url.host, Authorization: 'Bearer ' + access, 'X-TCode-Studio': page };
    const viewer = !socket && method === 'POST' && route === '/api/mcp-apps/v1/job-result';
    const pathname = route.split('?')[0];
    const summary = read && method === 'GET' && !headers.range &&
      /^\/api\/(?:sessions(?:\/[a-zA-Z0-9_:-]{1,160})?|skills|symphony\/local-issues|async-completions|runtime\/jobs\/exec-[a-f0-9]{32})$/.test(pathname);
    const filters = summary && route.startsWith('/api/symphony/local-issues?') ? new URL(route, origin).searchParams : null;
    const detail = summary && !retried && (
      /^\/api\/(?:sessions\/[a-zA-Z0-9_:-]{1,160}|runtime\/jobs\/exec-[a-f0-9]{32})$/.test(pathname) ||
      filters?.has('receipt_session_id') || /^exec-[a-f0-9]{32}$/.test(filters?.get('q') || '')
    );
    const compressed = (viewer || summary) && (headers['accept-encoding'] || '').split(',').some(v => v.trim().toLowerCase() === 'gzip');
    if (compressed) fields['Accept-Encoding'] = 'gzip';
    const copy = socket ? ['sec-websocket-key','sec-websocket-version','sec-websocket-protocol'] :
      ['accept','content-type','content-length','x-tcode-context-version','x-tcode-csrf','x-tcode-session','x-artifact-part','range','if-range'];
    for (const name of copy) if (headers[name]) fields[name] = headers[name];
    if (socket) Object.assign(fields, { Connection: 'Upgrade', Upgrade: 'websocket' });
    // While a new LAN socket is handshaking, another verified one may have
    // returned to this account's pool. Re-enter that pool once on a stall.
    // The transport detaches this guard before handing HTTP the socket.
    const connectGuard = detail && isIPv4(url.hostname)
      ? AbortSignal.any([guard, AbortSignal.timeout(1400)]) : guard;
    const call = https.request({ hostname: url.hostname, port: url.port || 443, agent, path: route, method,
      headers: fields, signal, connectGuard });
    const requested = performance.now();
    let connected = requested;
    if (summary) call.once('socket', () => { connected = performance.now(); });
    const retry = () => forward(req, out, head, signal, performance.now() - started).catch(() => problem(out, 503));
    let received = false;
    // Even a just-connected socket may stall after the TLS handshake.
    // For interactive, bodyless detail reads only, spend the existing retry
    // earlier. Never start two requests together or replay visible bytes.
    // Opening a receipt also probes the site's viewer. Its read-only POST
    // can signal a busy site, but only a detail GET can arm the retry timer.
    if (summary || viewer) call.once('finish', () => {
      if (received || call.destroyed) return;
      pendingReads.set(call, performance.now());
      let timer;
      const clear = () => { pendingReads.delete(call); clearTimeout(timer); };
      call.once('response', clear);
      call.once('close', clear);
      const channel = call.socket;
      if (!detail || !channel || !Number.isFinite(channel.bytesRead)) return;
      const initial = channel.bytesRead;
      const recover = () => {
        if (!received && !call.destroyed && !signal.aborted && channel.bytesRead === initial) {
          call.destroy(Object.assign(new Error('idle site socket'), { code: 'ETIMEDOUT' }));
        }
      };
      timer = setTimeout(() => {
        // A fresh socket or several slow reads may just mean a busy site.
        // Give the original response one grace period in either case.
        const cutoff = performance.now() - 600;
        if (!call.reusedSocket || [...pendingReads].some(([other, at]) => other !== call && at <= cutoff)) {
          timer = setTimeout(recover, 1400);
          return;
        }
        recover();
      }, 1200);
    });
    call.setTimeout(socket ? 25000 : read ? 15000 : 65000,
      () => call.destroy(Object.assign(new Error('station timeout'), { code: 'ETIMEDOUT' })));
    call.once('error', error => {
      if (received || signal.aborted) return;
      // The TLS connection guard closes a stalled socket with 'aborted'
      // before it can supply a response. A closed frame was handled above.
      if (read && !retried && alive() &&
          ((!call.socket && connectGuard.aborted) || ['ECONNRESET','ETIMEDOUT','EPIPE'].includes(error.code))) {
        void retry();
      } else problem(out, 503);
    });
    call.once('response', incoming => {
      received = true;
      const type = incoming.headers['content-type'] || 'application/octet-stream';
      const status = incoming.statusCode;
      if (!alive() || socket || (status >= 300 && status < 400)) {
        incoming.destroy();
        return problem(out, 502);
      }
      if (status === 401) {
        // A delayed request can arrive after the device rotated its token. Only
        // a current denial may retire the Web app. Re-authorize against the
        // exact binding and never replay a mutation or a socket ticket.
        incoming.resume();
        void authorize(signal).then(current => {
          if (signal.aborted) return;
          if (!alive() || current === access) return problem(out, 401);
          if (!read || retried) return problem(out, 503);
          return retry();
        }).catch(error => problem(out, error.status === 401 ? 401 : 503));
        return;
      }
      // No upstream headers may change browser state or supply executable code.
      const safe = /^(?:application\/(?:json|octet-stream|pdf|x-ndjson)|text\/(?:event-stream|plain)|image\/(?:png|jpeg|webp|gif)|video\/mp4|audio\/(?:mpeg|wav))(?:;|$)/i.test(type);
      const reply = { ...apiHeaders, 'Content-Type': safe ? type : 'application/octet-stream' };
      if (summary && status === 200 && safe) {
        // The connection agent hands off only an authenticated TLS socket.
        // Site time (when supplied) is contained in the upstream interval.
        const timing = ['prepare;dur=' + Math.round(requested - started),
          'connect;dur=' + Math.round(connected - requested),
          'upstream;dur=' + Math.round(performance.now() - connected)];
        if (retried) timing.push('previous;dur=' + Math.round(previousMs));
        const site = incoming.headers['server-timing'];
        if (compressed && typeof site === 'string' && /^site;dur=\d{1,7}$/.test(site)) timing.push(site);
        reply['Server-Timing'] = timing.join(', ');
      }
      for (const name of ['content-length','content-range','accept-ranges','content-disposition','x-artifact-part','x-artifact-sha256']) {
        if (incoming.headers[name]) reply[name] = incoming.headers[name];
      }
      if (incoming.headers['content-encoding'] && incoming.headers['content-encoding'] !== 'identity') {
        if (!compressed || status !== 200 || !/^application\/json(?:;|$)/i.test(type) || incoming.headers['content-encoding'] !== 'gzip') {
          incoming.destroy();
          return problem(out, 502);
        }
        reply['Content-Encoding'] = 'gzip';
      }
      if (!safe) reply['content-disposition'] = 'attachment';
      if (detail && status === 200 && /^application\/json(?:;|$)/i.test(type) &&
          !reply['content-range'] && Number(reply['content-length'] || 0) <= 65536) {
        void readDetail(incoming, signal).then(({ bytes, stream }) => {
          if (!alive() || signal.aborted) {
            incoming.destroy();
            return problem(out, 401);
          }
          out.writeHead(status, reply);
          if (!stream) return out.end(bytes);
          out.write(bytes);
          return pipeline(incoming, out);
        }, error => {
          incoming.destroy();
          if (signal.aborted) return;
          if (alive() && !out.headersSent &&
              ['ECONNRESET', 'ERR_STREAM_PREMATURE_CLOSE', 'ETIMEDOUT'].includes(error.code)) return retry();
          problem(out, 503);
        }).catch(() => out.destroy());
        return;
      }
      out.writeHead(status, reply);
      void pipeline(incoming, out).catch(() => out.destroy());
    });
    if (socket) {
      call.once('upgrade', (res, remote, bytes) => {
        if (!alive() || signal.aborted || res.statusCode !== 101 || res.headers['sec-websocket-protocol'] !== 'tcode-v1' ||
            !/^[A-Za-z0-9+/]{27}=$/.test(res.headers['sec-websocket-accept'] || '') || res.headers['sec-websocket-extensions']) {
          remote.destroy(); out.destroy(); return;
        }
        remote.setTimeout(0);
        remote.on('error', () => out.destroy());
        out.once('close', () => remote.destroy());
        remote.once('close', () => out.destroy());
        out.write('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n' +
          'Sec-WebSocket-Protocol: tcode-v1\r\nSec-WebSocket-Accept: ' + res.headers['sec-websocket-accept'] + '\r\n\r\n');
        if (head.length) remote.write(head);
        if (bytes.length) out.write(bytes);
        remote.pipe(out).pipe(remote);
      });
      call.end();
    } else if (read) call.end();
    else req.pipe(call);
  }

  function close() {
    if (stop.signal.aborted) return;
    stop.abort();
    server.close();
    for (const channel of connections) channel.destroy();
    // stop.abort() cancels this page's requests. The profile owns any
    // shared agents, including requests from other active Web documents.
    if (!sharedPools) {
      for (const agent of pools.values()) agent.destroy();
      pools.clear();
    }
  }
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', resolve);
  });
  origin = 'http://127.0.0.1:' + server.address().port;
  if (!alive()) { close(); throw new SiteError('站点身份已变化', 401); }
  return { origin, owner, binding, gate, close };
}

// This header is added only inside Electron. A process that discovers a local
// port, a sibling preview, or an ordinary browser cannot borrow the connection.
function pageRequest(details, pages, main) {
  const headers = details.requestHeaders;
  const target = new URL(details.url.replace(/^ws/, 'http')).origin;
  for (const name of Object.keys(headers)) if (name.toLowerCase() === localHeader) delete headers[name];
  if (!pages?.size) return;
  const frame = details.frame;
  const child = frame && frame.parent === main;
  const page = pages.get(target);
  const studio = [...pages.values()].find(p => frame?.url?.startsWith(p.origin + '/') ||
    frame?.parent?.url?.startsWith(p.origin + '/'));
  if (!page) return studio ? { cancel: true } : undefined;
  if (!main || !frame || main.url.split(/[?#]/)[0] !== page.owner + '/desktop.html') return { cancel: true };
  const childUrl = frame.url.split('#')[0];
  const studioUrl = page.origin + '/';
  const topPage = child && (childUrl === studioUrl || (details.resourceType === 'subFrame' &&
    details.url === studioUrl && (!childUrl || childUrl === 'about:blank')));
  // A nested viewer never receives a credential for the site API or another
  // page. Only the packaged molecule viewer can load local JS, CSS and fonts.
  const route = details.url.slice(page.origin.length).split('#')[0];
  const nested = frame.parent?.parent === main && frame.parent.url.split('#')[0] === studioUrl &&
    details.method === 'GET' && (
      (details.resourceType === 'subFrame' && ['/molstar.html','/mcp-viewer.html'].includes(route)
        && (!childUrl || childUrl === 'about:blank' || childUrl === page.origin + route)) ||
      (childUrl === studioUrl + 'molstar.html' && /^(?:script|stylesheet|font|image|other)$/.test(details.resourceType)
        && /^\/(?:assets|vendor)\/[\w@./+-]+$/.test(route) && !route.includes('..'))
    );
  if (!topPage && !nested) return { cancel: true };
  for (const name of Object.keys(headers)) {
    if (['cookie','authorization','x-tcode-desktop-window','x-tcode-desktop-native'].includes(name.toLowerCase())) delete headers[name];
  }
  headers[localHeader] = page.gate;
  return { requestHeaders: headers };
}

module.exports = { createPage, pageRequest, routeAllowed };
