// Run with node desktop/scripts/launch-test.cjs --fixture p0-workspaces.cjs --test-instance.
// A second site may be stopped independently while the renderer reads both local markers.
const { app } = require('electron');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const { setTimeout: delay } = require('node:timers/promises');

const run = process.env.TCODE_DESKTOP_TEST_RUN_DIR;
assert.ok(process.argv.includes('--test-instance') && run && path.basename(run).startsWith('tc-run-'));
const profile = process.env.P0_RESTART_PROFILE;
const phase = process.env.P0_RESTART_PHASE;
let backend;
if (profile) {
  assert.ok(['seed', 'resume', 'other'].includes(phase));
  assert.equal(path.dirname(profile), process.env.HOME);
  assert.ok(path.basename(profile).startsWith('tcode-isolated-'));
  const environment = JSON.parse(fs.readFileSync(path.join(profile, 'restart.json'), 'utf8'));
  require('../test-instance.cjs').createTestInstance = () => ({ root: profile, environment });
  const api = require('../backend.cjs');
  const start = api.startBackend;
  api.startBackend = args => {
    const instance = start(args);
    backend = instance.child.pid;
    return instance;
  };
}
const rounds = Number(process.env.P0_DESKTOP_READS || 2);
assert.ok(Number.isSafeInteger(rounds) && rounds > 0 && rounds <= 180);
const fail = error => {
  console.error('P0 desktop failed', error.message);
  process.exitCode = 1;
  app.once('will-quit', () => app.exit(1));
  app.quit();
};
const timeout = setTimeout(() => fail(new Error('timeout')), 90000 + rounds * 1500);
let running = false;
app.on('browser-window-created', (_, window) => {
  const web = window.webContents;
  web.on('did-finish-load', () => {
    if (running || !/^http:\/\/127\.0\.0\.1:\d+\/desktop\.html$/.test(web.getURL())) return;
    running = true;
    exercise(web).then(() => {
      clearTimeout(timeout);
      console.log(JSON.stringify({ p0_local_workspaces: 'passed', rounds }));
      app.quit();
    }, fail);
  });
});

async function exercise(web) {
  const call = (route, body) => web.executeJavaScript('(' + (async function (url, data) {
    const opts = {};
    if (data !== undefined) {
      opts.method = 'POST';
      if (typeof data === 'string') {
        opts.body = new FormData();
        opts.body.append('file', new File([data], 'marker.txt', { type: 'text/plain' }));
      } else {
        opts.headers = { 'Content-Type': 'application/json' };
        opts.body = JSON.stringify(data);
      }
    }
    const response = await fetch(url, opts);
    if (!response.ok) throw new Error(url.split('?')[0] + ' HTTP ' + response.status);
    return response.json();
  }).toString() + ')(' + JSON.stringify(route) + ',' + JSON.stringify(body) + ')');
  const { user } = await call('/api/auth/me');
  assert.ok(user.desktop_default && !user.email);
  const { maintenance } = await call('/api/health');
  const identity = crypto.createHash('sha256').update(JSON.stringify([user.tenant_id, user.user_id])).digest('hex');
  const report = { phase, main: process.pid, backend, identity, epoch: maintenance.dispatch_epoch };
  if (phase === 'other') {
    for (const target of ['/api/sessions/same-a?workspace_id=demo',
      '/api/files/content?workspace_id=demo&path=upload/marker.txt']) {
      await assert.rejects(call(target), /HTTP (400|403|404)/);
    }
    console.log('P0_RESTART ' + JSON.stringify({ ...report, foreignRecords: 0 }));
    return;
  }
  const names = ['demo', 'second'];
  const hashes = [];
  for (const [index, name] of names.entries()) {
    const marker = 'LOCAL-' + name + '-marker';
    if (phase !== 'resume') {
      await call('/api/workdirs', { name });
      await call('/api/sessions/bootstrap', { agent_name: 'build', workdir_name: name,
        session_id: index ? 'same-b' : 'same-a' });
      await call('/api/files/upload?workspace_id=' + name + '&relative_path=marker.txt', marker);
    }
    hashes.push(crypto.createHash('sha256').update(marker).digest('hex'));
  }
  assert.notEqual(hashes[0], hashes[1]);
  for (let n = 1; n <= rounds; ++n) {
    for (const [index, name] of names.entries()) {
      const read = await call('/api/files/content?workspace_id=' + name + '&path=upload/marker.txt');
      assert.equal(read.sha256, hashes[index]);
      const id = index ? 'same-b' : 'same-a';
      const session = await call('/api/sessions/' + id + '?workspace_id=' + name);
      assert.ok(JSON.stringify(session).includes(id));
    }
    console.log(JSON.stringify({ at: new Date().toISOString(), read: n, hashes }));
    if (n < rounds) await delay(1000);
  }
  if (profile) console.log('P0_RESTART ' + JSON.stringify({ ...report, hashes }));
}

require('../main.cjs');
