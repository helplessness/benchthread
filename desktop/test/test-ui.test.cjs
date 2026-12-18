const { test } = require('node:test');
const assert = require('node:assert/strict');
const { spawnSync } = require('node:child_process');
const { EventEmitter } = require('node:events');
const { configureTestUI, showTestUI, fixtureArgs } = require('../test-ui.cjs');
const { DesktopBrowser } = require('../browser.cjs');
const { openServicePreview } = require('../service-preview.cjs');

function electron() {
  const policies = [];
  return { app: { setActivationPolicy: value => policies.push(value) }, policies, dialog: {} };
}

test('background fixtures start hidden and cannot take focus, including before main loads', () => {
  const host = electron();
  const fixture = configureTestUI(host, true, [], {});
  const main = configureTestUI(host, true, ['--test-instance'], {});
  assert.equal(main.background, true);
  assert.deepEqual(main.windowOptions, { show: false, focusable: false, skipTaskbar: true });
  assert.equal(fixture.dialog, main.dialog);
  assert.notEqual(main.dialog, host.dialog);
  assert.deepEqual(host.policies, process.platform === 'darwin' ? ['accessory'] : []);
});

test('showing a test is explicit and per launch, and start-hidden wins a conflict', () => {
  const host = electron();
  const optIn = { TCODE_DESKTOP_SHOW_TEST_UI: '1' };
  for (const [args, env] of [[['--show-test-ui'], {}], [[], optIn]]) {
    const visible = configureTestUI(host, true, args, env);
    assert.equal(visible.background, false);
    assert.deepEqual(visible.windowOptions, { show: true });
    assert.equal(visible.dialog, host.dialog);
  }
  assert.deepEqual(host.policies, []);
  assert.equal(showTestUI([], {}), false);
  assert.equal(showTestUI(['--show-test-ui=false'], { TCODE_DESKTOP_SHOW_TEST_UI: '0' }), false);
  assert.equal(showTestUI(['--start-hidden', '--show-test-ui'], optIn), false);
  const files = ['--example', 'reading.json', 'reading.pdf'];
  assert.deepEqual(fixtureArgs(['--show-test-ui', ...files, '--start-hidden']), files);
});

test('daily desktop retains native dialogs and can be raised after starting hidden', () => {
  const host = electron();
  for (const args of [[], ['--start-hidden']]) {
    const daily = configureTestUI(host, false, args, {});
    assert.equal(daily.background, false);
    assert.deepEqual(daily.windowOptions, { show: !args.length });
    assert.equal(daily.dialog, host.dialog);
  }
  assert.deepEqual(host.policies, []);
});

test('unanswered background prompts cancel without granting any permission', async () => {
  const { dialog } = configureTestUI(electron(), true, [], {});
  assert.deepEqual(await dialog.showOpenDialog(), { canceled: true, filePaths: [] });
  assert.equal((await dialog.showSaveDialog()).canceled, true);
  for (const cancelId of [0, 1, 2]) {
    assert.equal((await dialog.showMessageBox(null, { cancelId })).response, cancelId);
  }
  assert.equal((await dialog.showMessageBox(null, {})).response, -1);
  assert.equal((await dialog.showMessageBox({ cancelId: 2 })).response, 2);
});

test('one fixture cannot authorize a prompt in another test app', async () => {
  const first = configureTestUI(electron(), true, [], {});
  first.dialog.showMessageBox = async () => ({ response: 1 });
  const second = configureTestUI(electron(), true, [], {});
  assert.equal((await second.dialog.showMessageBox({ cancelId: 0 })).response, 0);
});

test('uncaught background errors request cleanup and never exit successfully', () => {
  // Exercise the process-wide handler in a fresh Node process, without Electron UI.
  const child = spawnSync(process.execPath, ['-e', `
    const { configureTestUI } = require('../test-ui.cjs');
    const app = new (require('node:events').EventEmitter)();
    app.setActivationPolicy = () => {};
    app.isReady = () => true;
    app.exit = code => process.exit(code);
    app.quit = () => {
      console.log('cleanup requested');
      app.emit('will-quit');
      process.exit(0);
    };
    process.type = 'browser';
    configureTestUI({ app }, true, [], {});
    throw new Error('fixture failed');
  `], { cwd: __dirname, encoding: 'utf8', timeout: 5000 });
  assert.equal(child.status, 1, child.stderr);
  assert.match(child.stderr, /Error: fixture failed/);
  assert.match(child.stdout, /cleanup requested/);
});

test('background browser never opens a sign-in window or native menu, print or Finder', async t => {
  const browser = new DesktopBrowser({ background: true });
  t.after(() => browser.stop());
  await assert.rejects(browser.manageAccount({ account: 'login', profile: 'a'.repeat(64) }), /interactive_login_unavailable/);
  assert.equal(browser.pages.size, 0);
  for (const action of ['menu', 'print', 'reveal-download']) {
    await assert.rejects(browser.panel('test', {}, { action }), /native_ui_unavailable/);
  }
});

test('service previews still load without showing a new window during a background test', async () => {
  const partition = {
    setPermissionRequestHandler() {}, setPermissionCheckHandler() {}, on() {},
    webRequest: { onBeforeRequest() {} }, protocol: { handle() {} },
  };
  class Preview extends EventEmitter {
    constructor(options) {
      super();
      this.options = options;
      this.webContents = { setWindowOpenHandler() {}, on() {} };
    }
    async loadURL(url) { this.url = url; }
  }
  for (const background of [true, false]) {
    const preview = await openServicePreview({ BrowserWindow: Preview, session: { fromPartition: () => partition },
      target: { path: '/index', port: 8080 }, background });
    assert.equal(preview.url, 'tcode-service://sandbox/index');
    assert.equal(preview.options.show, background ? false : undefined);
    assert.equal(preview.options.focusable, background ? false : undefined);
    assert.equal(preview.options.webPreferences.disableDialogs, background);
  }
});
