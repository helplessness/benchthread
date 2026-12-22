// Run in Node. Close the entire Electron process, then reuse only this test's profile.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const { spawnSync } = require('node:child_process');
const { createTestInstance } = require('../test-instance.cjs');

const home = fs.mkdtempSync(path.join(os.tmpdir(), 'p0-cold-'));
function createProfile() {
  const instance = createTestInstance(home, {
    HOME: home, TMPDIR: home, PATH: process.env.PATH, LANG: process.env.LANG,
  });
  fs.writeFileSync(path.join(instance.root, 'restart.json'), JSON.stringify(instance.environment),
    { mode: 0o600, flag: 'wx' });
  return instance.root;
}
function launch(phase, profile) {
  const r = spawnSync(process.execPath, [path.join(__dirname, 'launch-test.cjs'),
    '--fixture', 'p0-workspaces.cjs', '--test-instance'], {
    env: { PATH: process.env.PATH, HOME: home, TMPDIR: home, LANG: process.env.LANG,
      TCODE_DESKTOP_PYTHON: process.env.TCODE_DESKTOP_PYTHON, TCODE_DESKTOP_SHOW_TEST_UI: '0',
      P0_DESKTOP_READS: '1', P0_RESTART_PROFILE: profile, P0_RESTART_PHASE: phase },
    encoding: 'utf8', timeout: 185000,
  });
  if (r.error) throw r.error;
  assert.equal(r.status, 0, r.stderr.slice(-650));
  const line = r.stdout.split('\n').find(s => s.startsWith('P0_RESTART '));
  assert.ok(line);
  console.log(line);
  const result = JSON.parse(line.slice('P0_RESTART '.length));
  assert.equal(result.phase, phase);
  assert.ok(result.backend > 0);
  assert.throws(() => process.kill(result.backend, 0), { code: 'ESRCH' });
  return result;
}

try {
  const same = createProfile();
  const seed = launch('seed', same);
  const next = launch('resume', same);
  assert.notEqual(seed.main, next.main);
  assert.notEqual(seed.backend, next.backend);
  assert.deepEqual(next.hashes, seed.hashes);
  assert.equal(seed.identity, next.identity);
  assert.equal(next.epoch, seed.epoch + 1);
  const other = launch('other', createProfile());
  assert.notEqual(other.identity, seed.identity);
  assert.equal(other.epoch, 1);
  assert.equal(other.foreignRecords, 0);
  console.log('P0 profile restart, identity, workspaces, negative control passed');
} finally {
  fs.rmSync(home, { recursive: true, force: true });
}
