// Isolated real Cua + Python test. Only the child AppKit process may receive
// input. Never use a user's existing permissions database or model service.
if (require('./test-electron.cjs').skipUnlessVisible()) return;
const { app, systemPreferences } = require('electron');
const { spawn, execFileSync } = require('node:child_process');
const { once } = require('node:events');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const { ComputerBroker, McpDriverAdapter } = require('../computer.cjs');

const root = fs.mkdtempSync('/tmp/tcode-feedback-');
const project = path.resolve(__dirname, '../..');
const fixture = path.join(__dirname, '../test/fixture');
const bundle = 'com.tcode.feedback' + crypto.randomBytes(6).toString('hex');
const binary = path.join(root, 'TestBoard.app/Contents/MacOS/TestBoard');
app.setPath('userData', path.join(root, 'profile'));
process.env.DO_NOT_TRACK = '1';
process.env.CUA_TELEMETRY = '0';

let board, broker, client;
async function check() {
  if (!systemPreferences.isTrustedAccessibilityClient(false) || systemPreferences.getMediaAccessStatus('screen') !== 'granted') {
    throw Error('Desktop Electron does not have both Accessibility and Screen Recording permissions');
  }
  fs.mkdirSync(path.dirname(binary), {recursive: true});
  fs.writeFileSync(path.join(root, 'TestBoard.app/Contents/Info.plist'), `<plist version="1.0"><dict>
    <key>CFBundleIdentifier</key><string>${bundle}</string><key>CFBundleExecutable</key><string>TestBoard</string>
    <key>CFBundleName</key><string>TestBoard</string><key>CFBundlePackageType</key><string>APPL</string></dict></plist>`);
  execFileSync('xcrun', ['clang', '-fobjc-arc', '-framework', 'Cocoa', path.join(fixture, 'desktop-board.m'), '-o', binary]);
  board = spawn(binary, [], {stdio:['ignore','pipe','inherit']});
  await once(board.stdout, 'data');
  let clicks = '';
  board.stdout.on('data', line => { clicks += line; });
  const driver = new McpDriverAdapter({executable: path.join(project, 'desktop/vendor/cua-driver'), hostBundleId: 'com.github.Electron'});
  const call = driver.call.bind(driver);
  let fullSearches = 0;
  driver.call = async (tool, args) => {
    if (tool === 'list_apps') {
      fullSearches++;
      const result = await call(tool, args);
      return { apps: result.apps.filter(item => item.bundle_id === bundle && item.pid === board.pid) };
    }
    if (!['check_permissions', 'end_session'].includes(tool)) {
      assert.ok(['list_windows', 'get_window_state', 'click'].includes(tool));
      assert.equal(board.exitCode, null);
      assert.equal(args.pid, board.pid);
      if (tool === 'click') assert.equal(args.delivery_mode, 'background');
    }
    return call(tool, args);
  };
  let approvals = 0;
  const {runningProcess, runningApplications} = process.env.TCODE_COMPUTER_NATIVE_IDENTITY === '0' ? {}
    : require('../vendor/preview-input.node');
  broker = new ComputerBroker({runtimeRoot:root, driver, runningProcess, runningApplications, onStateChange() {
    const pending = broker.pendingApproval;
    if (!pending) return;
    setImmediate(() => {
      if (broker.pendingApproval !== pending) return;
      if (pending.operation !== 'observe' || pending.app?.pid !== board.pid ||
          pending.app.bundle_id !== bundle || pending.task_id !== 'fixture' ||
          (runningProcess && !/^mac:/.test(pending.app.process_start_identity)) || approvals++) {
        broker.rejectPending(pending);
        return;
      }
      broker.grantPending({...pending, duration:'task'});
    });
  }});
  await broker.start();
  await broker.refreshPermissions(true);
  const python = process.env.TCODE_TEST_PYTHON || path.join(project, '.venv/bin/python');
  client = spawn(python, [path.join(fixture, 'native-feedback.py')], {cwd:root,
    env:{...process.env, PYTHONPATH:project, TCODE_WORKDIR:root, TCODE_CONFIG_ROOT:root}, stdio:['pipe','inherit','inherit']});
  client.stdin.end(JSON.stringify({...broker.startupPayload(), fixture_bundle:bundle}) + '\n');
  const [exit] = await once(client, 'exit');
  assert.equal(exit, 0);
  assert.equal(approvals, 1);
  if (runningApplications) assert.equal(fullSearches, 0, 'expected exact running application discovery');
  else assert.ok(fullSearches > 0);
  assert.equal(clicks.trim(), 'click 1\nclick 2\nclick 3\nclick 4\nclick 5');
}
app.whenReady().then(async () => {
  let timeout;
  const deadline = new Promise((_, reject) => {
    timeout = setTimeout(() => reject(Error('Timed out testing the isolated computer fixture')), 90000);
  });
  let status = 0;
  try { await Promise.race([check(), deadline]); } catch (error) { console.error(error); status = 1; }
  finally {
    clearTimeout(timeout);
    if (client?.exitCode === null) client.kill();
    if (board?.exitCode === null) board.kill();
    await broker?.stop();
    fs.rmSync(root, {recursive:true, force:true});
    app.exit(status);
  }
});
