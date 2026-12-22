// The launcher and Unix socket tests use disposable roots and no native drivers.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const net = require('node:net');
const path = require('node:path');
const { once } = require('node:events');
const { backendEnvironment, startBackend } = require('../backend.cjs');
const { ComputerBroker } = require('../computer.cjs');
const { DesktopBrowser } = require('../browser.cjs');

function temporary(t) {
  const root = fs.mkdtempSync('/tmp/p0-desktop-');
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  return root;
}

function launch(t, root, shell, onReserved, modelSecret) {
  fs.mkdirSync(path.join(root, 'desktop'));
  fs.writeFileSync(path.join(root, 'desktop/backend.sh'), '#!/bin/bash\nset -eu\n' + shell);
  const backend = startBackend({
    projectRoot: root, runtimeRoot: root, python: '/unused', onReserved, modelSecret,
    environment: { PATH: process.env.PATH, HOME: root,
      TCODE_BOOTSTRAP_PASSWORD: 'private-bootstrap', TCODE_DESKTOP_MODEL_X_KEY: 'private-model',
      TCODE_TRACKER_API_TOKEN: 'private-tracker', OTHER_KEY: 'private-other' },
    logPath: path.join(root, 'logs/backend.log'),
  });
  t.after(() => backend.stop());
  return backend;
}

const oldReceipt = 'echo \'{"type":"reserved","protocol":1,"background":false}\' >&3\n';
const reserve = 'echo \'{"type":"identity","protocol":2,"instance":"12345678123456781234567812345678","background":false,"root":"\'"$(pwd -P)"\'"}\' >&3\n';
const ready = 'echo \'{"type":"ready","protocol":1,"port":45111}\' >&3\n';
const wait = 'trap "exit 0" TERM\nsleep 60 &\nwait\n';

test('P0 reservation precedes private pipe, keys and log creation', async t => {
  const root = temporary(t);
  const log = path.join(root, 'logs/backend.log');
  assert.deepEqual(backendEnvironment({ TCODE_BOOTSTRAP_PASSWORD: 'x', API_KEY: 'x',
    TCODE_DESKTOP_MODEL_X_KEY: 'x', TCODE_OWNER_FD: '4', TCODE_TRACKER_API_TOKEN: 'x' }), {});
  let calls = 0;
  const backend = launch(t, root, [
    'test ! -e logs/backend.log',
    'if env | grep -q private-; then exit 71; fi',
    reserve,
    'read -r payload',
    '[[ "$payload" != *"private-model"* ]]',
    'printf "read TCODE_DESKTOP_MODEL_X_KEY eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee\\n" >&4',
    'read -r value <&4',
    '[[ "$value" == *"private-model"* ]]',
    'if env | grep -q private-; then exit 72; fi',
    'echo received',
    ready, wait,
  ].join('\n'), async message => {
    assert.equal(message.background, false);
    calls++;
    return {};
  }, key => {
    assert.equal(key, 'TCODE_DESKTOP_MODEL_X_KEY');
    return 'private-model';
  });
  assert.equal(await backend.ready, 'http://127.0.0.1:45111');
  await backend.stop();
  await backend.stop();
  assert.equal(calls, 1);
  assert.equal(fs.statSync(log).mode & 0o777, 0o600);
  assert.doesNotMatch(fs.readFileSync(log, 'utf8'), /private-|token/);
});

test('P0 refused or incompatible backend cannot start a broker or write a log', async t => {
  for (const shell of ['exit 7', oldReceipt + ready + wait, ready + wait, 'echo malformed >&3\n' + wait]) {
    const root = temporary(t);
    let calls = 0;
    const backend = launch(t, root, shell, async () => { calls++; });
    await assert.rejects(backend.ready);
    await backend.stop();
    assert.equal(calls, 0);
    assert.equal(fs.existsSync(path.join(root, 'logs')), false);
  }
});

test('P0 startup refuses linked log files before requesting credentials', async t => {
  for (const kind of ['linkSync', 'symlinkSync']) {
    const root = temporary(t);
    const file = path.join(root, 'private');
    fs.writeFileSync(file, 'unchanged', { mode: 0o640 });
    fs.chmodSync(file, 0o640); // Explicit initial permissions, independent of the caller's umask.
    fs.mkdirSync(path.join(root, 'logs'), { mode: 0o700 });
    fs[kind](file, path.join(root, 'logs/backend.log'));
    let calls = 0;
    const backend = launch(t, root, reserve + wait, async () => { calls++; });
    await assert.rejects(backend.ready);
    await backend.stop();
    assert.equal(calls, 0);
    assert.equal(fs.readFileSync(file, 'utf8'), 'unchanged');
    assert.equal(fs.statSync(file).mode & 0o777, 0o640);
  }
});

test('P0 an active broker survives a second launcher and closes idle sockets', { timeout: 6000 }, async t => {
  const runtimeRoot = temporary(t);
  const first = new ComputerBroker({ runtimeRoot, enabled: false });
  t.after(() => first.stop());
  await first.start();
  const socket = first.socketPath;
  const original = fs.statSync(socket);
  assert.equal(original.mode & 0o777, 0o600);
  assert.equal(fs.statSync(path.dirname(socket)).mode & 0o777, 0o700);
  const second = new ComputerBroker({ runtimeRoot, enabled: false });
  await assert.rejects(second.start(), /already active/);
  await second.stop();
  assert.equal(fs.statSync(socket).ino, original.ino);
  const client = net.createConnection(socket);
  t.after(() => client.destroy());
  assert.match(String((await once(client, 'data'))[0]), /challenge/);
  await first.stop();
  assert.equal(fs.existsSync(socket), false);
});

test('P0 browser shutdown drains an incomplete IPC request', { timeout: 6000 }, async t => {
  const browser = new DesktopBrowser({ background: true });
  t.after(() => browser.stop());
  await browser.start();
  const client = net.createConnection(browser.socket);
  t.after(() => client.destroy());
  await once(client, 'connect');
  client.write('{');
  await browser.stop();
  assert.equal(fs.existsSync(browser.root), false);
});
