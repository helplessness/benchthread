const fs = require('node:fs');
const path = require('node:path');

// A disposable profile still shares the OS login keychain. Never read it
// from a test, or persist real credentials with a mock browser key.
function credentialStorage(host, testing) {
  if (testing || host.app.commandLine.hasSwitch('use-mock-keychain')) {
    return Object.freeze({ isEncryptionAvailable: () => false });
  }
  return host.safeStorage;
}

// Only the launcher owns this directory. Never accept cleanup paths from a
// fixture, which may supply an existing profile for a restart test.
function createTestRun(temp, inherited) {
  const root = fs.mkdtempSync(path.join(temp, 'tc-run-'));
  const original = fs.lstatSync(root);
  return {
    env: { ...inherited, TCODE_DESKTOP_TEST_RUN_DIR: root },
    cleanup() {
      if (inherited.TCODE_DESKTOP_KEEP_TEST_DATA === '1') {
        console.log(`已保留独立测试目录：${root}`);
        return;
      }
      try {
        const current = fs.lstatSync(root, { throwIfNoEntry: false });
        if (!current) return;
        if (!current.isDirectory() || current.dev !== original.dev || current.ino !== original.ino) {
          throw new Error('目录已被替换');
        }
        fs.rmSync(root, { recursive: true, force: true, maxRetries: 3 });
      } catch (error) {
        console.warn(`未能清理独立测试目录 ${root}：${error.message}`);
      }
    },
  };
}

// A fresh profile, not a copy of the normal account or developer configuration.
function createTestInstance(temp, inherited) {
  const root = fs.mkdtempSync(path.join(inherited.TCODE_DESKTOP_TEST_RUN_DIR || temp, 'tcode-isolated-'));
  fs.chmodSync(root, 0o700);
  const environment = {};
  for (const key of ['PATH', 'HOME', 'TMPDIR', 'LANG', 'LC_ALL', 'USER', 'LOGNAME', 'SystemRoot', 'WINDIR']) {
    if (inherited[key] !== undefined) environment[key] = inherited[key];
  }
  // Libraries using home/XDG defaults must not read or write the real profile.
  const home = path.join(root, 'home');
  fs.mkdirSync(home, { mode: 0o700 });
  fs.writeFileSync(path.join(root, 'test-instance.json'), JSON.stringify({ isolated: true, createdAt: new Date().toISOString() }), { mode: 0o600 });
  Object.assign(environment, {
    HOME: home, XDG_CONFIG_HOME: path.join(home, '.config'), XDG_CACHE_HOME: path.join(home, '.cache'),
    TCODE_DESKTOP_TEST_INSTANCE: '1', TCODE_DESKTOP_FIXTURE_DIR: path.join(root, 'fixture-config'),
  });
  return { root, environment };
}

// Consult this renderer and its current Gate. Do not guess an identity from
// a path or scan an installation for account names.
async function testWorkspace(profile, workspace, contents) {
  const root = fs.realpathSync(profile);
  if (JSON.parse(fs.readFileSync(path.join(root, 'test-instance.json'), 'utf8')).isolated !== true ||
      !workspace || path.basename(workspace) !== workspace || ['.', '..'].includes(workspace))
    throw new Error('Expected a disposable desktop workspace');
  const user = await contents.executeJavaScript("fetch('/api/auth/me').then(r=>r.json()).then(v=>v.user)");
  if (!user?.desktop_default || user.tenant_id !== 'local' || !/^local-[0-9a-f]{32}$/.test(user.user_id))
    throw new Error('Fixture owner unavailable');
  const dir = path.join(root, 'runtime', 'workdirs', user.tenant_id, user.user_id, workspace);
  if (fs.realpathSync(dir) !== dir) throw new Error('Fixture workspace not canonical');
  return dir;
}

module.exports = { credentialStorage, createTestRun, createTestInstance, testWorkspace };
