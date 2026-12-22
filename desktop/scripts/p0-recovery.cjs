// Opt-in native integration. Run from a macOS source checkout with Electron installed.
// node desktop/scripts/p0-recovery.cjs
const assert = require('node:assert/strict');
const { spawnSync } = require('node:child_process');
const { createHash } = require('node:crypto');
const { once } = require('node:events');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { startBackend } = require('../backend.cjs');
const { createRecoveryController } = require('../recovery.cjs');

const projectRoot = path.resolve(__dirname, '../..');
const python = process.env.TCODE_DESKTOP_PYTHON || path.join(projectRoot, '.desktop-venv/bin/python');

function inventory(root) {
  const hash = createHash('sha256');
  function visit(name) {
    const file = path.join(root, name);
    const stat = fs.lstatSync(file, { bigint: true });
    hash.update([name, stat.mode, stat.ino, stat.size, stat.mtimeNs].join('\0'));
    if (stat.isFile()) hash.update(fs.readFileSync(file));
    if (stat.isDirectory()) fs.readdirSync(file).sort().forEach(s => visit(path.join(name, s)));
  }
  visit('.');
  return hash.digest('hex');
}

async function exercise(home) {
  const runtimeRoot = path.join(home, 'app/runtime');
  const logPath = path.join(home, 'app/logs/backend.log');
  const environment = {
    HOME: home, TMPDIR: home, PATH: process.env.PATH, TCODE_DESKTOP_RUNTIME: runtimeRoot,
    TCODE_DESKTOP_PYTHON: python, TCODE_DESKTOP_TEST_INSTANCE: '1', TCODE_DESKTOP_SHOW_TEST_UI: '0',
    TCODE_CONFIG_ROOT: path.join(runtimeRoot, 'config'), TCODE_DESKTOP_PAUSE_REMOTE_SERVICES: '1',
    TCODE_RESEARCH_ENABLED: 'false', PYTHONDONTWRITEBYTECODE: '1',
  };
  const options = { projectRoot, python, runtimeRoot, environment, logPath };
  const run = (cmd, args) => {
    const r = spawnSync(cmd, args, { cwd: projectRoot, env: environment, encoding: 'utf8', timeout: 60000 });
    if (r.error) throw r.error;
    assert.equal(r.signal, null);
    return r;
  };
  let reservations = 0;
  const onReserved = () => { reservations++; return {}; };
  let onExit;
  const backend = startBackend({ ...options, onReserved, onExit: () => onExit?.() });
  try {
    const url = await backend.ready;
    const health = () => fetch(url + '/api/health', {
      headers: { cookie: 'tcode_desktop_gate=' + backend.token }, signal: AbortSignal.timeout(2000),
    }).then(r => r.ok).catch(() => false);
    assert.equal(await health(), true);
    let controller, timer;
    let retries = 0;
    const recovery = new Promise((resolve, reject) => {
      timer = setTimeout(() => reject(new Error('recovery timeout')), 30000);
      controller = createRecoveryController({
        healthCheck: health,
        async restart() {
          retries++;
          const attempt = startBackend({ ...options, onReserved });
          try {
            await assert.rejects(attempt.ready);
            assert.equal(reservations, 1);
          } catch (err) { reject(err); }
          finally { await attempt.stop(); }
          resolve();
        },
      });
      onExit = () => controller.schedule('backend-exit');
    });
    try {
      const closed = once(backend.child, 'close');
      assert.equal(backend.child.kill('SIGKILL'), true);
      assert.equal((await closed)[1], 'SIGKILL');
      const before = inventory(path.join(home, 'app'));
      await recovery;
      assert.equal(await health(), false);
      assert.equal(retries, 1);
      assert.equal(inventory(path.join(home, 'app')), before);
      console.log(JSON.stringify({ killed: 'SIGKILL', healthy_before: true, retries, reservations,
        rejected_before_log_and_credentials: true, tree_sha256: before }));
    } finally { clearTimeout(timer); controller.cancel(); }
  } finally { await backend.stop(); }

  const frozen = run(python, ['-B', '-m', 'tcode_agent.maintenance', 'freeze',
    '--entry', 'desktop', '--workdir', runtimeRoot]);
  assert.equal(frozen.status, 0, frozen.stderr);
  const manifest = JSON.parse(frozen.stdout);
  const before = inventory(path.join(home, 'app'));
  for (const valid of [true, false]) {
    const r = run(process.execPath, ['desktop/scripts/launch-test.cjs', '--smoke-test',
      '--user-data-dir=' + path.join(home, 'ui'), '--maintenance-read-only',
      '--snapshot', valid ? manifest.snapshot : '0'.repeat(64)]);
    if (valid) {
      assert.equal(r.status, 0, r.stderr);
      const check = JSON.parse(r.stdout.trim().split('\n').at(-1));
      assert.equal(check.mode, 'R0');
      assert.equal(check.snapshot, manifest.snapshot);
      assert.equal(check.admission, 'closed');
      assert.deepEqual(check.issues, []);
      console.log(JSON.stringify({ electron: 'R0', disabled: check.disabled, sqlite: check.sqlite }));
    } else {
      assert.notEqual(r.status, 0);
      assert.match(r.stderr, /Blocked|snapshot_mismatch/);
    }
    assert.doesNotMatch(r.stdout, /TCODE_DESKTOP_READY/);
    assert.equal(inventory(path.join(home, 'app')), before);
    console.log(JSON.stringify({ correct_snapshot: valid, exit: r.status, tree_sha256: before }));
  }
}

const home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'p0-recovery-')));
exercise(home).catch(e => { console.error(e); process.exitCode = 1; })
  .finally(() => fs.rmSync(home, { recursive: true, force: true }));
