const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const { createPage, pageRequest, routeAllowed } = require('../studio-page.cjs');

test('installed page has no external address or privileged route parameter', () => {
  for (const denied of ['https://example.test/api/models','/api/../auth','/api/files/%2e%2e/auth','/api/files/%2Fadmin',
    '/api//admin','/api/desktop/space','/api/auth/logout','/api/devices/register','/api/devices/login','/api/v1/integrations','/api/config/web-models',
    '/api/admin/users','/api/v1/inference/requests','/api/v1/mcp','/assets/app.js']) {
    assert.equal(routeAllowed(denied, 'POST', false), false, denied);
  }
  assert.equal(routeAllowed('/api/sessions/one?bust=1', 'GET', false), true);
  assert.equal(routeAllowed('/api/v1/space/part', 'POST', false), true);
  assert.equal(routeAllowed('/ws/chat?protocol_version=2', 'GET', true), true);
  assert.equal(routeAllowed('/ws/chat?protocol_version=2&another=4', 'GET', true), false);
});

test('only a directly owned app frame can make same-page requests, never carrying the gate cookie', () => {
  const owner = 'http://127.0.0.1:9345', origin = 'http://127.0.0.1:8345';
  const main = {url: owner + '/desktop.html'}, frame = {parent:main, url:origin + '/#/console'};
  const pages = new Map([[origin,{origin,owner,gate:'frame-only'}]]);
  const send = (url, source = frame) => pageRequest({frame:source, url, resourceType:'xhr',
    requestHeaders:{Cookie:'desktop-only',Authorization:'foo','X-TCode-Installed-Page':'forged','X-TCode-Desktop-Native':'secret'}}, pages, main);
  assert.deepEqual(send(origin + '/api/sessions'), {requestHeaders:{'x-tcode-installed-page':'frame-only'}});
  for (const source of [main, {...frame,parent:{}}, {...frame,url:'https://example.test/'}, {parent:frame,url:frame.url}])
    assert.deepEqual(send(origin + '/',source), {cancel:true});
  assert.deepEqual(send(owner + '/api/sessions'), {cancel:true});
  assert.deepEqual(send('https://example.test/'), {cancel:true});
});

test('viewer subframes can only receive their own document and packaged molecule assets', () => {
  const owner = 'http://127.0.0.1:9345', origin = 'http://127.0.0.1:8345';
  const main = {url: owner + '/desktop.html'}, frame = {parent:main, url:origin + '/#/console'};
  const pages = new Map([[origin,{origin,owner,gate:'frame-only'}]]);
  const send = (url, source, resourceType='script', method='GET') => pageRequest({
    frame:source, url, resourceType, method, requestHeaders:{ Cookie:'blocked', Authorization:'remove' },
  }, pages, main);
  const blank = {parent:frame,url:'about:blank'};
  const molecule = {parent:frame,url:origin + '/molstar.html#preview'};
  const result = {parent:frame,url:origin + '/mcp-viewer.html'};
  for (const page of ['molstar.html','molstar.html#preview','mcp-viewer.html'])
    assert.ok(send(origin + '/' + page,blank,'subFrame').requestHeaders);
  assert.deepEqual(send(origin + '/vendor/molstar-5.11.0/molstar.js',molecule),
    {requestHeaders:{'x-tcode-installed-page':'frame-only'}});
  for (const child of [molecule, result, blank]) {
    assert.deepEqual(send(origin + '/api/sessions',child,'xhr'),{cancel:true});
    assert.deepEqual(send(origin + '/api/mcp-apps/v1/job-result',child,'xhr','POST'),{cancel:true});
    assert.deepEqual(send('https://example.test/',child,'subFrame'),{cancel:true});
  }
  assert.deepEqual(send(origin + '/assets/bundle.js',result),{cancel:true});
  assert.deepEqual(send(origin + '/assets/bundle.js',{...molecule,parent:{url:'https://other.test/',parent:main}}),{cancel:true});
});

test('a local port alone grants no access, only packaged assets are delivered and release is final', async t => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(),'studio-local-'));
  t.after(()=>fs.rm(root,{recursive:true,force:true}));
  const owner = 'http://127.0.0.1:9345';
  await fs.writeFile(path.join(root,'index.html'),'<html><head></head></html>');
  await fs.writeFile(path.join(root,'favicon.ico'),'installed icon');
  await fs.writeFile(path.join(root,'molstar.html'),'<html>installed viewer</html>');
  await fs.mkdir(path.join(root,'assets'));
  await fs.writeFile(path.join(root,'assets','main.js'),'installed');
  let live = true;
  const page = await createPage({root,owner,assets:root,station:'https://example.test',binding:'one',
    authorize:()=>assert.fail('no remote requests'),valid:()=>live});
  t.after(()=>page.close());
  const url = page.origin + '/';
  const headers = {'X-TCode-Installed-Page':page.gate};
  assert.equal((await fetch(url)).status,403);
  const result = await fetch(url,{headers});
  assert.equal(result.status,200);
  assert.match(await result.text(),/name="tcode-site"/);
  assert.ok(result.headers.get('Content-Security-Policy').includes('frame-ancestors ' + owner));
  assert.doesNotMatch(result.headers.get('Content-Security-Policy'), /script-src[^;]*'unsafe-inline'/);
  assert.match(await (await fetch(url+'molstar.html',{headers})).text(), /installed viewer/);
  const sandbox = await fetch(url+'mcp-viewer.html',{headers});
  const csp = sandbox.headers.get('Content-Security-Policy');
  assert.match(csp, /sandbox allow-scripts;/);
  assert.doesNotMatch(csp, /allow-same-origin/);
  assert.match(csp, /connect-src 'none'/);
  const bootstrap = await sandbox.text();
  assert.ok(bootstrap.includes(page.origin) && !bootstrap.includes(page.gate));
  assert.equal(await (await fetch(url+'assets/main.js',{headers})).text(),'installed');
  assert.equal((await fetch(url+'favicon.ico')).status,403);
  const icon = await fetch(url+'favicon.ico',{headers});
  assert.equal(icon.headers.get('content-type'),'image/x-icon');
  assert.equal(await icon.text(),'installed icon');
  assert.equal((await fetch(url+'api/desktop/space',{headers})).status,403);
  assert.equal((await fetch(url,{headers:{...headers,Cookie:'foreign'}})).status,403);
  assert.equal((await fetch(url,{headers:{...headers,Origin:owner}})).status,403);
  live=false;
  assert.equal((await fetch(url,{headers})).status,403);
  page.close();
  await assert.rejects(fetch(url,{headers}));
});

test('only negotiated viewer and narrow JSON reads pass gzip to the installed page', async t => {
  const { PassThrough } = require('node:stream');
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'studio-document-'));
  t.after(() => fs.rm(root, {recursive:true,force:true}));
  const observed = [];
  t.mock.method(require('node:https'), 'request', options => {
    const encoding = options.headers['Accept-Encoding'];
    observed.push(encoding);
    const call = new PassThrough();
    call.setTimeout = () => {};
    call.resume();
    call.once('finish', () => {
      const reply = new PassThrough();
      reply.statusCode = 200;
      reply.headers = {'content-type':'application/json'};
      reply.headers['server-timing'] = options.path === '/api/sessions' ? 'site;dur=13' : 'site;dur=8, secret;desc="private"';
      if (encoding) reply.headers['content-encoding'] = observed.length === 4 ? 'br' : 'gzip';
      call.emit('response', reply);
      reply.end(encoding ? require('node:zlib').gzipSync('{"doc":"内容"}') : '{}');
    });
    return call;
  });
  const page = await createPage({root, owner:'http://127.0.0.1:9345',assets:root,station:'https://10.20.30.40:18663',
    binding:'mine', authorize: async () => 'current', valid: () => true});
  t.after(()=>page.close());
  const read = (route = '/api/mcp-apps/v1/job-result', encoding = 'gzip, deflate') =>
    fetch(page.origin + route, {method:'POST',body:'{}',headers:{
      'X-TCode-Installed-Page':page.gate, Origin:page.origin,'Accept-Encoding':encoding}});
  const compressed = await read();
  assert.equal(compressed.headers.get('content-encoding'), 'gzip');
  assert.equal(compressed.headers.get('server-timing'), null);
  assert.deepEqual(await compressed.json(), {doc:'内容'});
  assert.deepEqual(await (await read(undefined,'gzip;q=0')).json(), {});
  assert.deepEqual(await (await read('/api/sessions/sample')).json(), {});
  assert.equal((await read()).status, 502);
  assert.deepEqual(observed,['gzip',undefined,undefined,'gzip']);
  const load = (path, extra) => fetch(page.origin + path, { headers: {
    'X-TCode-Installed-Page':page.gate, 'Accept-Encoding':'gzip', ...extra,
  }});
  for (const path of ['/api/sessions/sample', '/api/sessions', '/api/symphony/local-issues?q=task',
    '/api/skills?workspace_id=sample', '/api/async-completions', '/api/runtime/jobs/exec-' + '1'.repeat(32) + '?session_id=sample']) {
    const doc = await load(path);
    assert.equal(doc.headers.get('content-encoding'), 'gzip');
    const timing = doc.headers.get('server-timing');
    assert.match(timing, /^prepare;dur=\d+, connect;dur=\d+, upstream;dur=\d+(, site;dur=13)?$/);
    assert.equal(timing.includes('site;dur='), path === '/api/sessions');
    assert.deepEqual(await doc.json(), {doc:'内容'});
  }
  for (const path of ['/api/auth/context','/api/sessions/sample/side-chats','/api/skills/sample','/api/files/read','/api/runtime/jobs/local']) {
    const doc = await load(path);
    assert.equal(doc.headers.get('server-timing'), null);
    assert.deepEqual(await doc.json(), {});
  }
  assert.deepEqual(await (await load('/api/sessions/sample',{Range:'bytes=1-3'})).json(), {});
});

test('a timed-out page connection retries one safe read only while the binding is live', async t => {
  const { PassThrough } = require('node:stream');
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'studio-connect-'));
  t.after(() => fs.rm(root, {recursive:true,force:true}));
  const station = 'https://10.20.30.40:18663';
  await fs.writeFile(path.join(root,'site-trust.json'), JSON.stringify({
    version:1,sites:[{origin:station,purpose:'account',networks:['10.20.30.40/32'],ca:require('node:tls').rootCertificates[0]}]
  }), {mode:0o600});
  let guard, live = true, stalls = 1, calls = 0;
  const original = AbortSignal.timeout;
  t.mock.method(AbortSignal, 'timeout', ms => {
    if (ms !== 24000) return original(ms);
    guard = new AbortController();
    return guard.signal;
  });
  t.mock.method(require('node:https'), 'request', options => {
    calls++;
    const call = new PassThrough();
    call.setTimeout = () => {};
    call.resume();
    call.once('finish', () => {
      if (stalls) {
        if (stalls < 0) live = false;
        stalls--;
        guard.abort();
        assert.equal(options.connectGuard.aborted, true);
        call.emit('error', new Error('aborted'));
        return;
      }
      const reply = new PassThrough();
      reply.headers = {'content-type':'application/json'};
      reply.statusCode = 200;
      call.emit('response', reply);
      reply.end('{}');
    });
    return call;
  });
  const page = await createPage({root,owner:'http://127.0.0.1:9345',assets:root,station,binding:'mine',
    authorize:async ()=>'current',valid:()=>live});
  t.after(()=>page.close());
  const get = () => fetch(page.origin+'/api/auth/context',{headers:{'X-TCode-Installed-Page':page.gate}});
  assert.equal((await get()).status,200);
  assert.equal(calls,2);
  stalls=2;
  assert.equal((await get()).status,503);
  assert.equal(calls,4);
  stalls=1;
  const write = await fetch(page.origin+'/api/sessions',{method:'POST',
    headers:{'X-TCode-Installed-Page':page.gate,Origin:page.origin},body:'{}'});
  assert.equal(write.status,503);
  assert.equal(calls,5);
  stalls=-1;
  assert.notEqual((await get()).status,200);
  assert.equal(calls,6);
});

test('a connecting detail can re-enter the verified pool once, never for a list or a write', async t => {
  const { PassThrough } = require('node:stream');
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'studio-joining-'));
  t.after(() => fs.rm(root, { recursive:true, force:true }));
  const page = await createPage({ root, owner:'http://127.0.0.1:9345', assets:root,
    station:'https://10.20.30.40:18663', binding:'one', authorize:async () => 'current', valid:()=>true });
  t.after(()=>page.close());
  const original = AbortSignal.timeout;
  let early;
  t.mock.method(AbortSignal, 'timeout', ms => {
    if (ms !== 1400) return original(ms);
    early = new AbortController();
    return early.signal;
  });
  const seen = [];
  t.mock.method(require('node:https'), 'request', ({connectGuard, method}) => {
    const call = new PassThrough({ autoDestroy:false });
    call.setTimeout = () => {};
    call.resume();
    call.once('finish', () => {
      seen.push([method, !!early]);
      if (early) {
        early.abort();
        early = undefined;
        assert.ok(connectGuard.aborted);
        call.destroy(new Error('aborted'));
        return;
      }
      const response = new PassThrough();
      response.statusCode = 200;
      response.headers = {'content-type':'application/json'};
      call.emit('response', response);
      response.end('{}');
    });
    return call;
  });
  const read = async (path, method='GET') => {
    const res = await fetch(page.origin + '/api/' + path, { method,
      headers:{'X-TCode-Installed-Page':page.gate, Origin:page.origin} });
    assert.equal(res.status,200);
    await res.json();
  };
  await read('sessions/one');
  await read('symphony/local-issues?q=exec-' + 'a'.repeat(32));
  await read('symphony/local-issues?q=abc');
  await read('sessions/one','POST');
  assert.deepEqual(seen,[['GET',true],['GET',false],['GET',true],['GET',false],['GET',false],['POST',false]]);
});

test('a silent detail read recovers once on both new and reused sockets, never after progress', async t => {
  const { PassThrough } = require('node:stream');
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'studio-stalled-'));
  t.after(() => fs.rm(root, {recursive:true,force:true}));
  const calls = new Map();
  const page = await createPage({root, owner:'http://127.0.0.1:9345', assets:root,
    station:'https://10.20.30.40:18663', binding:'mine', authorize:async () => 'current', valid:()=>true});
  t.after(()=>page.close());
  t.mock.method(require('node:https'), 'request', ({path: route, method}) => {
    const key = method + ' ' + route;
    const index = (calls.get(key) || 0) + 1;
    calls.set(key, index);
    const request = new PassThrough({ autoDestroy: false });
    request.socket = {bytesRead:42};
    request.reusedSocket = !route.endsWith('new');
    request.setTimeout = () => {};
    request.resume();
    request.once('finish', () => {
      const doc = new PassThrough();
      doc.statusCode = 200;
      doc.headers = {'content-type':'application/json'};
      if (route.endsWith('body')) request.emit('response', doc);
      if (route.endsWith('partial')) setImmediate(() => request.socket.bytesRead++);
      const timer = setTimeout(() => {
        if (!route.endsWith('body')) request.emit('response', doc);
        doc.end(JSON.stringify({index}));
      }, index === 1 && route.includes('stalled') ? 3300 : 1500);
      request.once('error', () => clearTimeout(timer));
    });
    return request;
  });
  const headers = {'X-TCode-Installed-Page':page.gate, Origin:page.origin};
  const read = async (route, count, method='GET') => {
    const result = await fetch(page.origin + '/api/' + route, {headers,method});
    assert.equal(result.status, 200);
    assert.equal((await result.json()).index, count);
    assert.equal(calls.get(method + ' /api/' + route), count);
    assert.equal(result.headers.get('server-timing')?.includes('previous;dur=') ?? false, count === 2);
  };
  await Promise.all([
    // A short site-wide stall is not evidence of independent dead sockets.
    read('sessions/selected', 1), read('symphony/local-issues?receipt_session_id=demo', 1),
    read('runtime/jobs/exec-' + 'a'.repeat(32), 1), read('sessions/stalled', 2),
    read('sessions/new', 1), read('sessions/partial', 1), read('sessions/body', 1),
    read('symphony/local-issues?receipt_session_id=stalled-new', 2),
    read('symphony/local-issues?workspace_id=stalled-new', 1),
    read('sessions/selected', 1, 'POST'), read('symphony/local-issues?workspace_id=demo', 1),
    read('sessions', 1), read('v1/workbench', 1, 'POST'),
  ]);
  // Opening a finished task also looks up its viewer. A slow read-only
  // viewer POST is a busy peer, never a candidate for an automatic retry.
  await Promise.all([
    read('mcp-apps/v1/job-result', 1, 'POST'),
    read('symphony/local-issues?receipt_session_id=with-viewer', 1),
  ]);
  // Preserve early recovery when only this one channel is silent.
  await read('sessions/isolated', 2);
});

test('partial detail bodies recover before display only, without joining attempts', async t => {
  const { PassThrough } = require('node:stream');
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'studio-body-'));
  t.after(() => fs.rm(root, {recursive:true,force:true}));
  const calls = new Map();
  let valid = true;
  const page = await createPage({ root, owner:'http://127.0.0.1:9345', assets:root,
    station:'https://10.20.30.40:18663', binding:'mine', authorize:async () => 'current', valid:()=>valid });
  t.after(()=>page.close());
  t.mock.method(require('node:https'), 'request', ({ path, method }) => {
    const key = path.split('/').at(-1);
    const attempt = (calls.get(key) || 0) + 1;
    calls.set(key, attempt);
    const request = new PassThrough();
    request.setTimeout = () => {};
    request.resume();
    request.once('finish', () => {
      const doc = new PassThrough();
      doc.statusCode = 200;
      doc.headers = {'content-type':'application/json'};
      if (key === 'denied' && attempt === 2) doc.statusCode = 403;
      request.emit('response', doc);
      if (key === 'large') {
        doc.write('a'.repeat(65536));
        setImmediate(()=>doc.end('tail'));
      } else if (key === 'retired') {
        valid = false;
        doc.end('private');
      } else if (attempt === 1 && method === 'GET') {
        doc.write('incomplete');
        if (key !== 'hang') setImmediate(() => doc.destroy(Object.assign(new Error('reset'), { code:'ECONNRESET' })));
      } else doc.end(key === 'denied' ? 'forbidden' : 'replacement');
    });
    return request;
  });
  const read = key => fetch(page.origin + '/api/sessions/' + key, {headers:{'X-TCode-Installed-Page':page.gate}});
  await Promise.all(['hang', 'reset', 'denied'].map(async key => {
    const response = await read(key);
    assert.equal(response.status, key === 'denied' ? 403 : 200);
    assert.equal(await response.text(), key === 'denied' ? 'forbidden' : 'replacement');
    assert.equal(calls.get(key), 2);
  }));
  assert.equal(await (await read('large')).text(), 'a'.repeat(65536) + 'tail');
  assert.equal(calls.get('large'), 1);
  const denied = await read('retired');
  assert.equal(denied.status,401);
  assert.doesNotMatch(await denied.text(), /private/);
  assert.equal(calls.get('retired'),1);
});

test('late denial after rotation keeps the Web page, retries one read and no writes', async t => {
  const { PassThrough } = require('node:stream');
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'studio-rotation-'));
  t.after(() => fs.rm(root, {recursive:true,force:true}));
  const station = 'https://10.20.30.40:18663';
  await fs.writeFile(path.join(root,'site-trust.json'), JSON.stringify({
    version:1,sites:[{origin:station,purpose:'account',networks:['10.20.30.40/32'],ca:require('node:tls').rootCertificates[0]}]
  }), {mode:0o600});
  let live = true, key = 0, change = true;
  const requests = [];
  t.mock.method(require('node:https'), 'request', options => {
    requests.push([options.method, options.headers.Authorization, options.headers['X-TCode-Studio']]);
    const call = new PassThrough();
    call.setTimeout = () => {};
    call.resume();
    call.once('finish', () => {
      const reply = new PassThrough();
      reply.headers = {'content-type':'application/json'};
      reply.statusCode = change ? 401 : 200;
      if (change === 'rotate') { key++; change = false; }
      if (change === 'swap') live = false;
      call.emit('response', reply);
      reply.end('{}');
    });
    return call;
  });
  const page = await createPage({root, owner:'http://127.0.0.1:9345',assets:root,station,binding:'mine',
    authorize: async () => 'generation-' + key, valid: () => live});
  t.after(()=>page.close());
  const read = () => fetch(page.origin+'/api/workflow/status',{headers:{'X-TCode-Installed-Page':page.gate}});
  change = 'rotate';
  assert.equal((await read()).status, 200);
  assert.deepEqual(requests.map(a => a.slice(0,2)), [['GET','Bearer generation-0'],['GET','Bearer generation-1']]);
  assert.equal(requests[0][2], requests[1][2]);
  for (const method of ['POST','DELETE','PATCH']) {
    change = 'rotate';
    const response = await fetch(page.origin + '/api/sessions/sample', {
      method, headers:{'X-TCode-Installed-Page':page.gate, Origin:page.origin}, body:'{}'
    });
    assert.equal(response.status, 503);
    assert.equal(requests.filter(a => a[0]===method).length, 1);
  }
  change = 'denied';
  assert.equal((await read()).status, 401);
  assert.equal(requests.length, 6);
  change = 'swap';
  assert.notEqual((await read()).status, 200);
  assert.equal(requests.length, 7);
});
