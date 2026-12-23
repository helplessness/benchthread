const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const { createPage, pageRequest, routeAllowed } = require('../studio-page.cjs');

test('installed page has no external address or privileged route parameter', () => {
  for (const denied of ['https://example.test/api/models','/api/../auth','/api/files/%2e%2e/auth','/api/files/%2Fadmin',
    '/api//admin','/api/desktop/space','/api/auth/logout','/api/devices/approve','/api/v1/integrations','/api/config/web-models',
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

test('a local port alone grants no access, only packaged assets are delivered and release is final', async t => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(),'studio-local-'));
  t.after(()=>fs.rm(root,{recursive:true,force:true}));
  const owner = 'http://127.0.0.1:9345';
  await fs.writeFile(path.join(root,'index.html'),'<html><head></head></html>');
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
  assert.equal(await (await fetch(url+'assets/main.js',{headers})).text(),'installed');
  assert.equal((await fetch(url+'api/desktop/space',{headers})).status,403);
  assert.equal((await fetch(url,{headers:{...headers,Cookie:'foreign'}})).status,403);
  assert.equal((await fetch(url,{headers:{...headers,Origin:owner}})).status,403);
  live=false;
  assert.equal((await fetch(url,{headers})).status,403);
  page.close();
  await assert.rejects(fetch(url,{headers}));
});
