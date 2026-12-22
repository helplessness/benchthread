const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { createTestRun, createTestInstance, credentialStorage } = require('../test-instance.cjs');

test('isolated and mock-keychain runs never request system safeStorage', () => {
  const vault = {};
  let reads = 0, mock = false;
  const host = {
    app: { commandLine: { hasSwitch: k => mock && k === 'use-mock-keychain' } },
    get safeStorage() { reads++; return vault; },
  };
  assert.equal(credentialStorage(host, true).isEncryptionAvailable(), false);
  mock = true;
  assert.equal(credentialStorage(host, false).isEncryptionAvailable(), false);
  assert.equal(reads, 0);
  mock = false;
  assert.equal(credentialStorage(host, false), vault);
  assert.equal(reads, 1);
});

test('cleanup only removes fresh profiles in this run and leaves external profiles intact', t => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'tc-clean-test-'));
  t.after(() => fs.rmSync(temp, { recursive: true, force: true }));
  const external = createTestInstance(temp, {});
  const run = createTestRun(temp, { TCODE_DESKTOP_TEST_RUN_DIR: external.root });
  const first = createTestInstance(temp, run.env);
  const second = createTestInstance(temp, run.env);
  assert.equal(first.environment.TCODE_DESKTOP_TEST_RUN_DIR, undefined);
  fs.symlinkSync(external.root, path.join(first.root, 'linked'), 'junction');
  run.cleanup();
  run.cleanup();
  assert(!fs.existsSync(first.root));
  assert(!fs.existsSync(second.root));
  assert(fs.existsSync(path.join(external.root, 'test-instance.json')));
});

test('debug opt-in preserves the profile after cleanup', t => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'tc-keep-test-'));
  t.after(() => fs.rmSync(temp, { recursive: true, force: true }));
  const run = createTestRun(temp, { TCODE_DESKTOP_KEEP_TEST_DATA: '1' });
  const instance = createTestInstance(temp, run.env);
  run.cleanup();
  assert(fs.existsSync(path.join(instance.root, 'test-instance.json')));
});

test('test profiles have independent storage, credentials and no inherited service configuration', () => {
  const credentials = { email: 'test@example.com', password: 'test-only-strong-password', userId: 'test' };
  const first = createTestInstance(os.tmpdir(), { PATH: '/bin', HOME: '/real', TCODE_CONFIG_ROOT: '/real/config', TCODE_WORKSPACE_STATE_DB: '/real/db', TCODE_ENV_FILE: '/real/env', OPENAI_API_KEY: 'secret', TMCP_JOB_PROTOCOL_URL: 'http://real', HTTPS_PROXY: 'http://real' }, credentials);
  const second = createTestInstance(os.tmpdir(), {}, credentials);
  try {
    assert.notEqual(first.root, second.root);
    assert.equal(first.environment.TCODE_BOOTSTRAP_PASSWORD, undefined);
    assert.equal(first.environment.TCODE_BOOTSTRAP_USER_ID, undefined);
    assert.equal(first.environment.HOME, path.join(first.root, 'home'));
    assert.equal(first.environment.TCODE_DESKTOP_FIXTURE_DIR, path.join(first.root, 'fixture-config'));
    assert.equal(first.environment.TCODE_AUTH_REQUIRED, undefined);
    for (const key of ['TCODE_CONFIG_ROOT', 'TCODE_WORKSPACE_STATE_DB', 'TCODE_ENV_FILE', 'OPENAI_API_KEY', 'TMCP_JOB_PROTOCOL_URL', 'HTTPS_PROXY']) assert.equal(first.environment[key], undefined);
    assert.equal(fs.existsSync(path.join(first.root, 'test-login.json')), false);
    assert.equal(fs.statSync(path.join(first.root, 'test-instance.json')).mode & 0o777, 0o600);
  } finally {
    fs.rmSync(first.root, { recursive: true });
    fs.rmSync(second.root, { recursive: true });
  }
});

test('isolated desktops never import the login profile or bootstrap settings', t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'tc-logins-'));
  t.after(() => fs.rmSync(dir, {recursive:true, force:true}));
  const fixture = createTestInstance(dir, { TCODE_DESKTOP_TEST_LOGIN_CONFIG: '/no/read',
    TCODE_BOOTSTRAP_EMAIL: 'ignore', TCODE_BOOTSTRAP_PASSWORD: 'ignore', TCODE_AUTH_REQUIRED: '1' });
  assert.equal(Object.keys(fixture.environment).filter(k => /LOGIN|BOOTSTRAP|AUTH/.test(k)).length, 0);
  assert.equal(fs.existsSync(path.join(fixture.root, 'runtime')), false);
});
