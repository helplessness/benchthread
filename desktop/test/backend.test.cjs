const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { desktopAssets, backendEnvironment, startBackend, validateReady, isLocalNavigation, isExternalLink } = require('../backend.cjs');

test('job viewer opt-out reaches the desktop without enabling general MCP Apps', () => {
  assert.equal(backendEnvironment({TCODE_MCP_APPS_ENABLED: '0'}).TCODE_MCP_APPS_ENABLED, '0');
  assert.equal(backendEnvironment({TCODE_MCP_APPS_ENABLED: '1'}).TCODE_MCP_APPS_ENABLED, undefined);
});

test('one desktop build survives replacing local lazy imports and only owns its temporary copy', t => {
  const project = fs.mkdtempSync(path.join(os.tmpdir(), 'bt-web-test-'));
  t.after(() => fs.rmSync(project, { recursive: true, force: true }));
  const web = path.join(project, 'web', 'dist');
  for (const folder of ['assets', 'vendor']) fs.mkdirSync(path.join(web, folder), {recursive:true});
  for (const file of ['desktop.html', 'index.html', 'molstar.html', 'phone.html', 'assets/old.js', 'vendor/lib.js'])
    fs.writeFileSync(path.join(web, file), 'old');
  const build = desktopAssets(project, project, false);
  assert.notEqual(build.directory, web);
  fs.unlinkSync(path.join(web, 'assets/old.js'));
  fs.writeFileSync(path.join(web, 'index.html'), 'next');
  fs.writeFileSync(path.join(web, 'phone.html'), 'next');
  assert.equal(fs.readFileSync(path.join(build.directory, 'phone.html'), 'utf8'), 'old');
  assert.equal(fs.readFileSync(path.join(build.directory, 'assets/old.js'), 'utf8'), 'old');
  assert.equal(fs.readFileSync(path.join(build.directory, 'index.html'), 'utf8'), 'old');
  build.clean();
  assert.ok(!fs.existsSync(build.directory));
  assert.equal(fs.readFileSync(path.join(web, 'index.html'), 'utf8'), 'next');
  assert.equal(backendEnvironment({TCODE_DESKTOP_UI_ROOT: '/other'}).TCODE_DESKTOP_UI_ROOT, undefined);
  assert.equal(desktopAssets(project, project, true).clean, undefined);
  if (process.platform !== 'win32') {
    fs.symlinkSync(path.join(web,'desktop.html'), path.join(web,'assets/fake.js'));
    assert.throws(() => desktopAssets(project, project, false), /异常文件/);
    assert.deepEqual(fs.readdirSync(project), ['web']);
  }
});

test('desktop forwards explicit research pack switches without opting in or passing secrets', () => {
  const flags = {TCODE_RESEARCH_PACK_ENABLED: '1', TCODE_RESEARCH_PACK_IMPORT_ENABLED: '0'};
  assert.deepEqual(backendEnvironment({...flags, TCODE_RESEARCH_PACK_SECRET: 'private'}), flags);
  assert.deepEqual(backendEnvironment({}), {});
});

test('desktop passes the same compaction switches and limits without forwarding arbitrary variables', () => {
  const vars = {
    TCODE_CONTEXT_COMPACTION_ENABLED: 'false', TCODE_COMPACTION_AUTO: 'false',
    TCODE_COMPACTION_MODEL_CONTEXT_LIMIT: '24000', TCODE_COMPACTION_BUFFER_TOKENS: '1200',
    TCODE_COMPACTION_RECENT_KEEP_MESSAGES: '4', TCODE_OPENAI_MAX_INPUT_CHARS: '140000',
    TCODE_OUTCOME_GUARD: '1', TCODE_OUTCOME_INTENT_PLANNER_ENABLED: '1',
    TCODE_OUTCOME_PLANNER_TIMEOUT_SECONDS: '20', TCODE_OUTCOME_VALIDATOR_TIMEOUT_SECONDS: '180',
    TCODE_DETERMINISTIC_VERIFIER_ENABLED: '1', TCODE_EXPOSE_OUTCOME_VALIDATION: '1',
  };
  const env = backendEnvironment({...vars, TCODE_COMPACTION_UNRECOGNIZED: 'private', TCODE_OUTCOME_PRIVATE: 'private'});
  for (const [key, value] of Object.entries(vars)) assert.equal(env[key], value);
  assert.equal(env.TCODE_COMPACTION_UNRECOGNIZED, undefined);
  assert.equal(env.TCODE_OUTCOME_PRIVATE, undefined);
});

test('readiness only accepts a valid loopback port and current protocol', () => {
  assert.equal(validateReady({ type: 'ready', protocol: 1, port: 49152 }), 'http://127.0.0.1:49152');
  for (const port of [0, 65536, '8080', 1.5]) {
    assert.throws(() => validateReady({ type: 'ready', protocol: 1, port }));
  }
  assert.throws(() => validateReady({ type: 'ready', protocol: 2, port: 8080 }));
});

test('untrusted navigation cannot inherit desktop privileges', () => {
  const origin = 'http://127.0.0.1:49152';
  assert.equal(isLocalNavigation(`${origin}/?page=wiki`, origin), true);
  for (const url of ['http://127.0.0.1:1234', 'http://127.0.0.1.evil.test:49152', 'file:///etc/passwd', 'javascript:alert(1)']) {
    assert.equal(isLocalNavigation(url, origin), false);
  }
  assert.equal(isExternalLink('https://example.com/paper'), true);
  assert.equal(isExternalLink('mailto:research@example.com'), true);
  assert.equal(isExternalLink('file:///etc/passwd'), false);
  assert.equal(isExternalLink('javascript:alert(1)'), false);
});

test('backend readiness and shutdown work with a real owned process', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-desktop-test-'));
  fs.mkdirSync(path.join(root, 'desktop'));
  fs.writeFileSync(path.join(root, 'desktop/backend.sh'), '#!/bin/bash\ntrap "exit 0" TERM\necho \'{"type":"identity","protocol":2,"instance":"12345678123456781234567812345678","background":true,"root":"\'"$(pwd -P)"\'"}\' >&3\nread -r payload\nprintf \'{"type":"ready","protocol":1,"port":54321}\\n\' >&3\nsleep 60 &\nwait\n');
  const backend = startBackend({ projectRoot: root, runtimeRoot: root, logPath: path.join(root, 'backend.log'), python: '/unused' });
  try {
    assert.equal(await backend.ready, 'http://127.0.0.1:54321');
    assert.equal(backend.logOpened, true);
    const pid = backend.child.pid;
    await backend.stop();
    await backend.stop();
    assert.throws(() => process.kill(pid, 0), { code: 'ESRCH' });
  } finally {
    await backend.stop();
    fs.rmSync(root, { recursive: true });
  }
});

test('forced shutdown resolves only after the owned process exits', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-stop-'));
  fs.mkdirSync(path.join(root, 'desktop'));
  fs.writeFileSync(path.join(root, 'desktop/backend.sh'), `#!/bin/bash
trap '' TERM
printf '{"type":"identity","protocol":2,"instance":"12345678123456781234567812345678","background":true,"root":"%s"}\\n' "$(pwd -P)" >&3
read -r payload
printf '{"type":"ready","protocol":1,"port":54321}\\n' >&3
exec sleep 60
`);
  const backend = startBackend({ projectRoot: root, runtimeRoot: root, logPath: path.join(root, 'backend.log'), python: '/unused' });
  try {
    await backend.ready;
    t.mock.timers.enable({ apis: ['setTimeout'] });
    const first = backend.stop();
    assert.equal(backend.stop(), first);
    t.mock.timers.tick(10000);
    await first;
    assert.equal(backend.child.signalCode, 'SIGKILL');
    assert.throws(() => process.kill(backend.child.pid, 0), { code: 'ESRCH' });
  } finally {
    t.mock.timers.reset();
    await backend.stop();
    fs.rmSync(root, { recursive: true });
  }
});

test('a backend that exits before ready fails promptly', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-desktop-test-'));
  fs.mkdirSync(path.join(root, 'desktop'));
  fs.writeFileSync(path.join(root, 'desktop/backend.sh'), '#!/bin/bash\nexit 7\n');
  fs.writeFileSync(path.join(root, 'backend.log'), 'previous launch');
  const backend = startBackend({ projectRoot: root, runtimeRoot: root, logPath: path.join(root, 'backend.log'), python: '/unused' });
  try {
    await assert.rejects(backend.ready, error => {
      assert.match(error.message, /7/);
      assert.doesNotMatch(error.message, /查看启动日志/);
      return true;
    });
    assert.equal(backend.logOpened, false);
    assert.equal(fs.readFileSync(path.join(root, 'backend.log'), 'utf8'), 'previous launch');
  } finally {
    await backend.stop();
    fs.rmSync(root, { recursive: true });
  }
});

test('a refused data root explains what to preserve before opening any log', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-occupied-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const logPath = path.join(root, 'backend.log');
  const backendExecutable = path.join(root, 'backend');
  fs.writeFileSync(backendExecutable,
    `#!/bin/bash\necho '{"type":"blocked","reason":"desktop_empty_root_required"}' >&3\nexit 1\n`,
    { mode: 0o700 });
  const backend = startBackend({ projectRoot: root, runtimeRoot: root, logPath, backendExecutable });
  try {
    await assert.rejects(backend.ready, /本机目录已有数据.*保留原目录.*空目录/);
    assert.equal(backend.logOpened, false);
    assert.equal(fs.existsSync(logPath), false);
  } finally {
    await backend.stop();
  }
});

test('packaged backend executable starts without bash or Python', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-packaged-backend-test-'));
  const executable = path.join(root, 'backend');
  fs.writeFileSync(executable, '#!/bin/bash\necho \'{"type":"identity","protocol":2,"instance":"12345678123456781234567812345678","background":true,"root":"\'"$(pwd -P)"\'"}\' >&3\nread -r payload\nprintf \'{"type":"ready","protocol":1,"port":54322}\\n\' >&3\nsleep 60 &\nwait\n', { mode: 0o755 });
  const backend = startBackend({
    projectRoot: '/path/that/does/not/exist',
    runtimeRoot: root,
    logPath: path.join(root, 'backend.log'),
    python: '/missing/python',
    backendExecutable: executable,
  });
  assert.equal(await backend.ready, 'http://127.0.0.1:54322');
  await backend.stop();
});


test('only the isolated desktop can supply a loopback job registry', () => {
  const { backendEnvironment } = require('../backend.cjs');
  const registry = { TMCP_JOB_PROTOCOL_API_BASE: 'http://127.0.0.1:43210', TMCP_JOB_PROTOCOL_API_TOKEN: 'fixture' };
  const isolated = { TCODE_DESKTOP_TEST_INSTANCE: '1' };
  assert.deepEqual(backendEnvironment(registry), {});
  assert.deepEqual(backendEnvironment({ ...isolated, ...registry }), { ...isolated, ...registry });
  assert.deepEqual(backendEnvironment({ ...isolated, ...registry, TMCP_JOB_PROTOCOL_API_BASE: 'https://other.invalid' }), isolated);
});

test('scheduling switches are confined to the isolated desktop fixture', () => {
  const { backendEnvironment } = require('../backend.cjs');
  const flags = {
    TCODE_USE_SWARMS: '0', TCODE_HARNESS_ALLOWED_RUNTIME_IDS: 'opencode',
    TCODE_EXTERNAL_HARNESSES_ENABLED: '1', TCODE_AUTO_MEMORY_ENABLED: '0',
  };
  assert.deepEqual(backendEnvironment(flags), {});
  const isolated = { ...flags, TCODE_DESKTOP_TEST_INSTANCE: '1' };
  assert.deepEqual(backendEnvironment({ ...isolated, TCODE_OTHER_KEY: 'unsafe' }), isolated);
});
