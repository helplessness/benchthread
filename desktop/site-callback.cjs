// Bound before beginning PKCE. A different connection, replay, GET, empty
// Origin or incorrect return path cannot consume the pending transaction.
const http = require('node:http');
const crypto = require('node:crypto');
const { SiteError } = require('./site-transport.cjs');

const secret = (size = 32) => crypto.randomBytes(size).toString('base64url');
const digest = value => crypto.createHash('sha256').update(value).digest('base64url');
const token = value => typeof value === 'string' && /^[A-Za-z0-9_-]{43}$/.test(value);
const redirect = '/tcode/return/';

async function listen(origin, signal, timeout = 300000) {
  let done = false, callback, timer, host;
  const path = redirect + secret(24);
  const state = secret();
  const verifier = secret();
  const code = new Promise((resolve, reject) => { callback = { resolve, reject }; });
  code.catch(() => {}); // cancellation can win before the external browser starts
  const server = http.createServer({ requestTimeout: 6000, headersTimeout: 5000, maxHeaderSize: 8192 },
    async (req, res) => {
      const send = (status, message) => {
        res.writeHead(status, {
          'Content-Type': 'text/plain; charset=utf-8', Connection: 'close',
          'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
          'Content-Security-Policy': "default-src 'none'; frame-ancestors 'none'",
          'X-Content-Type-Options': 'nosniff',
        });
        res.end(message);
      };
      const invalid = () => send(400, '此授权请求无效或已过期，请返回桌面。');
      if (done || req.method !== 'POST' || req.url !== path || req.headers.origin !== origin ||
          req.headers.host !== host || req.socket.remoteAddress !== '127.0.0.1' ||
          !/^application\/x-www-form-urlencoded(?:;|$)/i.test(req.headers['content-type'] || '') ||
          !/^\d{1,4}$/.test(req.headers['content-length']) || +req.headers['content-length'] > 2048) {
        return invalid();
      }
      let data = '';
      try {
        for await (const chunk of req) {
          data += chunk;
          if (data.length > 2048) return invalid();
        }
      } catch { return; }
      const values = new URLSearchParams(data);
      const value = values.get('code');
      const denied = values.get('error') === 'access_denied';
      if (done || values.size !== 3 || values.get('iss') !== origin || values.get('state') !== state ||
          (!token(value) && !denied)) return invalid();
      send(200, denied ? '已拒绝授权，可关闭此页。' : '确认信息已交给桌面。请返回 TCode 查看连接结果，可关闭此页。');
      finish(denied ? '已拒绝授权' : '', value);
    });
  server.maxConnections = 8;
  server.setTimeout(6500);
  function cancel() { finish('本次授权已取消'); }
  function finish(error, value) {
    if (done) return;
    done = true;
    clearTimeout(timer);
    signal.removeEventListener('abort', cancel);
    server.close();
    if (error) callback.reject(new SiteError(error));
    else callback.resolve(value);
  }
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', resolve);
  });
  host = '127.0.0.1:' + server.address().port;
  timer = setTimeout(() => finish('授权超时，请重新连接'), timeout);
  signal.addEventListener('abort', cancel, { once: true });
  if (signal.aborted) cancel();
  return { code, cancel, proof: { verifier, redirect_uri: 'http://' + host + path, state } };
}

module.exports = { listen, digest, token };
