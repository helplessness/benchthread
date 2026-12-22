// Full process exits with a reused isolated root. Never run against userData.
const assert = require('node:assert/strict');
const { execFile } = require('node:child_process');
const fs = require('node:fs');
const net = require('node:net');
const os = require('node:os');
const path = require('node:path');
const { promisify } = require('node:util');
const { createTestInstance } = require('../test-instance.cjs');

const home = fs.mkdtempSync(path.join(os.tmpdir(), 'p1a-cold-'));
const env = { HOME: home, TMPDIR: home, PATH: process.env.PATH, LANG: process.env.LANG };
function profile(known) {
  const instance = createTestInstance(home, env);
  fs.writeFileSync(path.join(instance.root, 'instance.json'), JSON.stringify(known || instance.environment), { flag: 'wx' });
  return instance.root;
}

async function launch(phase, root) {
  const result = await promisify(execFile)(process.execPath,
    [path.join(__dirname, 'launch-test.cjs'), '--fixture', 'project-account-desktop-e2e.cjs', '--test-instance'], {
      env: { ...env, TCODE_DESKTOP_PYTHON: process.env.TCODE_DESKTOP_PYTHON, TCODE_DESKTOP_SHOW_TEST_UI: '0',
        P1A_PROFILE: root, P1A_PHASE: phase, P1A_RESOURCE_DIR: process.env.P1A_RESOURCE_DIR }, timeout: 130000,
    });
  const lines = result.stdout.split('\n').filter(line => line.startsWith('P1A '));
  assert.equal(lines.length, phase === 'seed' ? 2 : 1, result.stderr.slice(-600));
  const rows = lines.map(line => JSON.parse(line.slice(4)));
  for (const row of rows) {
    console.log(JSON.stringify(row));
    assert.throws(() => process.kill(row.backend, 0), { code: 'ESRCH' });
  }
  return rows;
}

async function main() {
  const root = profile();
  const [seed, warm] = await launch('seed', root);
  const [same] = await launch('same-port', root);
  assert.equal(seed.main, warm.main);
  assert.notEqual(same.main, warm.main);
  assert.equal(seed.port, warm.port);
  assert.equal(seed.port, same.port);
  const block = net.createServer(socket => socket.destroy());
  await new Promise((resolve, reject) => block.once('error', reject).listen(seed.port, '127.0.0.1', resolve));
  let moved;
  try { [moved] = await launch('changed-port', root); }
  finally { block.close(); }
  assert.notEqual(moved.port, seed.port);
  const [again] = await launch('fresh-cache', root);
  assert.equal(moved.port, again.port);
  const launches = [seed, warm, same, moved, again];
  assert.deepEqual(launches.map(x => x.epoch), [1, 2, 3, 4, 5]);
  assert.equal(new Set(launches.map(x => x.gate)).size, 5);
  assert.equal(new Set(launches.map(x => x.backend)).size, 5);
  for (const item of launches) {
    for (const property of ['owner', 'attachment', 'texts', 'assets']) assert.deepEqual(item[property], seed[property]);
  }
  // The offline CLI moves a stopped fixture to a new app profile. No old
  // Chromium storage is available there. OS home and identity remain the same.
  const configured = JSON.parse(fs.readFileSync(path.join(root, 'instance.json')));
  const destination = profile(configured);
  const { stdout } = await promisify(execFile)(process.env.TCODE_DESKTOP_PYTHON, [
    '-B', '-m', 'tcode_agent.maintenance', 'move-desktop', '--entry', 'desktop',
    '--workdir', path.join(root, 'runtime'), '--destination', path.join(destination, 'runtime'),
    '--reviewer', 'isolated-test-only',
  ], { env: configured, cwd: path.resolve(__dirname, '../..'), timeout: 60000 });
  const result = JSON.parse(stdout);
  assert.equal(result.admission, 'normal');
  console.log('MOVE ' + JSON.stringify({ counts: result.counts, admission: result.admission }));
  const [reopened] = await launch('approved-move', destination);
  assert.ok(reopened.epoch > again.epoch);
  for (const property of ['owner', 'attachment', 'texts', 'assets']) assert.deepEqual(reopened[property], seed[property]);
  const [other] = await launch('other', profile());
  assert.notEqual(other.owner, seed.owner);
  assert.equal(other.drafts, 0);
  console.log('PASS private workspace, backend-only restart, full restart, occupied prior port, empty cache, approved move, independent root');
}

main().catch(error => {
  console.error(error.stderr?.slice(-1600) || error);
  process.exitCode = 1;
}).finally(() => {
  if (process.env.TCODE_DESKTOP_KEEP_TEST_DATA === '1') console.log('EVIDENCE ' + home);
  else fs.rmSync(home, { recursive: true, force: true });
});
