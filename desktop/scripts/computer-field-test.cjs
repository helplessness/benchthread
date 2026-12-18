// Real AppKit, real Cua, ephemeral test app. Never attach to an existing app.
if (require('./test-electron.cjs').skipUnlessVisible()) return;
const { app, systemPreferences } = require('electron');
const { spawn, execFileSync } = require('node:child_process');
const { once } = require('node:events');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const { createInterface } = require('node:readline');
const project = path.resolve(__dirname, '../..');
const { ComputerBroker, McpDriverAdapter } = require(path.join(project, 'desktop/computer.cjs'));
const root = fs.mkdtempSync('/tmp/tcode-field-');
const bundle = 'com.tcode.field' + crypto.randomBytes(6).toString('hex');
const binary = path.join(root, 'FieldBoard.app/Contents/MacOS/FieldBoard');
app.setPath('userData', path.join(root, 'profile'));
app.setActivationPolicy('prohibited');
process.env.DO_NOT_TRACK = '1';
process.env.CUA_TELEMETRY = '0';
let board, driver, broker;
async function check() {
  assert(systemPreferences.isTrustedAccessibilityClient(false), 'Accessibility permission missing');
  assert.equal(systemPreferences.getMediaAccessStatus('screen'), 'granted');
  fs.mkdirSync(path.dirname(binary), {recursive: true});
  fs.writeFileSync(path.join(root, 'FieldBoard.app/Contents/Info.plist'), '<plist version="1.0"><dict>' +
    '<key>CFBundleIdentifier</key><string>' + bundle + '</string><key>CFBundleExecutable</key><string>FieldBoard</string>' +
    '<key>CFBundleName</key><string>FieldBoard</string><key>CFBundlePackageType</key><string>APPL</string>' +
    '<key>LSUIElement</key><true/></dict></plist>');
  execFileSync('xcrun', ['clang', '-fobjc-arc', '-framework', 'Cocoa', path.join(project, 'desktop/test/fixture/field-board.m'), '-o', binary]);
  board = spawn(binary, [], {stdio:['pipe','pipe','inherit']});
  const lines = createInterface({input:board.stdout});
  const read = async () => (await once(lines, 'line'))[0];
  const window_id = Number(await read());
  assert(window_id > 0 && board.pid > 0);
  const native = require(path.join(project, 'desktop/vendor/preview-input.node'));
  const args = {session:'verify-field', pid:board.pid, window_id};
  driver = new McpDriverAdapter({executable:path.join(project,'desktop/vendor/cua-driver'), hostBundleId:'com.github.Electron',
    verifiedInput:(...params) => native.verifiedInput(...params), navigation:(...params) => JSON.parse(native.navigation(...params))});
  const query = async (what='read') => {
    const done = read();
    board.stdin.write(what+'\n');
    return done;
  };
  const call = driver.call.bind(driver);
  const durations = [];
  driver.call = async (op, details) => {
    assert.ok(['list_windows','get_window_state','set_value','check_permissions','end_session'].includes(op), op);
    if (!['check_permissions','end_session'].includes(op)) {
      assert.equal(board.exitCode, null);
      assert.equal(details.pid, args.pid);
      assert.equal(native.runningProcess(args.pid).bundle_id, bundle);
      if (op !== 'list_windows') assert.equal(details.window_id, window_id);
      if (op === 'set_value') {
        assert.equal(details.delivery_mode, 'background');
        assert.match(details.element_token, /^field:/);
      }
    }
    const start = performance.now();
    const result = await call(op, details);
    if (op === 'set_value') durations.push(+(performance.now()-start).toFixed(1));
    return result;
  };
  let approvals = 0;
  broker = new ComputerBroker({runtimeRoot:root, driver, backgroundOnly:true, runningProcess:native.runningProcess,
    // Prohibited apps are excluded from regular app discovery. Only the
    // process that just reported its own fixture window is eligible here.
    runningApplications:q=>native.runningApplications(q).filter(a=>a.pid===args.pid&&a.bundle_id===bundle).map(a=>({...a,ready:true})), onStateChange() {
      const pending = broker.pendingApproval;
      if (!pending) return;
      setImmediate(() => {
        if (broker.pendingApproval !== pending) return;
        if (!['observe','set_value'].includes(pending.operation) || pending.app?.pid !== args.pid ||
            pending.app.bundle_id !== bundle || pending.task_id !== args.session) {
          broker.rejectPending(pending);
          return;
        }
        approvals++;
        broker.grantPending({...pending, duration:'task'});
      });
    }});
  await broker.start();
  await broker.refreshPermissions(true);
  const send = (operation, payload) => broker.handle({
    type:'request', request_id:crypto.randomBytes(16).toString('hex'), action_id:crypto.randomBytes(16).toString('hex'),
    operation, payload:{task_id:args.session,...payload}, broker_session_id:broker.brokerSessionId,
    driver_generation:broker.generation, control_epoch:broker.epoch,
  });
  const apps = await send('list_apps',{query:bundle,prefer_running:true});
  assert.equal(apps.result.apps?.length, 1, apps.error_code);
  const windows = await send('list_windows',{target_ref:apps.result.apps[0].target_ref});
  assert.equal(windows.result.windows?.length,1,windows.error_code);
  const target_ref = windows.result.windows[0].target_ref;
  const observe = async () => {
    const response = await send('observe',{target_ref});
    assert.equal(response.status,'completed_known',response.error_code);
    const {elements,observation_ref} = response.result;
    assert(!JSON.stringify(response.result).includes('field:'));
    const field = label => elements.find(item => item.label === label);
    assert.equal(field('备注')?.background_replace,true);
    assert.equal(field('站内搜索')?.background_replace,true);
    assert.equal(field('站内搜索').value,'');
    assert(!field('密码')?.background_replace && !field('不可编辑')?.background_replace);
    return {field, write:(label,text) => send('set_value',{target_ref, observation_id:observation_ref,
      element_id:field(label).element_token,text})};
  };
  let view = await observe();
  assert.equal((await view.write('密码','no')).error_code,'background_unavailable');
  for (const text of ['武汉 12🐈 · É','换一个值','换一个值','']) {
    const response = await view.write('备注',text);
    assert.equal(response.status,'completed_known',response.error_code);
    assert.equal(response.result.action_receipt?.verification,'native_confirmed');
    assert.equal(await query(),text);
    view = await observe();
    assert.equal(view.field('备注').value,text);
  }
  assert.equal(await query('edit'),'界面已修改');
  assert.equal((await view.write('备注','no')).error_code,'stale_observation');
  assert.equal(await query(),'界面已修改');
  view = await observe();
  await query('rename');
  assert.equal((await view.write('备注','no')).error_code,'stale_observation');
  assert.equal(await query(),'界面已修改');
  view = await observe();
  await query('disable');
  assert.equal((await view.write('备注','no')).error_code,'recovery_budget_exceeded');
  const disabled = await send('observe',{target_ref});
  assert.equal(disabled.status,'completed_known');
  assert(!disabled.result.elements.find(item=>item.label==='备注')?.background_replace);
  assert.equal(await query(),'界面已修改');
  assert.equal(board.exitCode,null);
  assert.equal(durations.length,4);
  assert(approvals>0);
  console.log('VERIFIED_FIELDS', JSON.stringify({approvals,durations,confirmed:4,stale:2,budget:1,protected:1}));
}
app.whenReady().then(async () => {
  let timeout;
  const deadline = new Promise((_, reject) => { timeout = setTimeout(() => reject(Error('Field test timed out')), 90000); });
  let status = 0;
  try { await Promise.race([check(), deadline]); } catch (error) {
    console.error(error.message, error.code || '', error.stack?.split('\n').filter(l=>l.includes("at ")).slice(0,3)); status = 1;
  } finally {
    clearTimeout(timeout);
    if (board?.exitCode === null) board.kill();
    if (broker) await broker.stop(); else await driver?.stop();
    fs.rmSync(root, {recursive:true, force:true});
    app.exit(status);
  }
});
