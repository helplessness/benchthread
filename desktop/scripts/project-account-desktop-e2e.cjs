// Run using node desktop/scripts/p1a-restart.cjs. Real Electron, fresh roots,
// locally stored workspaces. No account, provider, or cloud is required.
const { app, dialog } = require('./test-electron.cjs');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { createHash, randomUUID } = require('node:crypto');
const { setTimeout: delay } = require('node:timers/promises');
const { P1A_PROFILE: root, P1A_PHASE: phase } = process.env;
const digest = bytes => createHash('sha256').update(bytes).digest('hex');
assert.ok(process.argv.includes('--test-instance') && root && path.dirname(root) === process.env.HOME);
assert.ok(path.basename(root).startsWith('tcode-isolated-') && path.basename(process.env.HOME).startsWith('p1a-cold-'));
assert.ok(JSON.parse(fs.readFileSync(path.join(root, 'test-instance.json'))).isolated);
const environment = JSON.parse(fs.readFileSync(path.join(root, 'instance.json')));
require('../test-instance.cjs').createTestInstance = () => ({ root, environment });
const launcher = require('../backend.cjs');
const start = launcher.startBackend;
let service, prior, running = false;
launcher.startBackend = options => {
  prior = service;
  service = start(options);
  return service;
};
app.commandLine.appendSwitch('host-resolver-rules', 'MAP * ~NOTFOUND, EXCLUDE 127.0.0.1');
app.commandLine.appendSwitch('disable-background-networking');
let picker;
dialog.showOpenDialog = async () => ({ canceled: false, filePaths: [picker] });
dialog.showMessageBox = async () => ({ response: 1 });
const fail = error => {
  console.error('P1-A desktop failed', error.stack?.slice(-860) || error.message);
  process.exitCode = 1;
  app.once('will-quit', () => app.exit(1));
  app.quit();
};
const timer = setTimeout(() => fail(Error('timeout')), 105000);
app.on('browser-window-created', (_, window) => {
  const web = window.webContents;
  let messages = 0, uploads = 0;
  web.session.webRequest.onBeforeRequest((request, done) => {
    const url = new URL(request.url);
    if (url.pathname === '/ws/chat') messages++;
    if (url.pathname === '/api/files/upload') uploads++;
    done({ cancel: /^(https?|wss?):$/.test(url.protocol) && url.hostname !== '127.0.0.1' });
  });
  web.on('did-finish-load', async () => {
    if (running || !/^http:\/\/127\.0\.0\.1:\d+\/desktop\.html$/.test(web.getURL())) return;
    running = true;
    const step = prior ? 'backend-only' : phase;
    const js = text => web.executeJavaScript(text);
    const invoke = (method, ...args) => js('window.tcodeDesktop[' + JSON.stringify(method) + '](...' + JSON.stringify(args) + ')');
    const call = (url, data) => js('(' + (async (target, body) => {
      const options = {};
      if (typeof body === 'string') {
        options.method = 'POST';
        options.body = new FormData();
        options.body.append('file', new File([body], 'same.txt'));
      } else if (body) {
        options.method = 'POST';
        options.headers = { 'Content-Type': 'application/json' };
        options.body = JSON.stringify(body);
      }
      const r = await fetch(target, options);
      if (!r.ok) throw Error('HTTP ' + r.status + ' ' + target);
      return r.json();
    }).toString() + ')(' + JSON.stringify(url) + ',' + JSON.stringify(data) + ')');
    async function until(code) {
      for (let i = 0; i < 220; i++) { if (await js(code)) return; await delay(80); }
      throw Error('UI timeout ' + code + ' ' + (await js('document.body.innerText')).slice(-350));
    }
    try {
      const location = new URL(web.getURL());
      const { user } = await call('/api/auth/me');
      assert.ok(user.desktop_default && !user.email);
      await until('document.body.innerText.includes("新建任务")');
      assert.equal(await js('!!document.querySelector("input[type=password]")'), false);
      if (prior) {
        const old = await fetch(location.origin + '/api/auth/me', { headers: { Cookie: 'tcode_desktop_gate=' + prior.token } });
        assert.equal(old.status, 403);
      }
      if (['seed', 'other'].includes(step)) {
        await call('/api/workdirs', { name: 'demo' });
        await call('/api/sessions/bootstrap', { session_id: 'same', agent_name: 'build', workdir_name: 'demo' });
      }
      const drafts = (data = {}) => call('/api/desktop/drafts', { workspace_id: 'demo', session_id: 'same', ...data });
      const health = await call('/api/health');
      const report = { step, main: process.pid, backend: service.child.pid, epoch: health.maintenance.dispatch_epoch,
        owner: digest(user.user_id), gate: digest(service.token).slice(0, 12), port: Number(location.port) };
      if (step === 'other') {
        const doc = await drafts();
        assert.equal(doc.text, '');
        assert.deepEqual(doc.drafts, []);
        await assert.rejects(call('/api/files/content?workspace_id=demo&path=upload/same.txt'), /HTTP 404/);
        console.log('P1A ' + JSON.stringify({ ...report, drafts: 0 }));
        clearTimeout(timer);
        return app.quit();
      }
      const marker = 'attachment-private';
      if (step === 'seed') {
        await call('/api/files/upload?workspace_id=demo', marker);
        const dirs = ['primary', 'reports'].map(name => {
          const dir = path.join(root, name);
          fs.mkdirSync(dir);
          fs.writeFileSync(path.join(dir, 'same.txt'), name);
          return fs.realpathSync(dir);
        });
        picker = dirs[0];
        const { name } = await invoke('openProject');
        picker = dirs[1];
        await invoke('addProjectFolder', name);
        const folders = () => invoke('projectFolders', name);
        const change = async (id, action) => invoke('projectFolders', name, { id, action, revision: (await folders()).revision });
        const ref = (await folders()).roots.find(r => r.name === 'reports').id;
        await change(ref, 'default');
        await change('primary', 'ro');
        for (const [i, id] of [[0, 'primary'], [1, ref]]) {
          picker = path.join(dirs[i], 'same.txt');
          assert.equal(await invoke('projectInput', name), '@roots/' + id + '/same.txt');
        }
        assert.equal((await folders()).default_id, ref);
        await change('primary', 'remove');
        assert.deepEqual((await folders()).roots.map(r => r.id), [ref]);
        for (const text of ['one', 'two']) {
          const { draft_id, context, generation } = await drafts({ session_id: '' });
          await drafts({ session_id: '', action: 'save', draft_id, context, generation, text, operation_id: randomUUID() });
        }
        // Bring the new session into the normal sidebar after bootstrap.
        await web.loadURL(location.href);
      }
      const selector = 'document.querySelector("[data-session-id=same]")';
      await until('!!' + selector);
      await js(selector + '.click()');
      const input = 'document.querySelector("[data-composer] textarea[aria-label=消息输入]")';
      await until('!!document.querySelector("[data-local-drafts]") && !!' + input);
      if (step === 'seed') {
        await js('(' + (function (field) {
          field.value = '本机离线文字';
          field.dispatchEvent(new Event('input', { bubbles: true }));
        }).toString() + ')(' + input + ')');
      }
      await until(input + '.value==="本机离线文字" && document.querySelector("[data-draft-status]").innerText==="已保存到本机"');
      const doc = await drafts();
      assert.equal(doc.text, '本机离线文字');
      assert.equal(doc.drafts.length, 2);
      assert.equal(doc.pending.length, 0);
      const texts = await Promise.all(doc.drafts.map(async draft_id => (await drafts({ session_id: '', draft_id })).text));
      assert.deepEqual(texts.sort(), ['one', 'two']);
      const file = await call('/api/files/content?workspace_id=demo&path=upload/same.txt');
      assert.equal(file.sha256, digest(marker));
      assert.equal(await js('Object.values(localStorage).some(value => value.includes("本机离线文字"))'), false);
      const entry = await js('Array.from(document.querySelectorAll(\'script[src],link[rel="stylesheet"],link[rel="modulepreload"]\'), tag => new URL(tag.src || tag.href).pathname)');
      const requested = await js('performance.getEntriesByType("resource").map(r => new URL(r.name).pathname)');
      assert.ok(entry.length > 2 && entry.every(name => requested.includes(name)));
      const resources = requested.filter(url => entry.includes(url)
        || /^\/assets\/(MessageInput-.*\.js|[^/]+\.css)$/.test(url));
      const fromSource = fs.existsSync(path.resolve(__dirname, '../../web/dist/index.html'));
      const dir = path.resolve(__dirname, fromSource ? '../../web/dist' : '../../tcode_agent/server/static');
      const source = fromSource ? 'web/dist' : 'server/static';
      if (process.env.P1A_RESOURCE_DIR) assert.equal(dir, path.resolve(process.env.P1A_RESOURCE_DIR));
      const assets = {};
      for (const url of ['/desktop.html', ...new Set(resources)]) {
        const file = await fetch(location.origin + url, { headers: { Cookie: 'tcode_desktop_gate=' + service.token } });
        assert.equal(file.status, 200);
        assets[url] = digest(Buffer.from(await file.arrayBuffer()));
        assert.equal(assets[url], digest(fs.readFileSync(path.join(dir, url))));
      }
      assert.ok(resources.some(p => p.includes('desktop-') && p.endsWith('.js')));
      assert.ok(resources.some(p => p.includes('MessageInput-')));
      assert.ok(resources.some(p => p.endsWith('.css')));
      assert.equal(messages, 0);
      assert.equal(uploads, phase === 'seed' ? 1 : 0);
      fs.writeFileSync(path.join(root, step + '.png'), (await web.capturePage()).toPNG());
      console.log('P1A ' + JSON.stringify({ ...report, drafts: 3, texts: [doc.text, ...texts].map(digest),
        revision: doc.revision, attachment: file.sha256, source, assets, messages, uploads, oldGateDenied: !!prior }));
      if (step === 'seed') {
        running = false;
        // An external, orderly process stop exercises the real onExit recovery path.
        assert.ok(service.child.kill('SIGTERM'));
        return;
      }
      if (step === 'changed-port') {
        await web.session.clearCache();
        await web.session.clearStorageData();
      }
      clearTimeout(timer);
      app.quit();
    } catch (error) { fail(error); }
  });
});
require('../main.cjs');
