const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const net = require('node:net');
const crypto = require('node:crypto');
const test = require('node:test');
const { ComputerBroker, McpDriverAdapter, OPERATIONS, READ_ONLY, WRITE, INTERNAL_OPERATIONS, DRIVER_CONTRACTS, DRIVER_TOOLS, OBSERVATION_REF_PATTERN, classifyDriverError, observationSemantics, semanticCoverage, approvalPresentation, resolvedApprovalPanelRequest } = require('../computer.cjs');
const { windowState034, windows034, runtimeShape034 } = require('./fixture/cua-0.34.0-contract.json');

test('every operation has one coherent read/write/control contract', () => {
  const contracts = new Set(Object.keys(DRIVER_CONTRACTS));
  assert.deepEqual(contracts, new Set([...OPERATIONS, ...INTERNAL_OPERATIONS]));
  assert.deepEqual(new Set([...READ_ONLY, ...WRITE, 'release_control']), OPERATIONS);
  assert.equal([...READ_ONLY].some(operation => WRITE.has(operation)), false);
  for (const operation of READ_ONLY) assert.equal(DRIVER_CONTRACTS[operation].readonly, true, operation);
  for (const operation of WRITE) {
    assert.equal(DRIVER_CONTRACTS[operation].readonly, false, operation);
    assert.ok(DRIVER_TOOLS[operation], `${operation} needs a Driver mapping`);
  }
  assert.equal(DRIVER_CONTRACTS.release_control.readonly, false);
  assert.equal(DRIVER_CONTRACTS.release_control.driver, null);
  assert.equal(DRIVER_CONTRACTS.end_task.internal, true);
});

test('background-only hosts reject foreground and launch before grants or dispatch', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-cu-background-'));
  t.after(() => fs.rmSync(root, {recursive: true, force: true}));
  const calls = [];
  const broker = ready(new ComputerBroker({runtimeRoot: root, backgroundOnly: true,
    driver: {call: async tool => {calls.push(tool); return {};}}}));
  assert.equal(broker.startupPayload().background_only, true);
  for (const operation of [...WRITE, 'observe']) {
    const request = message(broker, operation, {task_id: 'bg', delivery_mode: 'foreground', allow_foreground: true});
    const response = await broker.handle(request);
    assert.equal(response.error_code, 'background_only', operation);
    assert.equal(response.executed, false);
  }
  const launch = await broker.handle(message(broker, 'activate_app', {task_id: 'bg', app: {bundle_id: 'com.example.test'}}));
  assert.equal(launch.error_code, 'background_only');
  assert.equal(broker.pendingApproval, null);
  assert.equal(broker.publicState().action_budget.used, 0);
  assert.deepEqual(calls, []);
});

test('every write operation requires an action id before dispatch', async () => {
  for (const operation of WRITE) {
    const broker = ready(new ComputerBroker({ enabled: true, runtimeRoot: fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-cu-class-')), expectedDriverVersion: '0.34.0' }));
    broker.refreshPermissions = async () => {};
    const request = message(broker, operation, { task_id: 'classification' });
    delete request.action_id;
    const response = await broker.handle(request);
    assert.equal(response.error_code, 'protocol_error', operation);
    assert.equal(response.executed, false, operation);
    assert.equal(broker.publicState().action_budget.used, 0, operation);
  }
});

function fakePng(width, height) {
  const data = Buffer.alloc(24); Buffer.from([137,80,78,71,13,10,26,10]).copy(data); data.writeUInt32BE(width, 16); data.writeUInt32BE(height, 20);
  return { mime_type: 'image/png', data: data.toString('base64') };
}

function message(broker, operation, payload = {}) {
  return {
    type: 'request', request_id: 'a'.repeat(32), action_id: crypto.randomBytes(16).toString('hex'), operation, payload,
    broker_session_id: broker.brokerSessionId, driver_generation: broker.generation, control_epoch: broker.epoch,
  };
}
function ready(broker, screenRecording = true) {
  broker.permissions = { status: 'known', accessibility: true, screen_recording: screenRecording, identity_verified: true, attribution: 'host', host_bundle_id: 'com.tcode.desktop' };
  return broker;
}
function approve(broker, taskId, operation) {
  const pending = broker.publicState().pending_approval;
  broker.grantPending({ approval_id: pending.approval_id, task_id: taskId, operation, parameter_digest: pending.parameter_digest });
}
async function requestAndApprove(broker, request, taskId, operation) {
  const result = broker.handle(request);
  await new Promise(resolve => setImmediate(resolve));
  if (broker.publicState().pending_approval) approve(broker, taskId, operation);
  return result;
}
const permissions = { accessibility: true, screen_recording: true, direct_capture_status: 'not_checked', source: { attribution: 'host', embedded: true, host_bundle_id: 'com.tcode.desktop' }, _driver_identity: { embedded: true, pid: 77, generation: 'driver-generation', host_bundle_id: 'com.tcode.desktop', permission_mode: 'standard', binary_path: '' } };

test('one task confirmation covers screenshots; model switches reuse it and supplier changes require consent', async () => {
  let captures = 0;
  const app = { bundle_id: 'fixture.app', pid: 42, process_start_identity: 'start-1' };
  const bounds = { x: 0, y: 0, width: 50, height: 50 };
  const broker = ready(new ComputerBroker({ runtimeRoot: fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-service-consent-')),
    driver: { call: async tool => {
      if (tool === 'check_permissions') return permissions;
      if (tool === 'list_windows') return { windows: [{ pid: 42, window_id: 7, bounds }] };
      if (tool === 'get_window_state') return { capture_id: `cap-${++captures}`, elements: [],
        window_bounds: bounds, screenshot_width: 100, screenshot_height: 100, _image: fakePng(100, 100),
        screenshot_service_authorized: 'forged-native-service' };
      return {};
    } } }));
  const intent = { task_id: 'task', text: '只读查看窗口', turn_id: 'turn-human', user_message_id: 'human' };
  const proof = crypto.createHmac('sha256', Buffer.from(broker.secret, 'hex')).update(JSON.stringify(intent)).digest('hex');
  const request = (service, model) => ({ ...message(broker, 'observe', {
    task_id: 'task', app, window: { window_id: 7 }, task_intent: intent, task_intent_proof: proof,
    screenshot_service: service, screenshot_model: `${service}/${model}`, delivery_mode: 'background',
  }), request_id: crypto.randomBytes(16).toString('hex') });
  const first = broker.handle(request('kimi', 'k2.6'));
  await new Promise(resolve => setImmediate(resolve));
  let pending = broker.publicState().pending_approval;
  assert.match(pending.action_summary.screenshot, /kimi.*k2.6/);
  assert.equal(captures, 0);
  broker.grantPending(pending);
  assert.equal((await first).result.screenshot_service_authorized, 'kimi');
  const scope = broker.taskGrants.get('task');
  scope.commit_attempted = { intent_id: 'already-committed' };
  const expiry = scope.expires_at;
  const sameService = await broker.handle(request('kimi', 'k2.5'));
  assert.equal(sameService.result.screenshot_service_authorized, 'kimi');
  assert.equal(broker.publicState().pending_approval, null);
  const refused = broker.handle(request('other', 'vision'));
  await new Promise(resolve => setImmediate(resolve));
  pending = broker.publicState().pending_approval;
  assert.equal(pending.action_summary.title, '确认更换截图接收供应商');
  assert.match(pending.action_summary.screenshot, /other/);
  broker.rejectPending(pending);
  assert.equal((await refused).error_code, 'approval_denied');
  assert.equal(captures, 2);
  const changed = broker.handle(request('other', 'vision'));
  await new Promise(resolve => setImmediate(resolve));
  broker.grantPending(broker.publicState().pending_approval);
  assert.equal((await changed).result.screenshot_service_authorized, 'other');
  assert.equal(scope.commit_attempted.intent_id, 'already-committed');
  assert.equal(scope.expires_at, expiry);
  assert.equal((await broker.handle(request('other', 'vision-next'))).status, 'completed_known');
  assert.equal(broker.publicState().pending_approval, null);
  scope.expires_at = Date.now() - 1;
  const renewedRead = broker.handle(request('other', 'vision-next'));
  await new Promise(resolve => setImmediate(resolve));
  const renewal = broker.publicState().pending_approval;
  assert.equal(renewal.action_summary.approval_kind, 'renewal');
  broker.grantPending({ ...renewal, duration: 'task' });
  assert.equal((await renewedRead).status, 'completed_known');
  assert.equal(scope.duration, 'task');
  assert.equal(scope.commit_attempted.intent_id, 'already-committed');
  assert.equal((await broker.handle(request('other', 'vision-next'))).status, 'completed_known');
  scope.read_started_at = Date.now() - 30 * 60_000;
  assert.equal((await broker.handle(request('other', 'vision-next'))).error_code, 'computer_task_deadline');
  assert.equal(broker.publicState().pending_approval, null);
});

test('remembering an app starts a fresh signed task scope and can be revoked', async () => {
  const runtimeRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-app-policy-'));
  const app = { bundle_id: 'fixture.app', name: 'Fixture', pid: 42, process_start_identity: 'start-1' };
  const driver = { call: async tool => {
    if (tool === 'check_permissions') return permissions;
    if (tool === 'list_apps') return { apps: [app] };
    if (tool === 'list_windows') return { windows: [{ pid: 42, window_id: 7 }] };
    if (tool === 'get_window_state') return { elements: [] };
    return {};
  } };
  function createBroker() {
    const broker = ready(new ComputerBroker({ runtimeRoot, driver }));
    broker.appPolicyKey = payload => JSON.stringify([payload.app.bundle_id, payload.screenshot_service, payload.delivery_mode]);
    return broker;
  }
  async function observe(broker, taskId) {
    const request = (op, fields) => ({ ...message(broker, op, { task_id: taskId, ...fields }), request_id: crypto.randomBytes(16).toString('hex') });
    const discovery = await broker.handle(request('list_apps', {}));
    const windows = await broker.handle(request('list_windows', { target_ref: discovery.result.apps[0].target_ref }));
    assert.ok(windows.result.windows, windows.error_code);
    const intent = { task_id: taskId, text: '查看该窗口', turn_id: 'turn-human', user_message_id: 'human' };
    const proof = crypto.createHmac('sha256', Buffer.from(broker.secret, 'hex')).update(JSON.stringify(intent)).digest('hex');
    return broker.handle(request('observe', { target_ref: windows.result.windows[0].target_ref,
      task_intent: intent, task_intent_proof: proof, screenshot_service: 'service', delivery_mode: 'background' }));
  }
  let broker = createBroker();
  const first = observe(broker, 'first');
  await new Promise(resolve => setImmediate(resolve));
  broker.grantPending({ ...broker.publicState().pending_approval, remember_app: true, navigation: true, duration: 'task', allow_foreground: true });
  assert.equal((await first).status, 'completed_known');
  async function activate(taskId, expectPrompt) {
    const result = broker.handle(message(broker, 'activate_app', { task_id: taskId, app, window: { window_id: 7 },
      screenshot_service: 'service', delivery_mode: 'foreground' }));
    await new Promise(resolve => setImmediate(resolve));
    const approval = broker.publicState().pending_approval;
    assert.equal(Boolean(approval), expectPrompt);
    if (approval) broker.rejectPending(approval);
    return result;
  }
  assert.equal((await activate('first', false)).status, 'completed_known');
  broker = createBroker();
  assert.deepEqual(broker.publicState().remembered_apps, ['Fixture']);
  assert.equal((await observe(broker, 'second')).status, 'completed_known');
  assert.equal(broker.publicState().pending_approval, null);
  assert.equal(broker.taskGrants.get('second').navigation, true);
  assert.equal(broker.taskGrants.get('second').commit_intent_id, undefined);
  assert.equal((await activate('second', true)).error_code, 'approval_denied');
  broker.forgetAppPolicies();
  assert.deepEqual(createBroker().publicState().remembered_apps, []);
});

test('concurrent permission refreshes all return state and distinguish host/driver disagreement', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-permission-refresh-'));
  let release;
  const broker = new ComputerBroker({ runtimeRoot: root,
    hostPermissions: () => ({ accessibility: true, screen_recording: true }),
    driver: { call: async () => new Promise(resolve => { release = resolve; }) } });
  try {
    const first = broker.refreshPermissions(true);
    const second = broker.refreshPermissions(true);
    release({ ...permissions, accessibility: false, screen_recording: false });
    const results = await Promise.all([first, second]);
    for (const result of results) {
      assert.equal(result.enabled, true);
      assert.equal(result.permissions.runtime_mismatch, true);
      assert.equal(result.permissions.accessibility, false); // Never bypass the Driver gate.
    }
    const malformed = broker.refreshPermissions(true);
    release({ source: permissions.source, _driver_identity: permissions._driver_identity });
    const result = await malformed;
    assert.equal(result.permissions.status, 'error');
    assert.equal(result.permissions.accessibility, null);
  } finally { await broker.stop(); fs.rmSync(root, { recursive: true, force: true }); }
});

class BackgroundHost {
  static withOptions(options) {
    assert.deepEqual(options, {
      binaryPath: options.binaryPath, hostBundleId: options.hostBundleId, noOverlay: true,
      approveCapabilityManifest: false, approveSessionPolicy: false, dangerouslyBypassApprovals: false,
      environment: [], inheritStderr: true,
    });
    return new this(options.binaryPath, options.hostBundleId);
  }
}

test('Driver adapter never falls back to an activating constructor', async () => {
  let created = false;
  const adapter = new McpDriverAdapter({ executable: __filename, sdkLoader: async () => ({
    EmbeddedCuaDriverHost: class { constructor() { created = true; } },
  }) });
  await assert.rejects(adapter.start(), { code: 'driver_unavailable' });
  assert.equal(created, false);
});

test('Driver adapter refuses a second AppKit run loop before launch', { skip: process.platform !== 'darwin' }, async t => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-pip-'));
  const old = process.env.HOME;
  t.after(() => {
    if (old === undefined) delete process.env.HOME;
    else process.env.HOME = old;
    fs.rmSync(home, { recursive: true, force: true });
  });
  process.env.HOME = home;
  fs.mkdirSync(path.join(home, '.cua-driver'));
  const config = path.join(home, '.cua-driver', 'config.json');
  let starts = 0;
  const adapter = new McpDriverAdapter({ executable: __filename, sdkLoader: async () => ({
    EmbeddedCuaDriverHost: { withOptions() { starts++; throw Error('launched'); } },
  }) });
  for (const setting of ['{"experimental_pip":true}', '{']) {
    fs.writeFileSync(config, setting);
    await assert.rejects(adapter.start(), { code: 'driver_unavailable' });
    assert.equal(fs.readFileSync(config, 'utf8'), setting);
  }
  assert.equal(starts, 0);
  fs.writeFileSync(config, '{"experimental_pip":false}');
  await assert.rejects(adapter.start(), /launched/);
  assert.equal(starts, 1);
});

test('Driver adapter delegates lifecycle and calls to the official embedded SDK', async () => {
  const executable = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-embedded-')), 'cua-driver');
  fs.writeFileSync(executable, 'fixture');
  let starts = 0; let stops = 0; let destroyed = 0; let resolveExit;
  const exit = new Promise(resolve => { resolveExit = resolve; });
  const driver = {
    metadata: async () => ({ embedded: true, pid: 77, driverVersion: '0.35.2', hostBundleId: 'com.tcode.test' }),
    callTool: async (tool, json) => ({
      text: 'ok', images: [{ mimeType: 'image/png', dataBase64: 'image' }],
      structuredJson: JSON.stringify({ tool, args: JSON.parse(json) }), isError: false, degraded: false, rawJson: '{}',
    }),
    uniffiDestroy: () => { destroyed += 1; },
  };
  class EmbeddedCuaDriverHost extends BackgroundHost {
    constructor(binary, bundle) { super(); assert.equal(binary, executable); assert.equal(bundle, 'com.tcode.test'); }
    async start() { starts += 1; return { socketPath: '/tmp/fixture.sock', pid: 77, generation: 'generation', driverVersion: '0.35.2', contractVersion: '0.8.0' }; }
    waitForExit() { return exit; }
    async stop() { stops += 1; resolveExit({ generation: 'generation', success: true }); }
    uniffiDestroy() { destroyed += 1; }
  }
  const adapter = new McpDriverAdapter({ executable, hostBundleId: 'com.tcode.test',
    filePanel: (pid, window, token) => {
      assert.equal(pid, 7);
      assert.equal(window, 11);
      if (token === 'picker:dispatched') return { state: 'awaiting_readback' };
      if (token === 'picker:opened') return { state: 'observed_change', witness: 'directory_contents_visible' };
      assert.equal(token, 'picker:expired');
      return { state: 'stale' };
    }, sdkLoader: async () => ({
    EmbeddedCuaDriverHost, CuaDriver: { connect: socket => { assert.equal(socket, '/tmp/fixture.sock'); return driver; } },
  }) });
  const [first, second] = await Promise.all([adapter.call('list_apps', {}), adapter.call('list_windows', { pid: 7 })]);
  assert.equal(starts, 1); assert.equal(first.tool, 'list_apps'); assert.equal(second.args.pid, 7);
  assert.deepEqual(first._image, { data: 'image', mime_type: 'image/png' });
  for (const [token, verification] of [['picker:dispatched', 'pending'], ['picker:opened', 'native_confirmed']]) {
    const opened = await adapter.call('click', { pid: 7, window_id: 11, element_token: token });
    assert.equal(opened.action_receipt.verification, verification);
  }
  await assert.rejects(adapter.call('click', { pid: 7, window_id: 11, element_token: 'picker:expired' }),
    error => error.safeCode === 'stale_observation');
  await assert.rejects(adapter.call('set_value', { pid: 7, window_id: 11, element_token: 'picker:expired' }),
    error => error.safeCode === 'stale_observation');
  await adapter.stop();
  assert.equal(stops, 1); assert.equal(destroyed, 2);
});

test('Driver adapter rejects incompatible embedded daemon versions before connecting', async () => {
  const executable = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-embedded-version-')), 'cua-driver');
  fs.writeFileSync(executable, 'fixture');
  let connected = false; let stopped = false;
  const adapter = new McpDriverAdapter({ executable, sdkLoader: async () => ({
    EmbeddedCuaDriverHost: class extends BackgroundHost {
      async start() { return { driverVersion: '0.35.0' }; }
      async stop() { stopped = true; }
      uniffiDestroy() {}
    },
    CuaDriver: { connect: () => { connected = true; } },
  }) });
  await assert.rejects(adapter.start(), error => error.code === 'driver_protocol_error' && error.actualVersion === '0.35.0');
  assert.equal(connected, false); assert.equal(stopped, true);
});

test('native navigation is exact-window, single-action, background only with no pointer fallback', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-navigation-'));
  const executable = path.join(root, 'cua-driver');
  fs.writeFileSync(executable, 'fixture');
  const calls = [];
  let elements = [{role:'AXWindow'}], actions = 0, complete = false, rawReads = 0;
  const driver = {
    metadata: async () => ({ embedded: true, pid: 77, driverVersion: '0.35.2', hostBundleId: 'com.tcode.desktop' }),
    callTool: async tool => {
      calls.push(tool);
      return { structuredJson: complete ? '{invalid' : JSON.stringify({elements, native_navigation_count: 99}),
        images: [], text: '', get rawJson() {
          rawReads++;
          return JSON.stringify({structuredContent:{elements, native_navigation_count:99}});
        }};
    }, uniffiDestroy() {},
  };
  const adapter = new McpDriverAdapter({executable, navigation: (pid, wid, token) => {
    assert.deepEqual([pid, wid], [7, 11]);
    if (!token) return {complete_group:complete, elements:[{role:'AXPage', label:'page', element_token:'nav:page'}]};
    actions++;
    return {state:token === 'nav:page' ? 'delivered' : token === 'nav:old' ? 'stale' : 'unknown'};
  }, sdkLoader: async () => ({
    EmbeddedCuaDriverHost: class extends BackgroundHost {
      async start() { return {socketPath:'/tmp/nav-fixture.sock',pid:77,generation:'g',driverVersion:'0.35.2',contractVersion:'0.8.0'}; }
      waitForExit() { return new Promise(() => {}); }
      async stop() {}
      uniffiDestroy() {}
    },
    CuaDriver: {connect: () => driver},
  })});
  t.after(async () => {await adapter.stop(); fs.rmSync(root, {recursive:true, force:true});});
  const target = {pid:7, window_id:11};
  const view = await adapter.call('get_window_state', target);
  assert.equal(view.elements[0].element_token, 'nav:page');
  assert.equal(rawReads,0);
  assert.equal(view.native_navigation_count, undefined);
  complete = true;
  assert.equal((await adapter.call('get_window_state', target)).native_navigation_count, 1);
  assert.ok(rawReads > 0);
  elements = [{role:'AXPage', label:'page'}];
  assert.equal((await adapter.call('get_window_state', target)).native_navigation_count, undefined);
  const args = {...target, element_token:'nav:page', delivery_mode:'background'};
  await assert.rejects(adapter.call('click', args, () => 'background_unavailable'),
    e => e.safeCode === 'background_unavailable' && e.evidence.effect === 'Refused');
  assert.equal(actions, 0);
  for (const fields of [{delivery_mode:'foreground'}, {count:2}, {action:'pick'}]) {
    await assert.rejects(adapter.call('click', {...args, ...fields}), e => e.safeCode === 'stale_observation');
  }
  await assert.rejects(adapter.call('right_click', args), e => e.safeCode === 'stale_observation');
  assert.equal(actions, 0);
  const receipt = await adapter.call('click', args);
  assert.equal(receipt.route, 'accessibility_navigation');
  assert.equal(receipt.action_receipt.delivery, 'background');
  assert.equal(receipt.action_receipt.verification, 'pending');
  await assert.rejects(adapter.call('click', {...args, element_token:'nav:old'}), e => e.safeCode === 'stale_observation');
  await assert.rejects(adapter.call('click', {...args, element_token:'nav:unknown'}), e => e.code === 'outcome_unknown');
  assert.equal(actions, 3);
  for (const original of [[{role:'AXSheet'}], [{role:'AXPage', label:'page', element_token:'native'}]]) {
    elements = original;
    assert.deepEqual((await adapter.call('get_window_state', target)).elements, original);
  }
  assert.deepEqual(calls, Array(5).fill('get_window_state'));
});

test('Driver adapter preserves native action effects instead of treating delivery as success', async () => {
  const executable = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-effects-')), 'cua-driver');
  fs.writeFileSync(executable, 'fixture');
  const responses = [
    { effect: 1, delivery: { mode: 0 } },
    { effect: 2, delivery: { mode: 1 } },
    { effect: 3, delivery: { mode: 0 } },
    { effect: 4, delivery: { mode: 0 }, error: { code: 'stale_snapshot' } },
    { effect: 0, delivery: { mode: 0 } },
    { effect: 2, delivery: { mode: 3 } },
  ];
  let exitResolve;
  const adapter = new McpDriverAdapter({ executable, sdkLoader: async () => ({
    EmbeddedCuaDriverHost: class extends BackgroundHost {
      async start() { return { socketPath: '/tmp/effects.sock', pid: 88, generation: 'effects', driverVersion: '0.35.2', contractVersion: '0.8.0' }; }
      waitForExit() { return new Promise(resolve => { exitResolve = resolve; }); }
      async stop() { exitResolve?.({ generation: 'effects', success: true }); }
      uniffiDestroy() {}
    },
    CuaDriver: { connect: () => ({
      metadata: async () => ({ embedded: true, pid: 88, driverVersion: '0.35.2', hostBundleId: 'com.tcode.desktop' }),
      callTool: async () => ({ text: '', images: [], isError: false, degraded: false, rawJson: '{}', action: responses.shift() }),
      uniffiDestroy() {},
    }) },
  }) });
  assert.deepEqual((await adapter.call('click', {})).action_receipt, { effect: 'partial', delivery: 'background', verification: 'pending' });
  assert.deepEqual((await adapter.call('click', {})).action_receipt, { effect: 'unverifiable', delivery: 'foreground', verification: 'pending' });
  assert.deepEqual((await adapter.call('click', {})).action_receipt, { effect: 'suspected_noop', delivery: 'background', verification: 'pending' });
  await assert.rejects(adapter.call('click', {}), error => error.code === 'failed_known' && error.safeCode === 'stale_snapshot');
  assert.equal((await adapter.call('click', {})).action_receipt.verification, 'native_confirmed');
  await assert.rejects(adapter.call('click', {}), error => error.code === 'outcome_unknown');
  await adapter.stop();
});

test('Driver adapter serializes start, stop, and a subsequent restart', async () => {
  const executable = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-lifecycle-')), 'cua-driver');
  fs.writeFileSync(executable, 'fixture');
  let starts = 0; let firstStartRelease;
  const firstStart = new Promise(resolve => { firstStartRelease = resolve; });
  const events = [];
  class Host extends BackgroundHost {
    constructor() { super(); this.number = ++starts; }
    async start() { if (this.number === 1) await firstStart; return { socketPath: `/tmp/${this.number}.sock`, pid: 90 + this.number, generation: `g${this.number}`, driverVersion: '0.35.2', contractVersion: '0.8.0' }; }
    waitForExit() { return new Promise(() => {}); }
    async stop() { events.push(`stop:${this.number}`); }
    uniffiDestroy() {}
  }
  const adapter = new McpDriverAdapter({ executable, sdkLoader: async () => ({
    EmbeddedCuaDriverHost: Host,
    CuaDriver: { connect: socket => ({
      metadata: async () => ({ embedded: true, pid: 90 + Number(socket.match(/\d+/)[0]), driverVersion: '0.35.2', hostBundleId: 'com.tcode.desktop' }),
      callTool: async () => ({ text: socket, images: [], structuredJson: JSON.stringify({ socket }), isError: false, degraded: false, rawJson: '{}' }),
      uniffiDestroy() {},
    }) },
  }) });
  const first = adapter.call('list_apps', {});
  const firstRejected = assert.rejects(first, error => error.code === 'outcome_unknown');
  const stopping = adapter.stop();
  const second = adapter.call('list_apps', {});
  firstStartRelease();
  await firstRejected;
  await stopping;
  assert.equal((await second).socket, '/tmp/2.sock');
  assert.deepEqual(events, ['stop:1']);
  await adapter.stop();
});

test('stop aborts an active call promptly and a late callback cannot revive the old generation', async () => {
  const executable = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-abort-')), 'cua-driver');
  fs.writeFileSync(executable, 'fixture');
  let starts = 0; let releaseLate; const destroyed = [];
  class Host extends BackgroundHost {
    async start() { this.number = ++starts; return { socketPath: `/tmp/abort-${this.number}.sock`, pid: 110 + this.number, generation: `abort-g${this.number}`, driverVersion: '0.35.2', contractVersion: '0.8.0' }; }
    waitForExit() { return new Promise(() => {}); }
    async stop() {}
    uniffiDestroy() {}
  }
  const adapter = new McpDriverAdapter({ executable, sdkLoader: async () => ({
    EmbeddedCuaDriverHost: Host,
    CuaDriver: { connect: socket => ({
      metadata: async () => ({ embedded: true, pid: 110 + Number(socket.match(/(\d+)\.sock$/)[1]), driverVersion: '0.35.2', hostBundleId: 'com.tcode.desktop' }),
      callTool: async (_tool, _args, options) => {
        if (socket.endsWith('1.sock')) {
          assert.equal(options?.signal, undefined, 'native cancellation can block the UI');
          await new Promise(resolve => { releaseLate = resolve; });
        }
        return { text: '', images: [], structuredJson: JSON.stringify({ socket }), isError: false, degraded: false, rawJson: '{}' };
      },
      uniffiDestroy() { destroyed.push(socket); },
    }) },
  }) });
  const oldCall = adapter.call('click', {});
  const oldRejected = assert.rejects(oldCall, error => error.code === 'outcome_unknown');
  while (!releaseLate) await new Promise(resolve => setImmediate(resolve));
  await adapter.stop();
  await oldRejected;
  assert.deepEqual(destroyed, [], 'old future is still in the SDK');
  assert.equal((await adapter.call('list_apps', {})).socket, '/tmp/abort-2.sock');
  releaseLate();
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(destroyed, ['/tmp/abort-1.sock']);
  await adapter.stop();
});

test('a dispatched SDK timeout is outcome unknown and not a known action effect', async () => {
  const executable = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-timeout-')), 'cua-driver');
  fs.writeFileSync(executable, 'fixture');
  const events = [];
  let calls = 0;
  const adapter = new McpDriverAdapter({ executable, callTimeoutMs: 15, sdkLoader: async () => ({
    EmbeddedCuaDriverHost: class extends BackgroundHost {
      async start() { return { socketPath: '/tmp/timeout.sock', pid: 121, generation: 'timeout-g', driverVersion: '0.35.2', contractVersion: '0.8.0' }; }
      waitForExit() { return new Promise(() => {}); }
      async stop() {}
      uniffiDestroy() {}
    },
    CuaDriver: { connect: () => ({
      metadata: async () => ({ embedded: true, pid: 121, driverVersion: '0.35.2', hostBundleId: 'com.tcode.desktop' }),
      callTool: async (_tool, _args, options) => {
        assert.equal(options?.signal, undefined);
        calls++;
        return new Promise(() => {});
      },
      uniffiDestroy() {},
    }) },
  }) });
  adapter.setLifecycleListener(e => events.push(e.type));
  const uncertain = error => error.code === 'outcome_unknown' && !error.evidence;
  await Promise.all([assert.rejects(adapter.call('click', {}), uncertain),
    assert.rejects(adapter.call('get_window_state', {}), uncertain)]);
  assert.equal(calls, 2);
  assert.deepEqual(events, ['ready', 'driver_timeout']);
  assert.equal(adapter.activeCalls.size, 0);
  assert.equal(adapter.connection, null);
  await adapter.stop();
});

test('an unexpected official host exit is reported and the next call gets a fresh generation', async () => {
  const executable = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-exit-')), 'cua-driver');
  fs.writeFileSync(executable, 'fixture');
  let starts = 0; const exits = new Map(); const events = [];
  class Host extends BackgroundHost {
    async start() {
      this.number = ++starts;
      return { socketPath: `/tmp/exit-${this.number}.sock`, pid: 100 + this.number, generation: `exit-g${this.number}`, driverVersion: '0.35.2', contractVersion: '0.8.0' };
    }
    waitForExit(generation) { return new Promise(resolve => exits.set(generation, resolve)); }
    async stop() {}
    uniffiDestroy() {}
  }
  const adapter = new McpDriverAdapter({ executable, sdkLoader: async () => ({
    EmbeddedCuaDriverHost: Host,
    CuaDriver: { connect: socket => ({
      metadata: async () => ({ embedded: true, pid: 100 + Number(socket.match(/(\d+)\.sock$/)[1]), driverVersion: '0.35.2', hostBundleId: 'com.tcode.desktop' }),
      callTool: async () => ({ text: '', images: [], structuredJson: JSON.stringify({ socket }), isError: false, degraded: false, rawJson: '{}' }),
      uniffiDestroy() {},
    }) },
  }) });
  adapter.setLifecycleListener(event => events.push(event));
  assert.equal((await adapter.call('list_apps', {})).socket, '/tmp/exit-1.sock');
  exits.get('exit-g1')({ generation: 'exit-g1', success: false, code: 9 });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(events.at(-1).type, 'unexpected_exit');
  assert.equal((await adapter.call('list_apps', {})).socket, '/tmp/exit-2.sock');
  assert.deepEqual(events.filter(event => event.type === 'ready').map(event => event.generation), ['exit-g1', 'exit-g2']);
  await adapter.stop();
});

test('an official driver generation event fences Broker grants and observations', () => {
  let listener;
  const broker = ready(new ComputerBroker({ runtimeRoot: fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-generation-')), driver: {
    setLifecycleListener: value => { listener = value; }, call: async () => permissions, stop: async () => {},
  } }));
  broker.grants.set('grant', {}); broker.observations.set('observation', {}); broker.captures.set('capture', {}); broker.targets.set('target', {});
  const before = broker.generation;
  listener({ type: 'ready', generation: 'official-1' });
  assert.equal(broker.generation, before + 1);
  assert.equal(broker.grants.size, 0); assert.equal(broker.observations.size, 0); assert.equal(broker.captures.size, 0); assert.equal(broker.targets.size, 0);
  broker.grants.set('grant', {});
  listener({ type: 'unexpected_exit', generation: 'official-1' });
  assert.equal(broker.generation, before + 2); assert.equal(broker.grants.size, 0); assert.equal(broker.permissions.identity_verified, false);
});

test('fixed Cua 0.34.0 contract fixtures use real upstream field names', () => {
  assert.equal(windowState034.driver_version, '0.34.0');
  assert.deepEqual(Object.keys(windowState034.window_bounds), ['x', 'y', 'width', 'height']);
  assert.equal(windowState034.screenshot_width, 1280); assert.equal(windowState034.screenshot_scale, 2);
  assert.equal(windows034.windows[0].window_id, 17); assert.deepEqual(windows034.windows[0].bounds, windowState034.window_bounds);
  assert.equal('geometry' in windowState034, false); assert.equal('coordinate_transform' in windowState034, false);
});

test('progress semantics reject menu-only or structural AX coverage', () => {
  assert.equal(observationSemantics({ elements: [
    { role: 'AXMenuBar', title: 'Application menu' },
    { role: 'AXWindow', title: 'Visual-only content' },
    { role: 'AXGroup' },
  ] }), null);
  assert.deepEqual(observationSemantics({ elements: [
    { role: 'AXWindow', title: 'Fixture' },
    { role: 'AXButton', title: 'Apply', enabled: true },
  ] }), {
    ax_state: '',
    elements: [
      { role: 'AXButton', title: 'Apply', enabled: true },
      { role: 'AXWindow', title: 'Fixture' },
    ],
  });
  const semantics = observationSemantics({ elements: [{ role: 'AXButton', title: 'Apply' }] });
  assert.equal(semanticCoverage({ elements: [{ role: 'AXButton' }], element_count: 1 }, semantics), 'unknown');
  assert.equal(semanticCoverage({ elements: [{ role: 'AXButton' }], elements_complete: true }, semantics), 'complete');
  assert.equal(semanticCoverage({ elements: [{ role: 'AXButton' }], elements_complete: true, truncated: true }, semantics), 'partial');
  assert.equal(semanticCoverage({ elements: [{ role: 'AXButton' }], elements_complete: true, nodes_pending: 2 }, semantics), 'partial');
  assert.equal(semanticCoverage({ elements: [{ role: 'AXButton' }], element_count: 2 }, semantics), 'unknown');
  assert.equal(semanticCoverage({ elements: [{ role: 'AXButton' }], truncated: true, element_count: 1 }, semantics), 'partial');
  assert.equal(semanticCoverage({ elements: [{ role: 'AXButton' }], degraded_reason: 'ax_window_unresolved' }, semantics), 'partial');
});

test('local AppKit runtime fixture records the pinned Driver image contract without private content', () => {
  assert.equal(runtimeShape034.driver_version, '0.34.0'); assert.equal(runtimeShape034.app.bundle_id, 'com.tcode.computer-fixture');
  assert.equal(runtimeShape034.state.has_image, true); assert.equal(runtimeShape034.state.screenshot_scale, 2);
  assert.equal(runtimeShape034.state.screenshot_width, runtimeShape034.window.bounds.width * 2);
  assert.equal(runtimeShape034.state.screenshot_height, runtimeShape034.window.bounds.height * 2);
  assert.equal(runtimeShape034.state.keys.includes('snapshot_id'), true); assert.equal(runtimeShape034.state.keys.includes('capture_id'), true);
  assert.equal(JSON.stringify(runtimeShape034).includes('tree_markdown":'), false);
});

test('disabled computer use blocks discovery and writes and cancels pending approval', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-toggle-'));
  let calls = 0;
  const broker = ready(new ComputerBroker({ runtimeRoot: root, enabled: false, driver: { call: async () => { calls += 1; return permissions; } } }));
  for (const operation of ['list_apps', 'observe', 'type_text']) {
    assert.equal((await broker.handle(message(broker, operation, { task_id: 'task' }))).error_code, 'computer_disabled');
  }
  assert.equal(calls, 0);
  await broker.setEnabled(true);
  const pending = broker.handle({ ...message(broker, 'type_text', { task_id: 'task', app: { bundle_id: 'fixture.app' }, text: 'text', delivery_mode: 'background' }), request_id: 'b'.repeat(32) });
  await new Promise(resolve => setImmediate(resolve));
  assert.ok(broker.publicState().pending_approval);
  await broker.setEnabled(false);
  assert.equal((await pending).error_code, 'control_revoked');
  assert.equal(broker.publicState().enabled, false);
  assert.equal(broker.publicState().pending_approval, null);
  assert.equal(broker.grants.size, 0);
});

test('the disabled broker never loads the driver, including status and task cleanup', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-off-'));
  let loads = 0;
  const driver = new McpDriverAdapter({ executable: __filename, sdkLoader: async () => { loads++; throw Error('must not load'); } });
  const broker = new ComputerBroker({ runtimeRoot: root, driver, enabled: false });
  try {
    await broker.start();
    assert.equal((await broker.refreshPermissions()).available, true);
    await broker.refreshPermissions(true);
    const result = await broker.handle(message(broker, 'end_task', { task_id: 'task', terminal_id: 'f'.repeat(32) }));
    assert.equal(result.status, 'completed_known');
    assert.equal(result.result.driver_session_ended, false);
    await assert.rejects(driver.call('check_permissions', {}), { code: 'computer_disabled' });
    assert.equal(loads, 0);
  } finally { await broker.stop(); fs.rmdirSync(path.join(root, 'computer')); fs.rmdirSync(root); }
});

test('switching off cancels stale driver starts, even across a rapid re-enable', async () => {
  let release;
  let started = 0;
  const loading = new Promise(resolve => { release = resolve; });
  const driver = new McpDriverAdapter({ executable: __filename, sdkLoader: async () => {
    await loading;
    return { EmbeddedCuaDriverHost: class { async start() { started++; throw Error('stale start'); } async stop() {} } };
  } });
  const pending = driver.call('check_permissions', {});
  const rejected = assert.rejects(pending, { code: 'computer_disabled' });
  await new Promise(resolve => setImmediate(resolve));
  driver.setEnabled(false);
  const stopped = driver.stop();
  driver.setEnabled(true);
  release();
  await rejected;
  await stopped;
  assert.equal(started, 0);
});

test('driver errors are reduced to fixed non-sensitive enums', () => {
  assert.equal(classifyDriverError({ content: [{ text: 'Screen recording permission denied for Secret Window' }] }), 'system_permission_denied');
  assert.equal(classifyDriverError({ content: [{ text: 'CGWindowListCopyWindowInfo failed' }] }), 'window_server_error');
  assert.equal(classifyDriverError({ content: [{ text: 'private unexpected detail' }] }), 'failed_known');
  assert.equal(classifyDriverError({ content: [{ text: 'Accessibility target process exited; pid not found' }] }), 'target_not_found');
});

test('computer actions fail closed, revoke invalidates grants, and audit omits content', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-'));
  const calls = [];
  const broker = new ComputerBroker({ runtimeRoot: root, driver: { call: async (tool, args) => { if (tool === 'check_permissions') return permissions; calls.push({ tool, args }); return { summary: 'ok' }; } } });
  ready(broker);
  const pending = broker.handle(message(broker, 'type_text', { task_id: 'task', app: { bundle_id: 'fixture.app' }, text: 'secret', delivery_mode: 'background' }));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(broker.publicState().status, 'waiting_for_approval'); assert.equal(calls.length, 0);
  approve(broker, 'task', 'type_text');
  let result = await pending;
  assert.equal(result.status, 'completed_known'); assert.equal(calls.length, 1);
  assert.equal(JSON.stringify(result.audit).includes('secret'), false);
  broker.revoke();
  result = await broker.handle({ ...message(broker, 'type_text', { task_id: 'task', app: { bundle_id: 'fixture.app' }, text: 'again', delivery_mode: 'background' }), request_id: 'b'.repeat(32), control_epoch: broker.epoch - 1 });
  assert.equal(result.error_code, 'control_revoked'); assert.equal(calls.length, 1);
});

test('capture is consumed before dispatch and unknown effects are never replayed', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-'));
  let calls = 0; let clickArgs;
  const broker = new ComputerBroker({ runtimeRoot: root, driver: { call: async (tool, args) => {
    if (tool === 'check_permissions') return permissions;
    calls += 1;
    if (tool === 'get_window_state') return {
      summary: 'window', capture_id: 'capture_one',
      window_bounds: { x: 0, y: 0, width: 100, height: 100 },
      screenshot_width: 100, screenshot_height: 100, screenshot_scale: 1,
      _image: fakePng(100, 100),
    };
    if (tool === 'list_windows') return { windows: [{ window_id: 1, bounds: { x: 0, y: 0, width: 100, height: 100 } }] };
    clickArgs = args;
    throw Object.assign(new Error('lost'), { code: 'outcome_unknown' });
  } } });
  ready(broker);
  const window = { window_id: '1' }; const app = { bundle_id: 'fixture.app' };
  const observation = { task_id: 'task', app, window, delivery_mode: 'background' };
  const observed = await requestAndApprove(broker, message(broker, 'observe', observation), 'task', 'observe');
  assert.equal(observed.result.capture_id, undefined); assert.equal(observed.result.capture_binding, undefined);
  const action = { ...message(broker, 'click_at', { task_id: 'task', app, window, x: 0.02, y: 0.03, coordinate_space: 'normalized', reference_width: 100, reference_height: 100, delivery_mode: 'background' }), request_id: 'c'.repeat(32) };
  const first = await requestAndApprove(broker, action, 'task', 'click_at');
  const duplicate = await broker.handle(action);
  assert.equal(first.status, 'outcome_unknown'); assert.deepEqual(duplicate, first); assert.equal(calls, 3);
  assert.equal(clickArgs.capture_id, 'capture_one');
  assert.equal(clickArgs.x, 2); assert.equal(clickArgs.y, 3);
  const retry = { ...action, request_id: 'd'.repeat(32), action_id: 'd'.repeat(32) };
  const second = await broker.handle(retry);
  assert.equal(broker.publicState().pending_approval, null);
  assert.equal(second.error_code, 'recovery_observe_required'); assert.equal(calls, 3);
});

test('pointer contract preserves delivered pixels at 1x, Retina, and resized capture scales', async () => {
  for (const [width, height, scale, hasAX, chromeOnly = false] of [[520, 452, 1, true], [1040, 904, 2, true], [780, 678, 2, true], [1040, 904, 2, false], [1568, 1100, 2, false, true]]) {
    const writes = [];
    let capture = 0;
    const bounds = { x: 496, y: 137, width: 520, height: 452 };
    const broker = ready(new ComputerBroker({ runtimeRoot: fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-pixel-contract-')),
      driver: { call: async (tool, args) => {
        if (tool === 'check_permissions') return permissions;
        if (tool === 'list_windows') return { windows: [{ window_id: 7, bounds }] };
        if (tool === 'get_window_state') {
          assert.equal(args.max_dimension, 1024);
          assert.equal(args.tree_format, 'elements');
          return {
          capture_id: `capture-${++capture}`, window_bounds: bounds,
          screenshot_width: width, screenshot_height: height, screenshot_scale: scale,
          _image: fakePng(width, height), elements: hasAX ? [{ role: 'AXButton', label: 'Item',
            frame: { x: 535, y: 326, w: 162, h: 34 }, screenshot_frame: { x: 78, y: 378, w: 324, h: 68 } }] :
            chromeOnly ? [{ role: 'AXWindow', title: 'Window' },
              { role: 'AXButton', subrole: 'AXCloseButton', label: 'Close' }] : [],
          };
        }
        writes.push({ tool, args }); return {};
      } } }));
    const payload = { task_id: 'pixels', app: { bundle_id: 'fixture.app' }, window: { window_id: 7 }, delivery_mode: 'foreground' };
    const request = (operation, args) => ({ ...message(broker, operation, args), request_id: crypto.randomBytes(16).toString('hex') });
    const observe = async () => (await requestAndApprove(broker, request('observe', payload), 'pixels', 'observe')).result;
    const first = await observe();
    assert.equal(first.text_observation_available, hasAX);
    assert.equal(first.coordinate_contract.reference_width, width);
    assert.equal(first.coordinate_contract.coordinate_space, 'normalized');
    assert.equal(first.coordinate_contract.reference_height, height);
    assert.equal(first.coordinate_contract.observation_ref, first.observation_ref);
    assert.equal(first.window_bounds, undefined);
    assert.equal(first.screenshot_scale, undefined);
    assert.equal(first.actionable_elements_available, hasAX || chromeOnly);
    if (hasAX) {
      assert.equal(first.elements[0].frame, undefined);
      assert.ok(first.elements[0].screenshot_frame);
    }
    const wrong = await requestAndApprove(broker, request('double_click', { ...payload,
      observation_id: first.observation_ref, x: 0.2308, y: 0.4558, coordinate_space: 'normalized',
      reference_width: width === 1040 ? 520 : width - 1, reference_height: height === 904 ? 452 : height,
    }), 'pixels', 'double_click');
    assert.equal(wrong.error_code, 'coordinate_contract_mismatch');
    assert.equal(writes.length, 0);
    for (const coordinate_space of ['normalized', 'pixel']) {
      const fresh = await observe();
      const result = await requestAndApprove(broker, request('double_click', { ...payload,
        observation_id: fresh.observation_ref, x: coordinate_space === 'pixel' ? width * 0.2308 : 0.2308,
        y: coordinate_space === 'pixel' ? height * 0.4558 : 0.4558,
        coordinate_space, reference_width: width, reference_height: height,
      }), 'pixels', 'double_click');
      assert.equal(result.status, 'completed_known');
      assert.equal(writes.at(-1).args.x, width * 0.2308);
      assert.equal(writes.at(-1).args.y, height * 0.4558);
      assert.equal(writes.at(-1).args.window_id, 7);
      assert.equal(writes.at(-1).args.reference_width, undefined);
    }
    const stale = first.observation_ref;
    await observe();
    const refused = await requestAndApprove(broker, request('double_click', { ...payload,
      observation_id: stale, x: 1, y: 1, coordinate_space: 'pixel', reference_width: width, reference_height: height,
    }), 'pixels', 'double_click');
    assert.equal(refused.error_code, 'stale_capture');
    assert.deepEqual(writes.map(call => call.tool), ['bring_to_front', 'double_click', 'bring_to_front', 'double_click']);
  }
});

test('known unverifiable receipt requires a fresh observation but does not halt later planning', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-unverifiable-'));
  let writes = 0;
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => {
    if (tool === 'check_permissions') return permissions;
    if (tool === 'list_apps') return { apps: [{ bundle_id: 'fixture.app', pid: 42, process_start_identity: 'start-1', running: true }] };
    if (tool === 'list_windows') return { windows: [7, 8].map(window_id => ({ pid: 42, window_id, title: 'Fixture', bounds: { x: 0, y: 0, width: 100, height: 100 }, is_on_screen: true })) };
    if (tool === 'get_window_state') return { elements: [{ element_token: 's00000001:1', label: 'Fixture' }] };
    if (tool === 'press_key') {
      writes += 1;
      return { action_receipt: { effect: 'unverifiable', delivery: 'background', verification: 'pending' } };
    }
    return {};
  } } }));
  const apps = await broker.handle(message(broker, 'list_apps', { task_id: 'task' }));
  const windows = await broker.handle({ ...message(broker, 'list_windows', { task_id: 'task', target_ref: apps.result.apps[0].target_ref }), request_id: '4'.repeat(32) });
  const targetRef = windows.result.windows[0].target_ref;
  const observed = await requestAndApprove(broker, { ...message(broker, 'observe', { task_id: 'task', target_ref: targetRef }), request_id: '5'.repeat(32) }, 'task', 'observe');
  const firstPayload = { task_id: 'task', target_ref: targetRef, observation_id: observed.result.observation_ref, key: 'escape' };
  const first = await requestAndApprove(broker, { ...message(broker, 'press_key', firstPayload), request_id: '6'.repeat(32) }, 'task', 'press_key');
  assert.equal(first.status, 'completed_known'); assert.equal(first.error_code, ''); assert.equal(first.outcome_known, true);
  assert.equal(first.result.action_receipt.verification, 'pending');
  assert.equal(broker.recovery.get('task').attempts, 0);
  const premature = await broker.handle(message(broker, 'press_key', { ...firstPayload, key: 'tab' }));
  assert.equal(premature.error_code, 'recovery_observe_required');
  assert.equal(premature.result.required_observation_target_ref, targetRef);
  assert.equal(premature.executed, false);
  await broker.handle({ ...message(broker, 'press_key', { ...firstPayload, key: 'tab' }), request_id: '1'.repeat(32) });
  const looping = await broker.handle({ ...message(broker, 'press_key', { ...firstPayload, key: 'tab' }), request_id: '2'.repeat(32) });
  assert.equal(looping.error_code, 'recovery_budget_exceeded');
  assert.equal(looping.executed, false);
  assert.equal(broker.publicState().pending_approval, null);
  assert.equal(writes, 1);
  const other = await requestAndApprove(broker, message(broker, 'observe', { task_id: 'task', target_ref: windows.result.windows[1].target_ref }), 'task', 'observe');
  assert.equal(other.status, 'rejected');
  assert.equal(other.executed, false);
  assert.equal(broker.recovery.get('task').needsObserve, true);
  const fresh = await requestAndApprove(broker, { ...message(broker, 'observe', { task_id: 'task', target_ref: targetRef }), request_id: '7'.repeat(32) }, 'task', 'observe');
  assert.equal(fresh.status, 'completed_known');
  const continued = await requestAndApprove(broker, { ...message(broker, 'press_key', { task_id: 'task', target_ref: targetRef, observation_id: fresh.result.observation_ref, key: 'tab' }), request_id: '8'.repeat(32) }, 'task', 'press_key');
  assert.equal(continued.status, 'completed_known', JSON.stringify(continued)); assert.equal(writes, 2);
  assert.equal(broker.recovery.get('task').attempts, 0);
  const restored = new ComputerBroker({ runtimeRoot: root });
  assert.deepEqual(restored.requests.get(first.action_id).result.action_receipt, first.result.action_receipt);
});

async function readLine(socket) {
  return new Promise((resolve, reject) => {
    let text = '';
    socket.on('data', chunk => { text += chunk; if (text.includes('\n')) resolve(JSON.parse(text.slice(0, text.indexOf('\n')))); });
    socket.once('error', reject); socket.once('close', () => { if (!text.includes('\n')) reject(new Error('closed')); });
  });
}

test('socket challenge is per-connection and a replayed digest is rejected', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-'));
  const broker = new ComputerBroker({ runtimeRoot: root, driver: { call: async () => ({}) } });
  try { await broker.start(); }
  catch (error) { if (error.code === 'EPERM') return t.skip('sandbox blocks Unix socket listen'); throw error; }
  const first = net.createConnection(broker.socketPath); const challenge = await readLine(first);
  const digest = crypto.createHmac('sha256', Buffer.from(broker.secret, 'hex')).update(`1:${challenge.nonce}`).digest('hex');
  first.write(JSON.stringify({ type: 'authenticate', protocol: 1, digest }) + '\n');
  assert.equal((await readLine(first)).type, 'welcome'); first.destroy();
  const replay = net.createConnection(broker.socketPath); await readLine(replay);
  replay.write(JSON.stringify({ type: 'authenticate', protocol: 1, digest }) + '\n');
  await assert.rejects(readLine(replay));
  await broker.stop();
});

test('invalid coordinates fail before dispatch and a crash leaves dispatched work unknown', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-')); const ledgerPath = path.join(root, 'ledger.jsonl');
  let calls = 0; const broker = new ComputerBroker({ runtimeRoot: root, ledgerPath, driver: { call: async () => { calls += 1; return {}; } } });
  ready(broker);
  const invalid = await broker.handle(message(broker, 'click_at', { task_id: 'task', app: { bundle_id: 'fixture.app' }, x: NaN, y: 1, delivery_mode: 'background' }));
  assert.equal(invalid.error_code, 'protocol_error'); assert.equal(calls, 0);
  fs.mkdirSync(path.dirname(ledgerPath), { recursive: true });
  fs.appendFileSync(ledgerPath, JSON.stringify({ request_id: 'f'.repeat(32), action_id: 'f'.repeat(32), task_id: 'task', operation: 'type_text', status: 'dispatching', epoch: 1, generation: 1 }) + '\n');
  const recovered = new ComputerBroker({ runtimeRoot: root, ledgerPath, driver: { call: async () => { throw new Error('must not replay'); } } });
  const response = await recovered.handle({ ...message(recovered, 'type_text', { task_id: 'task', text: 'already-dispatched' }), request_id: 'f'.repeat(32), action_id: 'f'.repeat(32) });
  assert.equal(response.status, 'outcome_unknown'); assert.equal(response.result.recovered, true);
});

test('discovery is implicit read-only but cannot authorize app actions', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-')); let calls = 0; let driverArgs;
  const broker = new ComputerBroker({ runtimeRoot: root, driver: { call: async (tool, args) => { if (tool === 'check_permissions') return permissions; calls += 1; driverArgs = args; return { apps: [] }; } } });
  ready(broker);
  const discovery = { task_id: 'task', delivery_mode: 'background' };
  const listed = await broker.handle(message(broker, 'list_apps', discovery));
  assert.equal(listed.status, 'completed_known'); assert.equal(calls, 1);
  assert.deepEqual(Object.keys(driverArgs), ['session']);
  const action = await broker.handle({ ...message(broker, 'click_element', { task_id: 'task', app: { bundle_id: 'fixture.app' }, element_id: 'x', delivery_mode: 'background' }), request_id: '9'.repeat(32) });
  assert.equal(action.error_code, 'observation_contract_required');
  assert.equal(broker.publicState().pending_approval, null); assert.equal(calls, 1);
});

test('supported task apps reject unscoped first actions instead of prompting per action', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-'));
  const broker = new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => tool === 'check_permissions' ? permissions : {} } });
  ready(broker);
  const result = await broker.handle(message(broker, 'activate_app', { task_id: 'task', app: { bundle_id: 'com.netease.163music' }, delivery_mode: 'background' }));
  assert.equal(result.error_code, 'task_authorization_required');
  assert.equal(broker.publicState().pending_approval, null);
});

test('driver arguments exclude broker identity fields and translate action schemas', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-')); const calls = [];
  const broker = new ComputerBroker({ runtimeRoot: root, driver: { call: async (tool, args) => {
    if (tool === 'check_permissions') return permissions;
    calls.push({ tool, args }); return {};
  } } });
  ready(broker);
  const base = {
    task_id: 'task', app: { bundle_id: 'fixture.app', pid: 42, process_start_identity: 'start-1' },
    window: { handle: '7', title: 'Private title' }, delivery_mode: 'background',
  };
  for (const [index, [operation, extra]] of [
    ['type_text', { text: 'value' }],
    ['scroll', { delta_y: -3 }],
  ].entries()) {
    const payload = { ...base, ...extra };
    await requestAndApprove(broker, { ...message(broker, operation, payload), request_id: String(index + 1).repeat(32) }, 'task', operation);
  }
  assert.deepEqual(calls[0], { tool: 'type_text', args: {
    session: calls[0].args.session, pid: 42, window_id: 7,
    delivery_mode: 'background', text: 'value',
  } });
  assert.deepEqual(calls[1], { tool: 'scroll', args: {
    session: calls[1].args.session, pid: 42, window_id: 7,
    delivery_mode: 'background', direction: 'up', amount: 3,
  } });
  assert.equal(JSON.stringify(calls).includes('process_start_identity'), false);
  assert.equal(JSON.stringify(calls).includes('Private title'), false);
});

test('background activation launches once and leaves a running app in the background', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-')); const calls = [];
  const broker = new ComputerBroker({ runtimeRoot: root, driver: { call: async (tool, args) => {
    if (tool === 'check_permissions') return permissions;
    calls.push({ tool, args });
    if (tool === 'list_apps') return { apps: [{ bundle_id: 'fixture.app', pid: 42, running: true, process_start_identity: 'start-42' }] };
    if (tool === 'launch_app') return { pid: 41, process_start_identity: 'start-41' };
    return {};
  } } });
  ready(broker);
  for (const [index, app] of [{ bundle_id: 'fixture.app', pid: 0 }, { bundle_id: 'fixture.app', pid: 42, process_start_identity: 'start-42' }].entries()) {
    const taskId = `task-${index}`;
    const payload = { task_id: taskId, app, delivery_mode: 'background' };
    await requestAndApprove(broker, { ...message(broker, 'activate_app', payload), request_id: String(index + 1).repeat(32) }, taskId, 'activate_app');
  }
  assert.deepEqual(calls[0], { tool: 'launch_app', args: {
    session: calls[0].args.session, bundle_id: 'fixture.app',
  } });
  assert.equal(calls[1].tool, 'list_apps');
  assert.equal(calls.some(call => call.tool === 'bring_to_front'), false);
});

test('activate_app binds the sole visible window before foreground dispatch', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-')); const calls = [];
  const broker = new ComputerBroker({ runtimeRoot: root, driver: { call: async (tool, args) => {
    if (tool === 'check_permissions') return permissions;
    calls.push({ tool, args });
    if (tool === 'list_apps') return { apps: [{ bundle_id: 'fixture.app', pid: 42, running: true, process_start_identity: 'start-42' }] };
    if (tool === 'list_windows') return { windows: [
      { pid: 42, window_id: 7, is_on_screen: true, on_current_space: true, bounds: { x: 0, y: 0, width: 520, height: 292 } },
      { pid: 99, window_id: 8, is_on_screen: true, on_current_space: true, bounds: { x: 0, y: 0, width: 100, height: 100 } },
    ] };
    return {};
  } } });
  ready(broker);
  const pending = broker.handle(message(broker, 'activate_app', {
    task_id: 'task', app: { bundle_id: 'fixture.app', pid: 42, process_start_identity: 'start-42' }, delivery_mode: 'foreground',
  }));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(broker.publicState().pending_approval.action_summary.window, '7');
  approve(broker, 'task', 'activate_app');
  assert.equal((await pending).status, 'completed_known');
  assert.deepEqual(calls.map(call => call.tool), ['list_apps', 'list_windows', 'list_apps', 'list_windows', 'bring_to_front']);
  assert.equal(calls.at(-1).args.pid, 42);
  assert.equal(calls.at(-1).args.window_id, 7);
});

test('activate_app refuses genuinely ambiguous windows with an actionable read', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-'));
  const broker = new ComputerBroker({ runtimeRoot: root, driver: { call: async (tool) => {
    if (tool === 'check_permissions') return permissions;
    if (tool === 'list_apps') return { apps: [{ bundle_id: 'fixture.app', pid: 42, running: true, process_start_identity: 'start-42' }] };
    if (tool === 'list_windows') return { windows: [7, 8].map(window_id => ({
      pid: 42, window_id, is_on_screen: true, on_current_space: true,
      bounds: { x: 0, y: 0, width: 100, height: 100 },
    })) };
    throw new Error('write must not dispatch');
  } } });
  ready(broker);
  const result = await broker.handle(message(broker, 'activate_app', {
    task_id: 'task', app: { bundle_id: 'fixture.app', pid: 42, process_start_identity: 'start-42' }, delivery_mode: 'foreground',
  }));
  assert.equal(result.status, 'failed_known');
  assert.equal(result.error_code, 'target_ambiguous');
  assert.equal(result.result.candidate_count, 2);
  assert.equal(result.result.next_operation, 'select_window_target_ref');
  assert.equal(result.result.candidates.length, 2);
  assert.equal(result.result.recovery.tool, 'computer_control');
  assert.deepEqual(result.result.recovery.candidates.map(candidate => candidate.target_ref), result.result.candidates.map(candidate => candidate.target_ref));
  assert.equal(broker.publicState().pending_approval, null);
});

test('selected A/B window persists only within the live approved process/task, never silently switches', async () => {
  for (const chosen of [7, 8]) {
    let app = { bundle_id: 'generic.app', pid: 42, process_start_identity: 'start-1' };
    let ids = [7, 8]; const writes = []; let revokeOnWindows = false; let closeOnFront = false;
    const bounds = { x: 0, y: 0, width: 50, height: 50 };
    const broker = ready(new ComputerBroker({ runtimeRoot: fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-window-selection-')), driver: { call: async (tool, args) => {
      if (tool === 'check_permissions') return permissions;
      if (tool === 'list_apps') return { apps: [app] };
      if (tool === 'list_windows') {
        if (revokeOnWindows) broker.revoke();
        return { windows: ids.map(window_id => ({ pid: 42, window_id, bounds })) };
      }
      if (tool === 'get_window_state') return { capture_id: crypto.randomBytes(8).toString('hex'), window_id: args.window_id, elements: [], window_bounds: bounds,
        screenshot_width: 100, screenshot_height: 100, _image: fakePng(100, 100) };
      if (closeOnFront && tool === 'bring_to_front') throw Object.assign(new Error('window closed'), { code: 'failed_known', safeCode: 'target_not_found' });
      writes.push({ tool, args }); return {};
    } } }));
    const intent = { task_id: 'task', text: '在选定窗口完成任务', turn_id: 'turn-human', user_message_id: 'human' };
    const proof = crypto.createHmac('sha256', Buffer.from(broker.secret, 'hex')).update(JSON.stringify(intent)).digest('hex');
    const request = (operation, args = {}) => ({ ...message(broker, operation, { task_id: 'task', task_consent_required: true,
      task_intent: intent, task_intent_proof: proof, delivery_mode: 'foreground', ...args }), request_id: crypto.randomBytes(16).toString('hex') });
    const appRef = (await broker.handle(request('list_apps'))).result.apps[0].target_ref;
    const ambiguous = await broker.handle(request('activate_app', { target_ref: appRef }));
    assert.equal(ambiguous.error_code, 'target_ambiguous'); assert.equal(writes.length, 0);
    const windowRef = ambiguous.result.candidates[chosen === 7 ? 0 : 1].target_ref;
    const observing = broker.handle(request('observe', { target_ref: windowRef }));
    await new Promise(resolve => setImmediate(resolve));
    broker.grantPending({ ...broker.publicState().pending_approval, navigation: true });
    assert.equal((await observing).status, 'completed_known');
    assert.equal((await broker.handle(request('activate_app', { target_ref: appRef }))).status, 'completed_known');
    assert.equal(writes.at(-1).args.window_id, chosen);
    assert.equal(broker.publicState().pending_approval, null);
    closeOnFront = true;
    assert.equal((await broker.handle(request('activate_app', { target_ref: windowRef }))).error_code, 'target_not_found');
    assert.equal(writes.length, 1); closeOnFront = false;
    assert.equal(broker.taskGrants.has('task'), false);
    assert.equal((await requestAndApprove(broker, request('observe', { target_ref: windowRef }), 'task', 'observe')).status, 'completed_known');
    ids = ids.filter(id => id !== chosen);
    assert.equal((await broker.handle(request('activate_app', { target_ref: appRef }))).error_code, 'target_not_found');
    assert.equal(writes.length, 1);
    ids = [7, 8]; app = { ...app, process_start_identity: 'start-2' };
    assert.equal((await broker.handle(request('activate_app', { target_ref: windowRef }))).error_code, 'target_not_found');
    assert.equal(writes.length, 1);
    app = { ...app, process_start_identity: 'start-1' };
    const changedIntent = { ...intent, turn_id: 'turn-other', user_message_id: 'other' };
    const changedProof = crypto.createHmac('sha256', Buffer.from(broker.secret, 'hex')).update(JSON.stringify(changedIntent)).digest('hex');
    assert.equal((await broker.handle(request('activate_app', { target_ref: appRef,
      task_intent: changedIntent, task_intent_proof: changedProof }))).error_code, 'task_intent_invalid');
    const scope = broker.taskGrants.get('task');
    broker.taskGrants.delete('task');
    assert.equal((await broker.handle(request('activate_app', { target_ref: appRef }))).error_code, 'target_ambiguous');
    broker.taskGrants.set('task', scope); revokeOnWindows = true;
    assert.equal((await broker.handle(request('activate_app', { target_ref: appRef }))).error_code, 'control_revoked');
    assert.equal(broker.publicState().pending_approval, null);
    assert.equal(broker.grants.size, 0);
    assert.equal((await broker.handle(request('activate_app', { target_ref: windowRef }))).error_code, 'target_not_found');
    assert.equal(writes.length, 1);
  }
});

test('foreground activation accepts one trusted hidden or cross-space window', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-hidden-window-'));
  const calls = [];
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async (tool, args) => {
    if (tool === 'check_permissions') return permissions;
    calls.push({ tool, args });
    if (tool === 'list_apps') return { apps: [{ bundle_id: 'fixture.app', pid: 42, running: true, process_start_identity: 'start-42' }] };
    if (tool === 'list_windows') return { windows: [{
      pid: 42, window_id: 7, is_on_screen: false, on_current_space: false, minimized: true,
      bounds: { x: 0, y: 0, width: 520, height: 292 },
    }] };
    return {};
  } } }));
  const request = message(broker, 'activate_app', {
    task_id: 'task', app: { bundle_id: 'fixture.app', pid: 42, process_start_identity: 'start-42' }, delivery_mode: 'foreground',
  });
  const result = await requestAndApprove(broker, request, 'task', 'activate_app');
  assert.equal(result.status, 'completed_known');
  assert.equal(calls.at(-1).tool, 'bring_to_front');
  assert.equal(calls.at(-1).args.window_id, 7);
});

test('cold launch waits boundedly for its exact window before foregrounding', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-delayed-window-'));
  let windowReads = 0;
  const calls = [];
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async (tool, args) => {
    if (tool === 'check_permissions') return permissions;
    calls.push({ tool, args });
    if (tool === 'launch_app') return { pid: 42, process_start_identity: 'start-42' };
    if (tool === 'list_windows') {
      windowReads += 1;
      return windowReads < 3 ? { windows: [] } : { windows: [{ pid: 42, window_id: 7, bounds: { x: 0, y: 0, width: 520, height: 292 } }] };
    }
    return {};
  } } }));
  const result = await requestAndApprove(broker, message(broker, 'activate_app', {
    task_id: 'task', app: { bundle_id: 'fixture.app' }, delivery_mode: 'foreground',
  }), 'task', 'activate_app');
  assert.equal(result.status, 'completed_known');
  assert.equal(windowReads, 3);
  assert.equal(calls.at(-1).tool, 'bring_to_front');
  assert.equal(calls.at(-1).args.window_id, 7);
});

test('background-only hosts never relaunch a vanished process when a raw pid is stale', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-cu-stale-bg-'));
  t.after(() => fs.rmSync(root, {recursive: true, force: true}));
  const calls = [];
  const broker = ready(new ComputerBroker({runtimeRoot: root, backgroundOnly: true,
    driver: {call: async tool => {
      if (tool === 'check_permissions') return permissions;
      calls.push(tool);
      return {apps: []};
    }}}));
  const reply = await broker.handle(message(broker, 'activate_app', {
    task_id: 'bg', delivery_mode: 'background',
    app: {bundle_id: 'fixture.app', pid: 999, process_start_identity: 'old'},
  }));
  assert.equal(reply.error_code, 'target_not_found');
  assert.equal(reply.executed, false);
  assert.equal(broker.pendingApproval, null);
  assert.deepEqual(calls, ['list_apps']);
});

test('activate_app recovers a definitely stale pid through the same approved bundle only', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-')); const calls = [];
  const broker = new ComputerBroker({ runtimeRoot: root, driver: { call: async (tool, args) => {
    if (tool === 'check_permissions') return permissions;
    calls.push({ tool, args });
    if (tool === 'list_apps') return { apps: [] };
    if (tool === 'launch_app') return { pid: 43, process_start_identity: 'start-43' };
    return {};
  } } });
  ready(broker);
  await requestAndApprove(broker, message(broker, 'activate_app', { task_id: 'task', app: { bundle_id: 'fixture.app', pid: 999, process_start_identity: 'old' }, delivery_mode: 'background' }), 'task', 'activate_app');
  assert.deepEqual(calls.map(call => call.tool), ['list_apps', 'launch_app']);
  assert.equal(calls[1].args.bundle_id, 'fixture.app');
});

test('foreground bundle activation promotes the launched pid for the next scoped observe', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-')); const calls = [];
  const broker = new ComputerBroker({ runtimeRoot: root, driver: { call: async (tool, args) => {
    if (tool === 'check_permissions') return permissions;
    calls.push({ tool, args });
    if (tool === 'launch_app') return { pid: 42, process_start_identity: 'start-42' };
    if (tool === 'list_windows') return { windows: [{ pid: 42, window_id: 7, bounds: { x: 0, y: 0, width: 520, height: 292 } }] };
    if (tool === 'get_window_state') return { summary: 'visible' };
    return {};
  } } });
  ready(broker);
  const authorization = { purpose: 'media_search_play', display_name: 'untrusted', target_label: 'untrusted', query: '山丘' };
  const first = broker.handle(message(broker, 'activate_app', {
    task_id: 'scope-task', app: { bundle_id: 'com.netease.163music' }, authorization, delivery_mode: 'foreground',
  }));
  await new Promise(resolve => setImmediate(resolve)); approve(broker, 'scope-task', 'activate_app');
  assert.equal((await first).status, 'completed_known');
  const observed = await broker.handle({ ...message(broker, 'observe', {
    task_id: 'scope-task', app: { bundle_id: 'com.netease.163music' }, window: { window_id: 7 }, delivery_mode: 'foreground',
  }), request_id: 'c'.repeat(32) });
  assert.equal(observed.status, 'completed_known');
  assert.deepEqual(calls.map(call => call.tool), ['launch_app', 'list_windows', 'bring_to_front', 'get_window_state']);
  assert.equal(calls[2].args.pid, 42);
  assert.equal(calls[3].args.pid, 42);
});

test('installed discovery reference gains verified process identity after foreground activation', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-installed-ref-'));
  const calls = [];
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async (tool, args) => {
    if (tool === 'check_permissions') return permissions;
    calls.push({ tool, args });
    if (tool === 'list_apps') return { apps: [{ bundle_id: 'fixture.app', name: 'Fixture', running: false }] };
    if (tool === 'launch_app') return { pid: 42, process_start_identity: 'start-42', launch_state: { window_ready: false } };
    if (tool === 'list_windows') return { windows: [
      { pid: 42, window_id: 7, bounds: { x: 0, y: 0, width: 520, height: 292 } },
      { pid: 43, window_id: 8, bounds: { x: 0, y: 0, width: 520, height: 292 } },
    ] };
    if (tool === 'get_window_state') return { summary: 'visible' };
    return {};
  } } }));
  let sequence = 0;
  const request = (operation, payload) => ({ ...message(broker, operation, { task_id: 'task', ...payload }), request_id: (++sequence).toString(16).padStart(32, '0') });
  const discovered = await broker.handle(request('list_apps', { query: 'Fixture' }));
  const target_ref = discovered.result.apps[0].target_ref;
  const activated = await requestAndApprove(broker, request('activate_app', { target_ref, delivery_mode: 'foreground' }), 'task', 'activate_app');
  assert.equal(activated.status, 'completed_known');
  assert.equal(activated.result.launch_state.window_ready, true);
  assert.match(activated.result.window_target_ref, /^target_/);
  const windows = await broker.handle(request('list_windows', { target_ref }));
  assert.equal(windows.result.windows.length, 1);
  assert.equal(calls.at(-1).args.pid, 42);
  assert.equal(windows.result.windows[0].target_ref, activated.result.window_target_ref);
  const observed = await requestAndApprove(broker, request('observe', { target_ref: windows.result.windows[0].target_ref }), 'task', 'observe');
  assert.equal(observed.status, 'completed_known');
  assert.equal(calls.at(-1).args.pid, 42);
  assert.equal(calls.at(-1).args.window_id, 7);
  assert.equal((await broker.handle(request('observe', { target_ref }))).error_code, 'target_kind_mismatch');
  assert.equal((await broker.handle(request('list_windows', { target_ref, task_id: 'other-task' }))).error_code, 'target_not_found');
});

test('known foreground verification failure does not report activation complete', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-')); const calls = [];
  const broker = new ComputerBroker({ runtimeRoot: root, driver: { call: async (tool, args) => {
    if (tool === 'check_permissions') return permissions;
    calls.push({ tool, args });
    if (tool === 'launch_app') return { pid: 42, process_start_identity: 'start-42' };
    if (tool === 'list_windows') return { windows: [{ pid: 42, window_id: 7, bounds: { x: 0, y: 0, width: 520, height: 292 } }] };
    if (tool === 'bring_to_front') throw Object.assign(new Error('not confirmed'), { code: 'failed_known', safeCode: 'failed_known' });
    if (tool === 'get_window_state') return { summary: 'visible' };
    return {};
  } } });
  ready(broker);
  const authorization = { purpose: 'media_search_play', display_name: 'untrusted', target_label: 'untrusted', query: '山丘' };
  const first = broker.handle(message(broker, 'activate_app', {
    task_id: 'scope-task', app: { bundle_id: 'com.netease.163music' }, authorization, delivery_mode: 'foreground',
  }));
  await new Promise(resolve => setImmediate(resolve)); approve(broker, 'scope-task', 'activate_app');
  const activated = await first;
  assert.equal(activated.status, 'failed_known');
  assert.equal(activated.error_code, 'failed_known');
  assert.equal(broker.taskGrants.has('scope-task'), false);
});

test('task authorization cannot start on a write without an observation', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-'));
  const broker = new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => tool === 'check_permissions' ? permissions : {} } });
  ready(broker);
  const result = await broker.handle(message(broker, 'press_key', {
    task_id: 'scope-task', app: { bundle_id: 'com.netease.163music' }, key: 'f', modifiers: ['cmd'], delivery_mode: 'foreground',
    authorization: { purpose: 'media_search_play', display_name: 'untrusted', target_label: 'untrusted', query: '山丘' },
  }));
  assert.equal(result.error_code, 'task_authorization_required');
  assert.equal(broker.publicState().pending_approval, null);
});

test('app-bound operations never prompt against an unbound discovered target', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-'));
  const broker = new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => tool === 'check_permissions' ? permissions : {} } });
  ready(broker);
  const result = await broker.handle(message(broker, 'click_at', { task_id: 'task', x: 10, y: 20, coordinate_space: 'pixel', reference_width: 100, reference_height: 100, delivery_mode: 'foreground' }));
  assert.equal(result.error_code, 'target_not_found');
  assert.equal(broker.publicState().pending_approval, null);
});

test('stale pid recovery keeps the approved task scope for a fresh foreground observe', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-')); const calls = [];
  const broker = new ComputerBroker({ runtimeRoot: root, driver: { call: async (tool, args) => {
    if (tool === 'check_permissions') return permissions;
    calls.push({ tool, args });
    if (tool === 'list_apps') return { apps: [] };
    if (tool === 'launch_app') return { pid: 42, process_start_identity: 'start-42' };
    if (tool === 'list_windows') return { windows: [{ pid: 42, window_id: 7, bounds: { x: 0, y: 0, width: 520, height: 292 } }] };
    if (tool === 'get_window_state') return { summary: 'fresh window' };
    return {};
  } } });
  ready(broker);
  const authorization = { purpose: 'media_search_play', display_name: 'untrusted', target_label: 'untrusted', query: '山丘' };
  const first = broker.handle(message(broker, 'activate_app', {
    task_id: 'scope-task', app: { bundle_id: 'com.netease.163music', pid: 999, process_start_identity: 'old-start' },
    authorization, delivery_mode: 'foreground',
  }));
  await new Promise(resolve => setImmediate(resolve)); approve(broker, 'scope-task', 'activate_app');
  assert.equal((await first).status, 'completed_known');
  const observed = await broker.handle({ ...message(broker, 'observe', {
    task_id: 'scope-task', delivery_mode: 'foreground',
  }), request_id: 'b'.repeat(32) });
  assert.equal(observed.status, 'completed_known');
  assert.equal(broker.publicState().pending_approval, null);
  assert.deepEqual(calls.map(call => call.tool), ['list_apps', 'launch_app', 'list_windows', 'bring_to_front', 'list_windows', 'get_window_state']);
  assert.equal(calls[5].args.pid, 42);
});

test('press_key normalizes a chord to the driver key and modifiers schema', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-')); const calls = [];
  const broker = new ComputerBroker({ runtimeRoot: root, driver: { call: async (tool, args) => {
    if (tool === 'check_permissions') return permissions;
    calls.push({ tool, args }); return {};
  } } });
  ready(broker);
  const payload = { task_id: 'task', app: { bundle_id: 'fixture.app', pid: 42 }, window: { window_id: 7 }, key: 'cmd+f', delivery_mode: 'foreground' };
  await requestAndApprove(broker, { ...message(broker, 'press_key', payload), request_id: 'a'.repeat(32) }, 'task', 'press_key');
  assert.equal(calls[0].tool, 'bring_to_front');
  assert.deepEqual(calls[1], { tool: 'press_key', args: {
    session: calls[1].args.session, pid: 42, window_id: 7,
    delivery_mode: 'foreground', key: 'f', modifiers: ['cmd'],
  } });
});

test('press_key preserves explicit modifiers from the public tool schema and approval summary', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-')); const calls = [];
  const broker = new ComputerBroker({ runtimeRoot: root, driver: { call: async (tool, args) => {
    if (tool === 'check_permissions') return permissions;
    calls.push({ tool, args }); return {};
  } } });
  ready(broker);
  const payload = { task_id: 'task', app: { bundle_id: 'fixture.app', pid: 42 }, window: { window_id: 7 }, key: 'f', modifiers: ['cmd'], delivery_mode: 'background' };
  const pending = broker.handle({ ...message(broker, 'press_key', payload), request_id: 'b'.repeat(32) });
  await new Promise(resolve => setImmediate(resolve));
  const state = broker.publicState();
  assert.deepEqual(state.pending_approval.action_summary.modifiers, ['cmd']);
  broker.grantPending({ task_id: 'task', operation: 'press_key', approval_id: state.pending_approval.approval_id, parameter_digest: state.pending_approval.parameter_digest });
  await pending;
  assert.deepEqual(calls[0].args.modifiers, ['cmd']);
  assert.equal(calls[0].args.key, 'f');
});

test('legacy task scope reuses reads/text but unknown controls and coordinates need exact approval', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-')); const calls = [];
  const broker = new ComputerBroker({ runtimeRoot: root, driver: { call: async (tool, args) => {
    if (tool === 'check_permissions') return permissions;
    calls.push({ tool, args });
    if (tool === 'list_apps') return { apps: [{ bundle_id: 'com.netease.163music', pid: 42, process_start_identity: 'start-1', running: true }] };
    if (tool === 'list_windows') return { windows: [{ pid: 42, window_id: 7, is_on_screen: true, on_current_space: true, bounds: { x: 0, y: 0, width: 50, height: 50 } }] };
    if (tool === 'launch_app') return { pid: 42, process_start_identity: 'start-1' };
    return tool === 'get_window_state' ? { capture_id: 'cap', elements: [{ id: 'result-row' }], window_bounds: { x: 0, y: 0, width: 50, height: 50 }, screenshot_width: 100, screenshot_height: 100, screenshot_scale: 2, _image: fakePng(100, 100) } : {};
  } } });
  ready(broker);
  const app = { bundle_id: 'com.netease.163music', process_start_identity: 'start-1' };
  const authorization = { purpose: 'media_search_play', display_name: '网易云音乐', target_label: '中搜索并播放《山丘》', query: '山丘' };
  const discovered = await broker.handle({ ...message(broker, 'list_apps', { task_id: 'scope-task' }), request_id: '0f'.repeat(16) });
  const taskTargetRef = discovered.result.apps[0].target_ref;
  const firstPromise = broker.handle(message(broker, 'activate_app', { task_id: 'scope-task', target_ref: taskTargetRef, authorization, delivery_mode: 'background' }));
  await new Promise(resolve => setImmediate(resolve));
  const approval = broker.publicState().pending_approval;
  assert.match(approval.action_summary.title, /网易云音乐.*山丘/);
  approve(broker, 'scope-task', 'activate_app');
  const activated = await firstPromise;
  assert.equal(activated.status, 'completed_known');
  const windows = await broker.handle({ ...message(broker, 'list_windows', { task_id: 'scope-task', target_ref: taskTargetRef, delivery_mode: 'background' }), request_id: 'af'.repeat(16) });
  const windowTargetRef = windows.result.windows[0].target_ref;
  const exactAction = request => requestAndApprove(broker, request, 'scope-task', request.operation);
  const observation = await broker.handle({ ...message(broker, 'observe', { task_id: 'scope-task', target_ref: windowTargetRef, delivery_mode: 'background' }), request_id: 'b'.repeat(32) });
  assert.equal(observation.status, 'completed_known');
  assert.equal(calls.at(-1).args.window_id, 7);
  assert.equal(broker.publicState().pending_approval, null);
  const typed = await broker.handle({ ...message(broker, 'type_text', { task_id: 'scope-task', app, window: { window_id: 7 }, text: '山丘', delivery_mode: 'background' }), request_id: 'c'.repeat(32) });
  assert.equal(typed.status, 'completed_known');
  assert.equal(broker.publicState().pending_approval, null);
  const beforeClick = await broker.handle({ ...message(broker, 'observe', { task_id: 'scope-task', target_ref: windowTargetRef, delivery_mode: 'background' }), request_id: 'd'.repeat(32) });
  assert.equal(beforeClick.status, 'completed_known');
  assert.equal(beforeClick.result.target_ref, windowTargetRef);
  assert.match(beforeClick.result.observation_ref, /^obs_[a-f0-9]{32}$/);
  const clicked = await exactAction({ ...message(broker, 'click_element', { task_id: 'scope-task', target_ref: beforeClick.result.target_ref, observation_id: beforeClick.result.observation_ref, element_id: 'result-row', delivery_mode: 'background' }), request_id: 'e'.repeat(32) });
  assert.equal(clicked.status, 'completed_known', JSON.stringify(clicked));
  assert.equal(clicked.result.target_ref, beforeClick.result.target_ref);
  assert.equal(clicked.audit.target_ref, beforeClick.result.target_ref);
  assert.equal(broker.publicState().pending_approval, null);
  const beforeDouble = await broker.handle({ ...message(broker, 'observe', { task_id: 'scope-task', app, window: { window_id: 7 }, delivery_mode: 'background' }), request_id: '1'.repeat(32) });
  assert.equal(beforeDouble.status, 'completed_known');
  const doubled = await exactAction({ ...message(broker, 'double_click', { task_id: 'scope-task', app, window: { window_id: 7 }, observation_id: beforeDouble.result.observation_ref, element_id: 'result-row', delivery_mode: 'background' }), request_id: '2'.repeat(32) });
  assert.equal(doubled.status, 'completed_known');
  assert.equal(calls.at(-1).tool, 'double_click');
  assert.equal(calls.at(-1).args.element_token, 'result-row');
  const beforeCoordinateDouble = await broker.handle({ ...message(broker, 'observe', { task_id: 'scope-task', app, window: { window_id: 7 }, delivery_mode: 'background' }), request_id: '3'.repeat(32) });
  assert.equal(beforeCoordinateDouble.status, 'completed_known');
  const coordinateDouble = await exactAction({ ...message(broker, 'double_click', { task_id: 'scope-task', app, x: 12, y: 14, coordinate_space: 'pixel', reference_width: 100, reference_height: 100, delivery_mode: 'background' }), request_id: '4'.repeat(32) });
  assert.equal(coordinateDouble.status, 'completed_known');
  assert.equal(calls.at(-1).tool, 'double_click');
  // Dedicated Cua double_click validates against the Host capture but its
  // upstream schema accepts coordinates, not capture_id.
  assert.equal(calls.at(-1).args.capture_id, undefined);
  assert.equal(calls.at(-1).args.x, 12);
  assert.equal(calls.at(-1).args.y, 14);
  assert.equal(calls.at(-1).args.element_token, undefined);
  const beforeRight = await broker.handle({ ...message(broker, 'observe', { task_id: 'scope-task', app, window: { window_id: 7 }, delivery_mode: 'background' }), request_id: '67'.repeat(16) });
  const right = await exactAction({ ...message(broker, 'right_click', { task_id: 'scope-task', app, window: { window_id: 7 }, observation_id: beforeRight.result.observation_ref, element_id: 'result-row', delivery_mode: 'background' }), request_id: '78'.repeat(16) });
  assert.equal(right.status, 'completed_known');
  assert.equal(calls.at(-1).tool, 'right_click');
  assert.equal(calls.at(-1).args.element_token, 'result-row');
  assert.equal(calls.at(-1).args.capture_id, undefined);
  const beforeMenu = await broker.handle({ ...message(broker, 'observe', { task_id: 'scope-task', app, window: { window_id: 7 }, delivery_mode: 'background' }), request_id: '89'.repeat(16) });
  const menu = await exactAction({ ...message(broker, 'open_menu', { task_id: 'scope-task', app, window: { window_id: 7 }, observation_id: beforeMenu.result.observation_ref, element_id: 'result-row', delivery_mode: 'background' }), request_id: 'ab'.repeat(16) });
  assert.equal(menu.status, 'completed_known');
  assert.equal(calls.at(-1).tool, 'right_click');
  assert.equal(calls.at(-1).args.element_token, 'result-row');
  assert.equal(calls.at(-1).args.action, undefined);
  const beforeSelect = await broker.handle({ ...message(broker, 'observe', { task_id: 'scope-task', app, window: { window_id: 7 }, delivery_mode: 'background' }), request_id: 'bc'.repeat(16) });
  const selected = await exactAction({ ...message(broker, 'select_option', { task_id: 'scope-task', app, window: { window_id: 7 }, observation_id: beforeSelect.result.observation_ref, element_id: 'result-row', delivery_mode: 'background' }), request_id: 'cd'.repeat(16) });
  assert.equal(selected.status, 'completed_known');
  assert.equal(calls.at(-1).tool, 'click');
  assert.equal(calls.at(-1).args.action, 'pick');
  assert.equal((await broker.handle({ ...message(broker, 'observe', { task_id: 'scope-task', app, window: { window_id: 7 }, delivery_mode: 'background' }), request_id: '5'.repeat(32) })).status, 'completed_known');
  const coordinateClick = await exactAction({ ...message(broker, 'click_at', { task_id: 'scope-task', app, x: 12, y: 14, coordinate_space: 'pixel', reference_width: 100, reference_height: 100, count: 2, delivery_mode: 'background' }), request_id: 'f'.repeat(32) });
  assert.equal(coordinateClick.status, 'completed_known');
  assert.equal(calls.at(-1).args.capture_id, 'cap');
  assert.equal(calls.at(-1).args.window_id, 7);
  assert.equal(calls.at(-1).args.count, 2);
  assert.equal(broker.publicState().pending_approval, null);
  const skippedObservation = await broker.handle({ ...message(broker, 'type_text', { task_id: 'scope-task', app, window: { window_id: 7 }, text: '山丘', delivery_mode: 'background' }), request_id: '9'.repeat(32) });
  assert.equal(skippedObservation.error_code, 'recovery_observe_required');
  assert.equal(broker.publicState().pending_approval, null);
  broker.revoke();
  const stale = await broker.handle({ ...message(broker, 'press_key', { task_id: 'scope-task', app, key: 'return', delivery_mode: 'background' }), request_id: '0'.repeat(32), control_epoch: broker.epoch - 1 });
  assert.equal(stale.error_code, 'control_revoked');
});

test('generic task consent reuses exact controls for arbitrary apps and fails closed at boundaries', async () => {
  for (const bundle of ['org.example.editor', 'org.example.other-app']) {
    let writes = 0;
    const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-generic-consent-'));
    const app = { bundle_id: bundle, name: 'Example editor', pid: 42, process_start_identity: 'start-1' };
    let elements = [
      { element_token: 's1:1', label: 'Item', enabled: true },
      { element_token: 's1:2', label: 'Query', enabled: true },
      { element_token: 's1:3', label: '发送', enabled: true },
    ];
    const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => {
      if (tool === 'check_permissions') return permissions;
      if (tool === 'list_apps') return { apps: [app] };
      if (tool === 'get_window_state') return { elements };
      writes += 1; return {};
    } } }));
    const payload = { task_id: 'generic', app, window: { window_id: 7 }, delivery_mode: 'foreground' };
    const request = (operation, args) => ({ ...message(broker, operation, args), request_id: crypto.randomBytes(16).toString('hex') });
    const authorization = { purpose: 'app_task', target_label: '检查选项并输入指定查询', controls: [
      { label: 'Item', operations: ['double_click', 'right_click', 'open_menu', 'select_option'] },
      { label: 'Query', operations: ['set_value', 'type_text'], text: 'bounded query' },
      { label: '发送', operations: ['click_element'] },
    ] };
    const unscoped = await broker.handle(request('observe', { ...payload, task_consent_required: true }));
    assert.equal(unscoped.error_code, 'task_intent_required');
    assert.equal(broker.publicState().pending_approval, null);
    assert.equal(writes, 0);
    const first = broker.handle(request('observe', { ...payload, authorization }));
    await new Promise(resolve => setImmediate(resolve));
    assert.match(broker.publicState().pending_approval.action_summary.title, /Example editor/);
    assert.match(broker.publicState().pending_approval.action_summary.allowed, /bounded query/);
    approve(broker, 'generic', 'observe'); await first;
    assert.equal(broker.taskGrants.get('generic').window_handle, '7');
    const observe = async () => {
      const response = await broker.handle(request('observe', payload));
      assert.equal(response.status, 'completed_known');
      assert.equal(broker.publicState().pending_approval, null);
      return response.result.observation_ref;
    };
    for (const operation of ['double_click', 'right_click', 'open_menu', 'select_option', 'set_value', 'type_text']) {
      const observation_id = await observe();
      const input = ['set_value', 'type_text'].includes(operation);
      const response = await broker.handle(request(operation, { ...payload, observation_id,
        element_id: input ? 's1:2' : 's1:1', ...(input ? { text: 'bounded query' } : {}) }));
      assert.equal(response.status, 'completed_known', operation);
      assert.equal(broker.publicState().pending_approval, null);
    }
    assert.equal(writes, 6);
    const rejectBoundary = async (operation, extra) => {
      const observation_id = await observe();
      const before = writes;
      const pending = broker.handle(request(operation, { ...payload, ...(operation === 'observe' ? {} : { observation_id }), ...extra }));
      await new Promise(resolve => setImmediate(resolve));
      assert.ok(broker.publicState().pending_approval, JSON.stringify(extra));
      assert.equal(writes, before);
      const approval = broker.publicState().pending_approval;
      broker.rejectPending({ approval_id: approval.approval_id, parameter_digest: approval.parameter_digest });
      await pending;
    };
    await rejectBoundary('set_value', { element_id: 's1:2', text: 'different query' });
    await rejectBoundary('click_element', { element_id: 's1:3' });
    await rejectBoundary('press_key', { key: 'return' });
    await rejectBoundary('observe', { window: { window_id: 8 } });
    await rejectBoundary('observe', { app: { ...app, bundle_id: 'outside.app' } });
    await rejectBoundary('observe', { app: { ...app, process_start_identity: 'start-2' } });
    await rejectBoundary('observe', { app: { ...app, pid: 43 } });
    await rejectBoundary('observe', { delivery_mode: 'background' });
    await rejectBoundary('observe', { task_id: 'different-task' });
    elements = [...elements, { element_token: 's1:4', label: 'Item', enabled: true }];
    await rejectBoundary('double_click', { element_id: 's1:1' });
    await broker.handle(request('end_task', { task_id: 'generic', terminal_id: 'done' }));
    assert.equal(broker.taskGrants.size, 0);
    assert.equal(broker.observations.size, 0);
  }
});

test('task scope does not cross task, app, process identity, mode, or bounded query', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-'));
  const broker = new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => {
    if (tool === 'check_permissions') return permissions;
    if (tool === 'launch_app') return { pid: 42, process_start_identity: 'start-1' };
    return {};
  } } });
  ready(broker);
  const app = { bundle_id: 'com.netease.163music', process_start_identity: 'start-1' };
  const authorization = { purpose: 'media_search_play', display_name: '网易云音乐', target_label: '中搜索并播放《山丘》', query: '山丘' };
  const observationId = `obs_${'1'.repeat(32)}`;
  const first = broker.handle(message(broker, 'activate_app', { task_id: 'scope-task', app, authorization, delivery_mode: 'background' }));
  await new Promise(resolve => setImmediate(resolve)); approve(broker, 'scope-task', 'activate_app'); await first;
  const crossTask = await broker.handle({ ...message(broker, 'type_text', { task_id: 'other-task', app, observation_id: observationId, text: '山丘', delivery_mode: 'background' }), request_id: '1'.repeat(32) });
  assert.equal(crossTask.error_code, 'task_authorization_required');
  assert.equal(broker.publicState().pending_approval, null);
  for (const [index, payload] of [
    { task_id: 'scope-task', app: { ...app, bundle_id: 'other.app' }, observation_id: observationId, text: '山丘', delivery_mode: 'background' },
    { task_id: 'scope-task', app: { ...app, process_start_identity: 'start-2' }, observation_id: observationId, text: '山丘', delivery_mode: 'background' },
    { task_id: 'scope-task', app, observation_id: observationId, text: '购买会员', delivery_mode: 'background' },
    { task_id: 'scope-task', app, observation_id: observationId, text: '山丘', delivery_mode: 'foreground' },
  ].entries()) {
    const pending = broker.handle({ ...message(broker, 'type_text', payload), request_id: String(index + 2).repeat(32) });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(broker.publicState().status, 'waiting_for_approval');
    broker.rejectPending({ approval_id: broker.publicState().pending_approval.approval_id, parameter_digest: broker.publicState().pending_approval.parameter_digest });
    await pending;
  }
});

test('document scope canonicalizes one root, covers Finder and Preview once, and rejects outside paths', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-'));
  const fixtureRoot = path.join(root, 'fixtures'); fs.mkdirSync(fixtureRoot);
  const fixture = path.join(fixtureRoot, 'acceptance.pdf'); fs.writeFileSync(fixture, 'safe fixture');
  const outside = path.join(root, 'private.pdf'); fs.writeFileSync(outside, 'outside');
  const calls = [];
  const broker = new ComputerBroker({ runtimeRoot: path.join(root, 'runtime'), driver: { call: async (tool, args) => {
    if (tool === 'check_permissions') return permissions;
    calls.push({ tool, args });
    if (tool === 'launch_app') return {
      pid: args.bundle_id === 'com.apple.finder' ? 41 : 42,
      process_start_identity: args.bundle_id === 'com.apple.finder' ? 'finder-1' : 'preview-1',
    };
    return tool === 'get_window_state' ? { capture_id: `cap-${calls.length}`, geometry: { x: 0, y: 0, width: 50, height: 50 }, display: { id: 'd', scale: 2 }, coordinate_transform: { source: 'capture_pixels', target: 'screen_points' } } : {};
  } } });
  ready(broker);
  const finder = { bundle_id: 'com.apple.finder', pid: 41, process_start_identity: 'finder-1' };
  const preview = { bundle_id: 'com.apple.Preview', pid: 42, process_start_identity: 'preview-1' };
  const authorization = { purpose: 'local_document_read', display_name: 'untrusted', target_label: 'untrusted', file_root: fixtureRoot, file_path: fixture };
  const first = broker.handle(message(broker, 'activate_app', { task_id: 'doc-task', app: finder, authorization, delivery_mode: 'background' }));
  await new Promise(resolve => setImmediate(resolve));
  const summary = broker.publicState().pending_approval.action_summary;
  assert.match(summary.title, /Finder.*预览.*acceptance\.pdf/);
  assert.equal(summary.title.includes('untrusted'), false);
  approve(broker, 'doc-task', 'activate_app'); assert.equal((await first).status, 'completed_known');
  const previewActivation = await broker.handle({ ...message(broker, 'activate_app', { task_id: 'doc-task', app: preview, delivery_mode: 'background' }), request_id: '7'.repeat(32) });
  assert.equal(previewActivation.status, 'completed_known');
  assert.equal(broker.publicState().pending_approval, null);
  await broker.handle({ ...message(broker, 'observe', { task_id: 'doc-task', app: finder, window: { window_id: 4 }, delivery_mode: 'background' }), request_id: '8'.repeat(32) });
  const denied = broker.handle({ ...message(broker, 'type_text', { task_id: 'doc-task', app: finder, window: { window_id: 4 }, text: outside, delivery_mode: 'background' }), request_id: '9'.repeat(32) });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(broker.publicState().status, 'waiting_for_approval');
  broker.rejectPending({ approval_id: broker.publicState().pending_approval.approval_id, parameter_digest: broker.publicState().pending_approval.parameter_digest });
  assert.equal((await denied).error_code, 'approval_denied');
});

test('message scope binds recipient and body, then requires one exact send approval and cannot resend', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-')); let capture = 0;
  const broker = new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => {
    if (tool === 'check_permissions') return permissions;
    if (tool === 'launch_app') return { pid: 42, process_start_identity: 'wx-1' };
    return tool === 'get_window_state' ? { capture_id: `wx-${++capture}`, elements: [{ id: 'unique-human-contact' }], geometry: { x: 0, y: 0, width: 50, height: 50 }, display: { id: 'd', scale: 2 }, coordinate_transform: { source: 'capture_pixels', target: 'screen_points' } } : {};
  } } });
  ready(broker);
  const app = { bundle_id: 'com.tencent.xinWeChat', process_start_identity: 'wx-1' };
  const window = { window_id: 9 };
  const authorization = { purpose: 'direct_message_send', display_name: 'untrusted', target_label: 'untrusted', recipient: '宝贝', message_text: '你好' };
  const first = broker.handle(message(broker, 'activate_app', { task_id: 'wx-task', app, authorization, delivery_mode: 'background' }));
  await new Promise(resolve => setImmediate(resolve));
  assert.match(broker.publicState().pending_approval.action_summary.title, /微信.*宝贝.*你好/);
  approve(broker, 'wx-task', 'activate_app'); await first;
  const observe = async requestId => broker.handle({ ...message(broker, 'observe', { task_id: 'wx-task', app, window, delivery_mode: 'background' }), request_id: requestId.repeat(32) });
  await observe('1');
  assert.equal((await broker.handle({ ...message(broker, 'type_text', { task_id: 'wx-task', app, window, text: '宝贝', delivery_mode: 'background' }), request_id: '2'.repeat(32) })).status, 'completed_known');
  const contactObservation = await observe('3');
  assert.equal((await requestAndApprove(broker, { ...message(broker, 'click_element', { task_id: 'wx-task', app, window, observation_id: contactObservation.result.observation_ref, element_id: 'unique-human-contact', delivery_mode: 'background' }), request_id: '4'.repeat(32) }, 'wx-task', 'click_element')).status, 'completed_known');
  await observe('5');
  assert.equal((await broker.handle({ ...message(broker, 'type_text', { task_id: 'wx-task', app, window, text: '你好', delivery_mode: 'background' }), request_id: '6'.repeat(32) })).status, 'completed_known');
  await observe('7');
  const send = broker.handle({ ...message(broker, 'press_key', { task_id: 'wx-task', app, window, key: 'return', delivery_mode: 'background' }), request_id: '8'.repeat(32) });
  await new Promise(resolve => setImmediate(resolve));
  const pending = broker.publicState().pending_approval;
  assert.match(pending.action_summary.screenshot, /宝贝/);
  assert.equal(pending.action_summary.message_text, '你好');
  approve(broker, 'wx-task', 'press_key');
  assert.equal((await send).status, 'completed_known');
  assert.equal((await broker.handle({ ...message(broker, 'press_key', { task_id: 'wx-task', app, window, key: 'return', delivery_mode: 'background' }), request_id: '9'.repeat(32) })).error_code, 'message_already_sent');
});

test('phone Agent needs a new host grant and only sees its own approved frame', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-phone-control-'));
  const app = { bundle_id: 'fixture.app', name: 'Test window', pid: 42, process_start_identity: 'test-1' };
  const broker = ready(new ComputerBroker({runtimeRoot: root, driver: {call: async tool => {
    if (tool === 'check_permissions') return permissions;
    if (tool === 'list_apps') return {apps: [app]};
    if (tool === 'list_windows') return {windows: [{pid: 42, window_id: 7}]};
    assert.equal(tool, 'get_window_state');
    return {
      capture_id: 'phone-image', _image: {mime_type: 'image/png', data: fakePng(100, 100).data}, elements: [],
      geometry: {x:0, y:0, width:100, height:100}, display:{id:'test-1',scale:2},
      coordinate_transform: {source:'capture_pixels',target:'screen_points'},
      screenshot_width:100, screenshot_height:100, screenshot_scale:1,
    };
  }}}));
  t.after(async () => { await broker.stop(); fs.rmSync(root, {recursive:true, force:true}); });
  const intent = {phone:'Android', phone_preview:true, task_id:'test-task', text:'查看测试窗口',
    turn_id:'turn-example', user_message_id:'example'};
  const proof = crypto.createHmac('sha256', Buffer.from(broker.secret, 'hex')).update(JSON.stringify(intent)).digest('hex');
  const request = (op, args={}) => broker.handle({...message(broker, op, {task_id:intent.task_id,
    ...args}), request_id:crypto.randomBytes(16).toString('hex')});
  const apps = await request('list_apps');
  const windows = await request('list_windows', {target_ref:apps.result.apps[0].target_ref});
  const panel = await request('status', {phone_turn:intent.turn_id});
  assert.equal(panel.result.frame, '');
  const read = request('observe', {target_ref:windows.result.windows[0].target_ref, task_intent:intent,
    task_intent_proof:proof, screenshot_service:'test', delivery_mode:'background'});
  await new Promise(resolve => setImmediate(resolve));
  const grant = broker.publicState().pending_approval;
  assert.ok(grant);
  assert.match(JSON.stringify(grant.action_summary), /手机/);
  assert.equal(grant.action_summary.phone_initiated, true);
  assert.equal(grant.action_summary.background_only, true);
  assert.equal(grant.action_summary.phone_preview, true);
  assert.equal(grant.action_summary.remember_app_proposal, false);
  broker.grantPending({...grant, duration:'task', remember_app:true, allow_foreground:true});
  const result = await read;
  assert.equal(result.status, 'completed_known', result.error_code);
  assert.equal(broker.taskGrants.get(intent.task_id).allow_foreground, false);
  assert.equal(broker.appPolicies.size, 0);
  const frame = async turn => (await request('status', {phone_turn:turn})).result.frame;
  assert.equal(await frame('turn-stale'), '');
  assert.equal(await frame(intent.turn_id), result.result.model_image.sha256);
  broker.revoke();
  assert.equal(await frame(intent.turn_id), '');
});

test('observed images use private files and revoke removes them', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-'));
  const png = fakePng(100, 100).data;
  const broker = new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => tool === 'check_permissions' ? permissions : ({
    capture_id: 'capture_image', _image: { mime_type: 'image/png', data: png },
    elements: [{ role: 'AXTextField', title: 'fixture query' }, { role: 'AXMenuItem', title: 'Private Recent Item' }],
    tree_markdown: 'Private Recent Item',
    geometry: { x: 0, y: 0, width: 100, height: 100 },
    display: { id: 'display-1', scale: 2 },
    coordinate_transform: { source: 'capture_pixels', target: 'screen_points' },
    screenshot_width: 100, screenshot_height: 100, screenshot_scale: 1,
  }) } });
  ready(broker);
  const observation = { task_id: 'task', app: { bundle_id: 'fixture.app' }, window: { window_id: '1' }, delivery_mode: 'background' };
  const result = await requestAndApprove(broker, message(broker, 'observe', observation), 'task', 'observe');
  const file = result.result.model_image_path;
  assert.equal(result.status, 'completed_known'); assert.ok(file.startsWith(path.join(root, 'computer', 'captures')));
  assert.deepEqual(result.result.elements, [{ role: 'AXTextField', title: 'fixture query' }]);
  assert.equal(JSON.stringify(result).includes('Private Recent Item'), false);
  assert.equal(fs.statSync(file).mode & 0o777, 0o600); assert.equal(JSON.stringify(result).includes(png), false);
  await broker.handle({ ...message(broker, 'end_task', { task_id: 'task', terminal_id: 'e'.repeat(64) }), request_id: 'e'.repeat(32) });
  assert.equal(fs.existsSync(file), false);
  assert.equal(broker.epoch, 1);
});

test('window-owned context menu tokens survive while global menu history is removed', async () => {
  const elements = [
    { element_index: 0, role: 'AXWindow', label: 'Fixture' },
    { element_index: 1, parent_index: 0, role: 'AXButton', label: 'Selectable item', element_token: 's1:1' },
    { element_index: 2, parent_index: 1, role: 'AXMenu' },
    { element_index: 3, parent_index: 2, role: 'AXMenuItem', label: 'Choose enabled', element_token: 's1:3' },
    { element_index: 4, role: 'AXMenuBar' },
    { element_index: 5, parent_index: 4, role: 'AXMenuItem', label: 'Private Recent Item', element_token: 's1:5' },
    { element_index: 6, role: 'AXMenuItem', label: 'Detached private menu', element_token: 's1:6' },
  ];
  const broker = ready(new ComputerBroker({ runtimeRoot: fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-window-menu-')),
    driver: { call: async tool => tool === 'check_permissions' ? permissions : { elements } } }));
  const observed = await requestAndApprove(broker, message(broker, 'observe', {
    task_id: 'task', app: { bundle_id: 'fixture.app' }, window: { window_id: 7 },
  }), 'task', 'observe');
  assert.deepEqual(observed.result.elements.map(item => item.element_index), [0, 1, 2, 3]);
  const stored = broker.observations.get(observed.result.observation_ref);
  assert.ok(stored.element_ids.has('s1:3'));
  assert.equal(stored.element_ids.has('s1:5'), false);
  assert.equal(stored.element_ids.has('s1:6'), false);
});

test('an attached sheet exposes its file controls without the dimmed document controls', async () => {
  const elements = [
    { element_index: 0, role: 'AXWindow' },
    { element_index: 1, parent_index: 0, role: 'AXButton', element_token: 's:behind' },
    { element_index: 2, parent_index: 0, role: 'AXSheet' },
    { element_index: 3, parent_index: 2, role: 'AXTextField', element_token: 's:path' },
  ];
  const broker = ready(new ComputerBroker({ runtimeRoot: fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-sheet-')),
    driver: { call: async tool => tool === 'check_permissions' ? permissions : { elements } } }));
  const observed = await requestAndApprove(broker, message(broker, 'observe', {
    task_id: 'task', app: { bundle_id: 'fixture.app' }, window: { window_id: 7 },
  }), 'task', 'observe');
  assert.deepEqual(observed.result.elements.map(item => item.element_index), [2, 3]);
  assert.equal(broker.observations.get(observed.result.observation_ref).element_ids.has('s:behind'), false);
});

test('a mismatched PNG header cannot mint a coordinate capture', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-'));
  const broker = new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => tool === 'check_permissions' ? permissions : ({
    capture_id: 'capture_mismatch', _image: fakePng(99, 100),
    screenshot_width: 100, screenshot_height: 100, screenshot_scale: 1,
    window_bounds: { x: 0, y: 0, width: 100, height: 100 },
  }) } });
  ready(broker);
  const observation = { task_id: 'task', app: { bundle_id: 'fixture.app' }, window: { window_id: '1' }, delivery_mode: 'background' };
  const result = await requestAndApprove(broker, message(broker, 'observe', observation), 'task', 'observe');
  assert.equal(result.status, 'completed_known');
  assert.equal(result.result.image_contract_error, 'screenshot_dimensions_mismatch');
  assert.equal(result.result.capture_id, undefined);
  assert.equal(broker.captures.has('capture_mismatch'), false);
});

test('permission state is host-attributed, non-prompting, and public', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-')); let args;
  const broker = new ComputerBroker({ runtimeRoot: root, driver: { call: async (tool, value) => {
    assert.equal(tool, 'check_permissions'); args = value;
    return { ...permissions, screen_recording: false, ignored: 'private' };
  } } });
  await broker.refreshPermissions();
  assert.deepEqual(args, { prompt: false });
  assert.deepEqual(broker.publicState().permissions, { status: 'known', accessibility: true, screen_recording: false, identity_verified: true, attribution: 'host', host_bundle_id: 'com.tcode.desktop', direct_capture_status: 'not_checked' });
});

test('permission identity fails closed when driver reports a different host', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-'));
  const driver = {
    hostBundleId: 'com.github.Electron',
    call: async () => ({
      accessibility: true, screen_recording: true,
      source: { attribution: 'host', embedded: true, host_bundle_id: 'unexpected.host' },
      _driver_identity: { ...permissions._driver_identity, host_bundle_id: 'unexpected.host' },
    }),
  };
  const broker = new ComputerBroker({ runtimeRoot: root, driver });
  await broker.refreshPermissions();
  assert.equal(broker.publicState().permissions.identity_verified, false);
});

test('an exact grant cannot be reused with changed parameters, window, or process identity', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-')); let calls = 0;
  const broker = new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => { if (tool === 'check_permissions') return permissions; calls += 1; return {}; } } });
  ready(broker);
  const original = {
    task_id: 'task', app: { bundle_id: 'fixture.app', process_start_identity: 'pid-1' },
    window: { window_id: 'window-1' }, text: 'approved text', delivery_mode: 'background',
  };
  await requestAndApprove(broker, message(broker, 'type_text', original), 'task', 'type_text');
  for (const [index, changed] of [
    { ...original, text: 'different text' },
    { ...original, window: { window_id: 'window-2' } },
    { ...original, app: { ...original.app, process_start_identity: 'pid-2' } },
  ].entries()) {
    const waiting = broker.handle({ ...message(broker, 'type_text', changed), request_id: String(index + 1).repeat(32) });
    await new Promise(resolve => setImmediate(resolve));
    const pending = broker.publicState().pending_approval;
    broker.rejectPending({ approval_id: pending.approval_id, parameter_digest: pending.parameter_digest });
    assert.equal((await waiting).error_code, 'approval_denied');
  }
  assert.equal(calls, 1);
});

test('approval is bound to its digest and revoke prevents old approval resume', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-')); let calls = 0;
  const broker = new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => { if (tool === 'check_permissions') return permissions; calls += 1; return {}; } } });
  const first = { task_id: 'task', app: { bundle_id: 'fixture.app' }, text: 'first', delivery_mode: 'background' };
  const second = { ...first, text: 'second' };
  const waiting = broker.handle(message(broker, 'type_text', first));
  await new Promise(resolve => setImmediate(resolve));
  const stale = broker.publicState().pending_approval;
  assert.equal((await broker.handle({ ...message(broker, 'type_text', second), request_id: '2'.repeat(32) })).error_code, 'approval_in_progress');
  assert.throws(() => broker.grantPending({ approval_id: stale.approval_id, task_id: 'task', operation: 'type_text', parameter_digest: '0'.repeat(64) }));
  broker.revoke('emergency_stop');
  assert.equal((await waiting).error_code, 'control_revoked');
  assert.throws(() => broker.grantPending({ approval_id: stale.approval_id, task_id: 'task', operation: 'type_text', parameter_digest: stale.parameter_digest }));
  assert.equal(calls, 0);
});

test('missing TCC fails closed and revoke makes in-flight writes unknown', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-')); let release;
  let guidanceRequests = 0;
  const denied = new ComputerBroker({ runtimeRoot: root, onPermissionRequired: () => { guidanceRequests += 1; }, driver: { call: async tool => tool === 'check_permissions' ? { ...permissions, accessibility: false } : (() => { throw new Error('must not dispatch'); })() } });
  const payload = { task_id: 'task', app: { bundle_id: 'fixture.app' }, text: 'text', delivery_mode: 'background' };
  const rejection = await denied.handle(message(denied, 'type_text', payload));
  assert.equal(rejection.error_code, 'system_permission_denied');
  assert.equal(rejection.result.computer_enabled, true);
  assert.equal(rejection.result.permissions.accessibility, false);
  assert.equal(guidanceRequests, 1);
  assert.equal(denied.publicState().pending_approval, null);

  const broker = new ComputerBroker({ runtimeRoot: fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-')), driver: {
    call: async tool => tool === 'check_permissions' ? permissions : new Promise(resolve => { release = resolve; }), stop: async () => {},
  } });
  const dispatched = requestAndApprove(broker, message(broker, 'type_text', payload), 'task', 'type_text');
  await new Promise(resolve => setImmediate(resolve)); await new Promise(resolve => setImmediate(resolve));
  broker.revoke('emergency_stop'); release({});
  assert.equal((await dispatched).status, 'outcome_unknown');
});

test('backend lifecycle rotation invalidates the prior secret and generation', () => {
  const broker = new ComputerBroker({ runtimeRoot: fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-')), driver: null });
  const before = { ...broker.startupPayload(), session: broker.brokerSessionId, generation: broker.generation, epoch: broker.epoch };
  broker.rotateSession(); const after = broker.startupPayload();
  assert.notEqual(after.secret, before.secret); assert.notEqual(broker.brokerSessionId, before.session);
  assert.ok(broker.generation > before.generation); assert.ok(broker.epoch > before.epoch);
});

test('write action ids are idempotent, conflict closed, and remain queryable', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-idempotency-')); let calls = 0;
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => {
    if (tool === 'check_permissions') return permissions;
    calls += 1; return { summary: 'done' };
  } } }));
  const action = message(broker, 'type_text', { task_id: 'task', app: { bundle_id: 'fixture.app' }, text: 'fixture', delivery_mode: 'background' });
  const first = await requestAndApprove(broker, action, 'task', 'type_text');
  const duplicate = await broker.handle({ ...action, request_id: 'b'.repeat(32) });
  assert.equal(first.status, 'completed_known'); assert.equal(duplicate.status, 'completed_known'); assert.equal(calls, 1);
  const conflict = await broker.handle({ ...action, request_id: 'c'.repeat(32), payload: { ...action.payload, text: 'changed' } });
  assert.equal(conflict.error_code, 'idempotency_conflict'); assert.equal(calls, 1);
  const queried = await broker.handle(message(broker, 'query_action', { task_id: 'task', action_id: action.action_id }));
  assert.equal(queried.status, 'completed_known'); assert.equal(queried.result.queried_action_id, action.action_id);
  const crossTask = await broker.handle(message(broker, 'query_action', { task_id: 'other', action_id: action.action_id }));
  assert.equal(crossTask.error_code, 'action_not_found');
});

test('host-issued target refs carry app and window identity without model-supplied pids', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-target-ref-'));
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async (tool, args) => {
    if (tool === 'check_permissions') return permissions;
    if (tool === 'list_apps') return { apps: [{ bundle_id: 'fixture.app', name: 'Fixture', pid: 42, process_start_identity: 'start-1', running: true }] };
    if (tool === 'list_windows') { assert.equal(args.pid, 42); return { windows: [
      { pid: 99, window_id: 6, title: 'Wrong process', bounds: { x: 0, y: 0, width: 50, height: 50 } },
      { pid: 42, window_id: 7, title: 'Fixture', bounds: { x: 0, y: 0, width: 50, height: 50 } },
    ] }; }
    if (tool === 'get_window_state') { assert.equal(args.pid, 42); assert.equal(args.window_id, 7); return { window_bounds: { x: 0, y: 0, width: 50, height: 50 } }; }
    return {};
  } } }));
  const apps = await broker.handle(message(broker, 'list_apps', { task_id: 'task', delivery_mode: 'background' }));
  assert.equal('pid' in apps.result.apps[0], false); const appRef = apps.result.apps[0].target_ref;
  const windows = await broker.handle({ ...message(broker, 'list_windows', { task_id: 'task', target_ref: appRef, delivery_mode: 'background' }), request_id: 'b'.repeat(32) });
  assert.equal(windows.result.windows.length, 1);
  const windowRef = windows.result.windows[0].target_ref; assert.equal('pid' in windows.result.windows[0], false);
  assert.equal(broker.targets.get(windowRef).app.process_start_identity, 'start-1');
  const observation = broker.handle({ ...message(broker, 'observe', { task_id: 'task', target_ref: windowRef, delivery_mode: 'background' }), request_id: 'c'.repeat(32) });
  await new Promise(resolve => setImmediate(resolve)); approve(broker, 'task', 'observe');
  const observed = await observation;
  assert.equal(observed.status, 'completed_known'); assert.equal(observed.result.target_ref, windowRef); assert.ok(observed.result.observation_ref);
});

test('operation target kinds fail early with an actionable recovery instead of implicit window guessing', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-target-kind-'));
  let driverCalls = 0;
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => {
    if (tool === 'check_permissions') return permissions;
    driverCalls += 1;
    if (tool === 'list_apps') return { apps: [{ bundle_id: 'fixture.app', pid: 42, process_start_identity: 'start-1', running: true }] };
    if (tool === 'list_windows') return { windows: [{ pid: 42, window_id: 7, title: 'Fixture', bounds: { x: 0, y: 0, width: 50, height: 50 } }] };
    return {};
  } } }));
  const apps = await broker.handle(message(broker, 'list_apps', { task_id: 'task' }));
  const appRef = apps.result.apps[0].target_ref;
  const wrongObserve = await broker.handle({ ...message(broker, 'observe', { task_id: 'task', target_ref: appRef }), request_id: 'b'.repeat(32) });
  assert.equal(wrongObserve.error_code, 'target_kind_mismatch');
  assert.deepEqual(wrongObserve.result, { expected_target_kind: 'window', actual_target_kind: 'app', app_target_ref: appRef, next_operation: 'list_windows' });
  assert.equal(broker.publicState().pending_approval, null);
  const windows = await broker.handle({ ...message(broker, 'list_windows', { task_id: 'task', target_ref: appRef }), request_id: 'c'.repeat(32) });
  const windowRef = windows.result.windows[0].target_ref;
  const wrongList = await broker.handle({ ...message(broker, 'list_windows', { task_id: 'task', target_ref: windowRef }), request_id: 'd'.repeat(32) });
  assert.equal(wrongList.error_code, 'target_kind_mismatch');
  assert.deepEqual(wrongList.result, {
    expected_target_kind: 'app', actual_target_kind: 'window', current_window_ref: windowRef,
    next_operation: 'observe_or_action', preserve_observation_context: true,
  });
  assert.equal(driverCalls, 2);
});

test('observe separates actionable evidence from unknown tree completeness', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-actionable-projection-'));
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => {
    if (tool === 'check_permissions') return permissions;
    if (tool === 'list_apps') return { apps: [{ bundle_id: 'fixture.app', pid: 42, process_start_identity: 'start-1', running: true }] };
    if (tool === 'list_windows') return { windows: [{ pid: 42, window_id: 7, title: 'Fixture', bounds: { x: 0, y: 0, width: 50, height: 50 } }] };
    if (tool === 'get_window_state') return {
      elements: [{ role: 'AXWindow', label: 'Fixture' }, { role: 'AXButton', label: 'Selectable item', element_token: 's1:1' }],
      returned_element_count: 2, total_element_count: 2, nodes_pending: 0, truncated: false,
    };
    return {};
  } } }));
  const apps = await broker.handle(message(broker, 'list_apps', { task_id: 'task' }));
  const windows = await broker.handle({ ...message(broker, 'list_windows', { task_id: 'task', target_ref: apps.result.apps[0].target_ref }), request_id: '4'.repeat(32) });
  const observing = broker.handle({ ...message(broker, 'observe', { task_id: 'task', target_ref: windows.result.windows[0].target_ref }), request_id: '5'.repeat(32) });
  await new Promise(resolve => setImmediate(resolve));
  approve(broker, 'task', 'observe');
  const observed = await observing;
  assert.equal(observed.result.actionable_element_count, 2);
  assert.equal(observed.result.actionable_elements_available, true);
  assert.equal(observed.result.actionable_elements_complete, undefined);
  assert.equal(observed.result.progress_evidence.semantic_coverage, 'unknown');
  assert.match(observed.result._note, /not proof.*complete/i);
});

test('Host observation refs have one format and observe rejects caller ids', async () => {
  assert.equal(OBSERVATION_REF_PATTERN.test(`obs_${'a'.repeat(32)}`), true);
  assert.equal(OBSERVATION_REF_PATTERN.test(`obs_${'a'.repeat(33)}`), false);
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-observation-ref-'));
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => tool === 'check_permissions' ? permissions : {} } }));
  const supplied = await broker.handle(message(broker, 'observe', {
    task_id: 'task', app: { bundle_id: 'fixture.app', pid: 42, process_start_identity: 'start-1' },
    window: { window_id: 7 }, observation_id: `obs_${'b'.repeat(32)}`,
  }));
  assert.equal(supplied.error_code, 'observation_contract_required');
});

test('pending approval snapshots have monotonic revisions and terminal decisions clear them', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-approval-revision-'));
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => tool === 'check_permissions' ? permissions : {} } }));
  const payload = { task_id: 'task', app: { bundle_id: 'fixture.app' }, text: 'first', delivery_mode: 'background' };
  const first = broker.handle(message(broker, 'type_text', payload));
  await new Promise(resolve => setImmediate(resolve));
  const firstSnapshot = broker.publicState().pending_approval;
  assert.equal(firstSnapshot.revision, 1);
  broker.rejectPending({ approval_id: firstSnapshot.approval_id, parameter_digest: firstSnapshot.parameter_digest });
  assert.equal((await first).error_code, 'approval_denied');
  assert.equal(broker.publicState().pending_approval, null);

  const second = broker.handle({ ...message(broker, 'type_text', { ...payload, text: 'second' }), request_id: '2'.repeat(32), action_id: '3'.repeat(32) });
  await new Promise(resolve => setImmediate(resolve));
  const secondSnapshot = broker.publicState().pending_approval;
  assert.equal(secondSnapshot.revision, 2);
  broker.rejectPending({ approval_id: secondSnapshot.approval_id, parameter_digest: secondSnapshot.parameter_digest });
  assert.equal((await second).error_code, 'approval_denied');
  assert.equal(broker.publicState().pending_approval, null);
});

test('pending approval presentation is replayable after missed events and deduplicated after display', () => {
  const pending = { pending_approval: { approval_id: 'approval-1', revision: 7 } };
  assert.deepEqual(approvalPresentation(pending, ''), { key: 'approval-1:7', should_present: true });
  assert.deepEqual(approvalPresentation(pending, 'approval-1:7'), { key: 'approval-1:7', should_present: false });
  assert.deepEqual(approvalPresentation({ pending_approval: null }, 'approval-1:7'), { key: '', should_present: false });
  assert.deepEqual(approvalPresentation({ pending_approval: { approval_id: 'approval-2', revision: 8 } }, ''), { key: 'approval-2:8', should_present: true });
});

test('resolved approval clears only its unacknowledged automatic panel request', () => {
  assert.deepEqual(resolvedApprovalPanelRequest(12, 'approval-1:7', 'approval-1:7'), {
    request_id: 0, approval_key: '',
  });
  assert.deepEqual(resolvedApprovalPanelRequest(13, '', 'approval-1:7'), {
    request_id: 13, approval_key: '',
  });
  assert.deepEqual(resolvedApprovalPanelRequest(14, 'approval-2:8', 'approval-1:7'), {
    request_id: 14, approval_key: 'approval-2:8',
  });
  assert.deepEqual(resolvedApprovalPanelRequest(0, '', 'approval-1:7'), {
    request_id: 0, approval_key: '',
  });
});

test('native background replacement requires matching reads and never falls back to synthetic input', async t => {
  const frame = {x:10, y:20, w:200, h:30};
  const control = {element_token:'s1:2', role:'AXTextField', label:'搜索', frame, value:'搜索', enabled:true};
  const token = 'field:' + crypto.randomUUID();
  const input = {role:'AXTextField', frame, names:['搜索'], token, empty:true};
  let fields = [input], elements = [control], state = 'confirmed', writes = 0;
  const adapter = new McpDriverAdapter({executable:__filename, navigation:() => ({fields}),
    verifiedInput:(pid,wid,ref,text) => {
      assert.deepEqual([pid,wid,ref,text], [9,10,token,'新内容']);
      writes++;
      return state;
    }, sdkLoader:async () => ({
      EmbeddedCuaDriverHost:class extends BackgroundHost {
        async start() { return {socketPath:'/tmp/fixture',pid:77,generation:'g',driverVersion:'0.35.2',contractVersion:'0.8.0'}; }
        waitForExit() { return new Promise(() => {}); }
        async stop() {}
      },
      CuaDriver:{connect:() => ({
        metadata:async () => ({embedded:true, pid:77, driverVersion:'0.35.2', hostBundleId:'com.tcode.desktop'}),
        callTool:async tool => {
          assert.equal(tool, 'get_window_state');
          return {structuredJson:JSON.stringify({elements}), images:[], rawJson:'{}'};
        },
      })},
    })});
  t.after(() => adapter.stop());
  const target = {pid:9,window_id:10};
  const observe = async () => (await adapter.call('get_window_state',target)).elements[0];
  const first = await observe();
  assert.equal(first.background_replace, true);
  assert.equal(first.value, '');
  assert.equal(first.placeholder, '搜索');
  assert(!JSON.stringify(first).includes(token));
  for (const rows of [[], [input,input], [{...input, names:['别的']}], [{...input, empty:false,hash:'mismatch'}],
    [{...input,frame:{...frame,x:11}}]]) {
    fields = rows;
    assert.equal((await observe()).background_replace, false);
  }
  fields = [input];
  elements = [control,{...control,element_token:'s1:3'}];
  assert.equal((await observe()).background_replace,false);
  const args = {...target, element_token:token,value:'新内容',delivery_mode:'background'};
  await assert.rejects(adapter.call('type_text',args), e=>e.safeCode==='stale_observation');
  await assert.rejects(adapter.call('set_value',{...args,delivery_mode:'foreground'}), e=>e.safeCode==='stale_observation');
  assert.equal(writes,0);
  assert.equal((await adapter.call('set_value',args)).action_receipt.verification,'native_confirmed');
  state = 'stale';
  await assert.rejects(adapter.call('set_value',args), e=>e.safeCode==='stale_observation');
  state = 'unknown';
  await assert.rejects(adapter.call('set_value',args), e=>e.code==='outcome_unknown');
  assert.equal(writes,3);
});

test('element tokens stay bound to their explicit observation and process epoch', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-element-observation-'));
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => {
    if (tool === 'check_permissions') return permissions;
    if (tool === 'list_apps') return { apps: [{ bundle_id: 'fixture.app', pid: 42, process_start_identity: 'start-1', running: true }] };
    if (tool === 'list_windows') return { windows: [{ pid: 42, window_id: 7, bounds: { x: 0, y: 0, width: 50, height: 50 } }] };
    if (tool === 'get_window_state') return { elements: [{ id: 'field-token' }] };
    return {};
  } } }));
  const apps = await broker.handle(message(broker, 'list_apps', { task_id: 'task' }));
  const windows = await broker.handle({ ...message(broker, 'list_windows', { task_id: 'task', target_ref: apps.result.apps[0].target_ref }), request_id: 'b'.repeat(32) });
  const targetRef = windows.result.windows[0].target_ref;
  const observed = await requestAndApprove(broker, { ...message(broker, 'observe', { task_id: 'task', target_ref: targetRef }), request_id: 'c'.repeat(32) }, 'task', 'observe');
  const missing = await broker.handle({ ...message(broker, 'set_value', { task_id: 'task', target_ref: targetRef, element_id: 'field-token', text: 'x' }), request_id: 'd'.repeat(32) });
  assert.equal(missing.error_code, 'observation_contract_required');
  const wrong = await broker.handle({ ...message(broker, 'set_value', { task_id: 'task', target_ref: targetRef, observation_id: observed.result.observation_ref, element_id: 'other-token', text: 'x' }), request_id: 'e'.repeat(32) });
  assert.equal(wrong.error_code, 'stale_observation');
});

test('all token-capable operations require explicit observation ownership', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-token-contract-'));
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => tool === 'check_permissions' ? permissions : {} } }));
  for (const [index, [operation, extra]] of [
    ['type_text', { text: 'x' }], ['press_key', { key: 'escape' }], ['scroll', { delta_y: 1 }],
  ].entries()) {
    const result = await broker.handle({ ...message(broker, operation, {
      task_id: 'task', app: { bundle_id: 'fixture.app' }, element_id: 'token-1', ...extra,
    }), request_id: String(index + 1).repeat(32) });
    assert.equal(result.error_code, 'observation_contract_required');
  }
});

test('element tokens are collected from nested driver snapshots', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-nested-observation-'));
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => {
    if (tool === 'check_permissions') return permissions;
    if (tool === 'list_apps') return { apps: [{ bundle_id: 'fixture.app', pid: 42, process_start_identity: 'start-1', running: true }] };
    if (tool === 'list_windows') return { windows: [{ pid: 42, window_id: 7, bounds: { x: 0, y: 0, width: 50, height: 50 } }] };
    if (tool === 'list_windows') return { windows: [{ pid: 42, window_id: 7, bounds: { x: 0, y: 0, width: 50, height: 50 } }] };
    if (tool === 'get_window_state') return { snapshot: { elements: [{ element_token: 's00000001:1' }] } };
    return {};
  } } }));
  const apps = await broker.handle(message(broker, 'list_apps', { task_id: 'task' }));
  const windows = await broker.handle({ ...message(broker, 'list_windows', { task_id: 'task', target_ref: apps.result.apps[0].target_ref }), request_id: 'b'.repeat(32) });
  const targetRef = windows.result.windows[0].target_ref;
  const observed = await requestAndApprove(broker, { ...message(broker, 'observe', { task_id: 'task', target_ref: targetRef }), request_id: 'c'.repeat(32) }, 'task', 'observe');
  const written = requestAndApprove(broker, { ...message(broker, 'set_value', {
    task_id: 'task', target_ref: targetRef, observation_id: observed.result.observation_ref,
    element_id: 's00000001:1', text: 'value',
  }), request_id: 'd'.repeat(32) }, 'task', 'set_value');
  assert.equal((await written).status, 'completed_known');
});

async function feedbackFixture(t, nav = null, windowFeed, bundleId = 'fixture.app', preview) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-cu-feedback-'));
  const app = { bundle_id: bundleId, name: 'Fixture', pid: 42, running: true };
  const fixture = { lists: 0, writes: 0, reads: 0, current: { ...app, active:false, process_start_identity: 'mac:1000:1234' } };
  const broker = ready(new ComputerBroker({runtimeRoot: root, windowFeed, runningProcess: () => fixture.current,
    backgroundOnly:preview?.background, driver: {navigation:preview?.native, call: async (tool,args) => {
      if (tool === 'check_permissions') return permissions;
      if (tool === 'list_apps') { fixture.lists++; return {apps: [app]}; }
      if (tool === 'list_windows') return {windows: [{pid: 42, window_id: 7, title: nav?.window_title},
        {pid: 42, window_id: 8, title: nav?.window_title}]};
      if (tool === 'get_window_state') {
        fixture.reads++;
        preview?.calls.push(args);
        if (fixture.onRead) await fixture.onRead();
        if (nav) return {...nav};
        return { ...(windowFeed && {screenshot_frame_valid:true}), elements: [{role: 'AXButton', label: 'Next', enabled: true, element_token: 'frame-' + fixture.reads}],
          snapshot: { elements: [{role: 'AXMenu', element_token: 'menu-outside-target'}] } };
      }
      if (tool === 'click') {
        fixture.writes++;
        if (nav) return {route:'accessibility_navigation', action_receipt:{effect:'unverifiable', verification:'pending', delivery:'background'}};
        return { action_receipt: {effect: 'unverifiable', verification: 'pending'} };
      }
      return {};
    }}}));
  t.after(async () => { await broker.stop(); fs.rmSync(root, {recursive:true, force:true}); });
  const taskId = nav ? 'gui_' + 'd'.repeat(32) : 'task';
  const intent = {task_id: taskId, text: '测试目标 Next', turn_id: 'turn-m', user_message_id: 'm'};
  const proof = crypto.createHmac('sha256', Buffer.from(broker.secret, 'hex')).update(JSON.stringify(intent)).digest('hex');
  const request = (op, args = {}) => ({...message(broker, op, {task_id: taskId, task_intent: intent,
    task_intent_proof: proof, screenshot_service: 'fixture', delivery_mode: 'background', ...args}),
    request_id: crypto.randomBytes(16).toString('hex')});
  const apps = await broker.handle(request('list_apps'));
  const windows = await broker.handle(request('list_windows', {target_ref: apps.result.apps[0].target_ref}));
  const [target, other] = windows.result.windows.map(row => row.target_ref);
  const observe = request('observe', {target_ref:target,...(preview?.hint && {navigation_preview:true})});
  const first = await (async () => {
    if (!preview) return requestAndApprove(broker, observe, taskId, 'observe');
    const pending=broker.handle(observe);
    await new Promise(resolve => setImmediate(resolve));
    broker.grantPending({...broker.publicState().pending_approval,navigation:preview.granted});
    return pending;
  })();
  const click = () => broker.handle(request('click_element', {target_ref: target,
    observation_id: first.result.observation_ref, element_id: nav?.elements[1].element_token || 'frame-1'}));
  const read = (action, extra) => broker.handle(request('observe', {target_ref: target, feedback_for: action.action_id, ...extra}));
  return Object.assign(fixture, {broker, click, read, target, other, request, first});
}

test('a background change wakes the exact task without preview and vetoes a stale write', async t => {
  let changed = false, closed = 0;
  const f = await feedbackFixture(t, null, (...args) => {
    if (args.length === 3) return 44;
    if (args.length === 1) { closed++; return; }
    return JSON.stringify({frames:3, changes:+changed, pixels:560, video:true, rect:[.25,.5,.45,.8]});
  });
  assert.equal(f.first.audit.timing.perception.windows, 1);
  const probe = {target_ref:f.target, observation_id:f.first.result.observation_ref, wait_ms:0, mode:'plan'};
  const read = extra => f.broker.handle(f.request('window_signal', {...probe,...extra}));
  assert.deepEqual((await read()).result,{state:'idle'});
  for (const bad of [{target_ref:f.other},{task_id:'else'},{wait_ms:9000},{mode:'write'}])
    assert.equal((await read(bad)).status,'rejected');
  const waiter = read({wait_ms:700, mode:'condition'});
  changed = true;
  assert.equal((await read()).result.state, 'changed');
  assert.deepEqual((await waiter).result, {state:'changed'});
  assert.equal((await f.click()).error_code,'stale_observation');
  assert.equal(f.writes,0);
  assert.equal(f.reads,1);
  f.current.active = true;
  assert.equal((await read()).status, 'cancelled');
  assert.equal(closed,1);
  assert.equal(f.broker.pendingApproval,null);
});

test('pending signal cannot cross a new observation, task end, lock or revocation', async t => {
  for (const end of ['observe','end_task','lock','revoke']) {
    const f = await feedbackFixture(t, null, (...a) => a.length === 3 ? 1 : '{"frames":1,"changes":0}');
    const waiting = f.broker.handle(f.request('window_signal', {target_ref:f.target,
      observation_id:f.first.result.observation_ref, wait_ms:1000, mode:'plan'}));
    if (end === 'lock') f.broker.screenLocked = () => true;
    else if (end === 'revoke') f.broker.revoke();
    else await f.broker.handle(f.request(end, end === 'end_task' ? {terminal_id:'done'} : {target_ref:f.target}));
    assert.equal((await waiting).status, 'cancelled', end);
    assert.equal(f.broker.signals.feeds.size,end === 'observe' ? 1 : 0);
    assert.equal(f.writes,0);
  }
});

test('async window tools queue reads only and never replay a failed probe', async () => {
  const {nativeWindowTools} = require('../computer.cjs');
  const calls = [], native = {
    navigation(...args) { calls.push(args); return '{"state":"delivered"}'; },
    async navigationAsync(...args) { calls.push(args); return '{"state":"observed"}'; },
    filePanel(...args) { calls.push(args); return '{"state":"observed_change"}'; },
    async filePanelAsync() { throw new Error('worker refused'); },
    capturePrivacy() { return '{"rects":[]}'; },
  };
  const tools = nativeWindowTools(() => native);
  assert.equal((await tools.navigation(7,11)).state,'observed');
  assert.equal(tools.navigation(7,11,'nav:one').state,'delivered');
  await assert.rejects(tools.filePanel(7,11), /worker refused/);
  assert.equal(tools.filePanel(7,11,'picker:one').state,'observed_change');
  assert.deepEqual(calls,[[7,11],[7,11,'nav:one'],[7,11,'picker:one']]);
  assert.deepEqual(tools.capturePrivacy(7,11),{rects:[]});
  assert.equal(tools.pageStatus(7,11),null);
});

test('async window reads bracket the capture and withhold an unverified frame', async () => {
  for (const fault of ['ok','before','after','panel','closed']) {
    const calls = [];
    const adapter = new McpDriverAdapter({
      async capturePrivacy() {
        const side = calls.length ? 'after' : 'before';
        await new Promise(resolve=>setImmediate(resolve));
        calls.push(side);
        if (fault === side) throw new Error('probe unavailable');
        return {x:0,y:0,width:80,height:60,rects:[]};
      },
      async filePanel() {
        calls.push('panel');
        if (fault === 'closed') return null;
        return {elements:fault === 'panel' ? [{role:'AXRow'}] : []};
      },
      async navigation() { calls.push('nav'); return {elements:[{role:'AXPage',label:'first'}],complete_group:true}; },
    });
    adapter.connection = {generation:'read'};
    adapter.driver = {async callTool() {
      calls.push('capture');
      return {images:[{mimeType:'image/png',dataBase64:'dGVzdA=='}],structuredJson:JSON.stringify({
        capture_id:'frame',screenshot_width:80,screenshot_height:60,elements:[],
      })};
    }};
    const pending = adapter.call('get_window_state',{pid:7,window_id:11});
    if (fault === 'closed') await assert.rejects(pending,{safeCode:'stale_observation'});
    else {
      const result = await pending;
      const safe = fault === 'ok' || fault === 'panel';
      assert.equal(!!result._image,safe);
      assert.equal(!!result.capture_id,safe);
      assert.equal(result.elements[0].role,fault === 'panel' ? 'AXRow' : 'AXPage');
    }
    assert.deepEqual(calls, ['before','capture','after','panel',...(['panel','closed'].includes(fault)?[]:['nav'])]);
    assert.equal(adapter.activeCalls.size,0);
  }
});

test('async window read cancellation fences both privacy probes and later bindings', {timeout:2000}, async () => {
  for (const block of ['before','after','panel','nav']) {
    let release, entered;
    const held = new Promise(resolve=>{release=resolve;});
    const started = new Promise(resolve=>{entered=resolve;});
    const calls = [];
    const visit = async name=>{
      calls.push(name);
      if (name === block) { entered(); await held; }
      return {elements:[],rects:[]};
    };
    const adapter = new McpDriverAdapter({
      capturePrivacy:()=>visit(calls.length?'after':'before'),
      filePanel:()=>visit('panel'), navigation:()=>visit('nav'),
    });
    adapter.connection = {generation:'old'};
    adapter.driver = {callTool:()=>visit('capture')};
    const response = assert.rejects(adapter.call('get_window_state',{pid:7,window_id:11}), {code:'outcome_unknown'});
    await started;
    try {
      await adapter.stop();
      await response;
      assert.equal(adapter.activeCalls.size,0);
    } finally { release(); }
    await new Promise(resolve=>setImmediate(resolve));
    const order = ['before','capture','after','panel','nav'];
    assert.deepEqual(calls,order.slice(0,order.indexOf(block)+1));
  }
});

test('async AX feedback cannot publish after grant loss, driver retirement or window movement', async () => {
  for (const fault of ['grant','driver','moved','disabled']) {
    let allowed = true, probes = 0;
    const adapter = new McpDriverAdapter({
      async navigationSurface(pid,window_id) {
        probes++;
        return {pid,window_id,on_current_space:true,is_on_screen:true,is_minimized:false,
          title:'Book.pdf',bounds:{x:probes === 2 ? 20:0,y:0,width:90,height:100}};
      },
      async pageStatus() {
        await new Promise(resolve=>setImmediate(resolve));
        if (fault === 'grant') allowed = false;
        if (fault === 'driver') adapter.driver = {};
        if (fault === 'disabled') { adapter.setEnabled(false); adapter.setEnabled(true); }
        return {documentKey:'key',caption:'Book.pdf Page 2 of 3'};
      },
    });
    adapter.driver = {};
    const result = adapter.pageFeedback({pid:7,window_id:11,session:'s'},
      {title:'Book.pdf',total:3,documentKey:'key'}, {}, ()=>allowed);
    if (fault === 'moved') assert.equal(await result,undefined);
    else await assert.rejects(result,{safeCode:'stale_observation'});
    assert.equal(probes,fault === 'moved'?2:1);
  }
});

test('async AX navigation brackets one receipt in a single job and only enumerates for a missing first surface', async () => {
  const {nativeWindowTools} = require('../computer.cjs');
  const args = {session:'s',pid:7,window_id:11};
  const win = {pid:7,window_id:11,title:'Book',bounds:{x:0,y:0,width:200,height:100},
    on_current_space:true,is_on_screen:true,is_minimized:false};
  const old = crypto.randomUUID(), next = crypto.randomUUID();
  const controls = ['First','Next'].map((name,i)=>['nav:'+old+':'+i,name]);
  const expected = {controls,token:controls[1][0],role:'AXRadioButton',title:'Book'};
  const group = {state:'observed',complete_group:true,feedback:{token:expected.token,caption:win.title},
    elements:controls.map(([,label],i)=>({role:expected.role,label,selected:!!i,actions:['AXPress'],element_token:'nav:'+next+':'+i}))};
  for (const fault of ['ok','moved','title','owner','space','missing','token','enumerate','old','revoked']) {
    let current = true;
    const calls = [];
    const native = {
      navigationSurface() { calls.push('surface'); return JSON.stringify(win); },
      navigation(...a) { assert.equal(a.length,2); calls.push('ax'); return JSON.stringify(group); },
      async navigationReadbackAsync(...a) {
        assert.deepEqual(a,[7,11]);
        calls.push('combined');
        await new Promise(resolve=>setImmediate(resolve));
        if (fault==='revoked') current = false;
        if (fault==='enumerate') return '{"enumerate":true}';
        if (fault==='missing') return null;
        const last = {...win};
        if (fault==='moved') last.bounds={...win.bounds,x:1};
        if (fault==='title') last.title='Other';
        if (fault==='owner') last.pid=8;
        if (fault==='space') last.on_current_space=false;
        const fresh = fault==='token' ? {...group,feedback:{...group.feedback,token:controls[0][0]}} : group;
        return JSON.stringify({first:win,last,group:fresh,ax_ms:10,surface_ms:17});
      },
    };
    if (fault==='old') delete native.navigationReadbackAsync;
    const adapter = new McpDriverAdapter(nativeWindowTools(()=>native));
    adapter.driver = {};
    adapter.call = async tool=>{calls.push(tool);return {windows:[win]};};
    const timing = {};
    const pending=adapter.navigationFeedback(args,expected,timing,()=>current);
    if (fault==='revoked') await assert.rejects(pending,{safeCode:'stale_observation'});
    else assert.equal(!!(await pending)?.native_navigation_only,['ok','enumerate','old'].includes(fault),fault);
    if (fault==='ok') assert.deepEqual(timing,{navigation_ax_ms:10,navigation_surface_ms:17});
    assert.deepEqual(calls,fault==='old'?['surface','ax','surface']:
      fault==='enumerate'?['combined','list_windows','ax']:['combined'],fault);
  }
});

test('single-window feedback brackets a fresh receipt and rejects a changed surface', async () => {
  for (const fault of ['ok','inactive','hidden','moved','swapped','title','disabled','missing']) {
    const group = crypto.randomUUID(), newGroup = crypto.randomUUID();
    const labels = ['First','Next'];
    const controls = labels.map((label,i)=>['nav:'+group+':'+i,label]);
    const expected = {title:'Book', role:'AXRadioButton',controls,token:controls[1][0]};
    const args = {session:'session',pid:100,window_id:36};
    const win = {pid:100,window_id:36,on_current_space:true,is_on_screen:true,is_minimized:false,
      title:'Book',bounds:{x:0,y:0,width:92,height:100}};
    let probes=0, reads=0, lists=0;
    const adapter = new McpDriverAdapter({
      navigationSurface() {
        probes++;
        if (fault==='hidden') return null;
        if (fault==='inactive') return {...win,on_current_space:false};
        if (probes === 2 && fault==='moved') return {...win,bounds:{...win.bounds,x:40}};
        if (probes === 2 && fault==='swapped') return {...win,pid:101};
        if (probes === 2 && fault==='title') return {...win,title:'Other'};
        return win;
      },
      navigation() {
        reads++;
        return {state:'observed',complete_group:true,feedback:{caption:'Book',token:fault==='missing'?'':expected.token},
          elements:labels.map((label,i)=>({role:expected.role,label,selected:!!i,actions:['AXPress'],element_token:'nav:'+newGroup+':'+i}))};
      }
    });
    adapter.driver = {};
    adapter.setEnabled(fault!=='disabled');
    adapter.call = async tool => {
      assert.equal(tool,'list_windows'); lists++;
      return {windows:fault==='inactive'?[]:[win]};
    };
    const timing={};
    const read = await adapter.navigationFeedback(args,expected,timing);
    assert.equal(!!read, ['ok','hidden'].includes(fault),fault);
    assert.equal(lists, ['hidden','inactive'].includes(fault)?1:0);
    assert.equal(reads, ['disabled','inactive'].includes(fault)?0:1);
    if (fault==='ok') assert.ok(timing.navigation_ax_ms>=0 && timing.navigation_surface_ms>=0);
  }
});

test('a navigation preview changes only the first signed background frame, keeping the AX walk and recovery', async t => {
  const id=crypto.randomUUID();
  const controls=['Start','Next'].map((label,i)=>({label, role:'AXRadioButton', actions:['AXPress'],
    selected:i===0,element_token:'nav:'+id+':'+i}));
  const initial={window_title:'Book',screenshot_frame_valid:true,native_navigation_count:2,
    elements:[...controls,{role:'AXWindow',label:'Book'}]};
  for (const change of [{},{background:false},{hint:false},{granted:false},{native:null},{ordinary:true}]) {
    const preview={background:true,granted:true,native:()=>{},hint:true,calls:[],...change};
    const f=await feedbackFixture(t,change.ordinary?null:initial,undefined,'fixture.app',preview);
    assert.equal(f.first.status,'completed_known');
    const [args]=preview.calls;
    assert.equal(args.max_dimension,Object.keys(change).length ? 1024 : 384);
    assert.equal(args.tree_format,'elements');
    assert.deepEqual(Object.keys(args).sort(),['max_dimension','pid','session','tree_format','window_id']);
    if (Object.keys(change).length) continue;
    const click=await f.click();
    assert.equal(click.status,'completed_known');
    assert.equal((await f.read(click)).status,'completed_known');
    assert.equal(preview.calls[1].max_dimension,1024);
    const again=await f.broker.handle(f.request('observe',{target_ref:f.target,navigation_preview:true}));
    assert.equal(again.status,'completed_known');
    assert.equal(preview.calls[2].max_dimension,1024);
    assert.equal(f.writes,1);
  }
});

test('navigation feedback binds the delivered token to fresh AX state or falls back to one full read', async t => {
  for (const fault of ['', 'receipt', 'incomplete', 'selection', 'window', 'title', 'token', 'duplicate', 'modal']) {
    const tabs = (id, selected) => ['Start', 'Next'].map((label, i) => ({
      label, role:'AXRadioButton', actions:['AXPress'], selected: i === selected, element_token:'nav:' + id + ':' + i,
    }));
    const old = tabs(crypto.randomUUID(), 0);
    const initial = {window_title:'Book', screenshot_frame_valid:true, native_navigation_count:2,
      elements:[...old, {role:'AXWindow', label:'Book'}]};
    if (fault === 'modal') initial.elements.push({role:'AXDialog'});
    const f = await feedbackFixture(t, initial);
    const fresh = tabs(crypto.randomUUID(), fault === 'selection' ? 0 : 1);
    if (fault === 'token') fresh[1].element_token = old[1].element_token;
    if (fault === 'duplicate') fresh[0].label = 'Next';
    Object.assign(f.broker.driver, {
      driver: {}, navigationFeedback: McpDriverAdapter.prototype.navigationFeedback,
      navigation(pid, wid) {
        assert.deepEqual([pid, wid], [42, 7]);
        return {state:'observed', elements:fresh, complete_group:fault !== 'incomplete',
          feedback:{token:old[fault === 'receipt' ? 0 : 1].element_token, caption:fault === 'title' ? 'Other' : 'Book'}};
      },
    });
    const sent = await f.click();
    assert.equal(sent.status, 'completed_known');
    if (fault === 'window') {
      const call = f.broker.driver.call;
      f.broker.driver.call = async (tool, args) => tool === 'list_windows' ? {windows:[]} : call(tool, args);
    }
    const read = await f.read(sent);
    assert.equal(read.status, 'completed_known', fault);
    assert.equal(f.reads, fault ? 2 : 1, fault);
    assert.equal(read.result.native_navigation_only, fault ? undefined : true);
    if (!fault) {
      assert.equal(read.result.elements[1].element_token, fresh[1].element_token);
      assert.ok(!read.result.screenshot_frame_valid && !read.result.coordinate_contract && !read.result.model_image_path);
    }
    assert.equal((await f.read(sent)).error_code, 'feedback_unavailable');
    assert.equal(f.writes, 1);
  }
});

test('native PDF navigation checks the new page, document title and total without a screenshot', () => {
  const { navigationView } = require('../navigation-feedback.cjs');
  const rows = id => [1,2].map(i => ({role:'AXPage', element_token:'nav:' + id + ':' + (i-1),
    actions:['AXScrollToVisible'], label:'第 ' + i + ' 页'}));
  const controls = rows(crypto.randomUUID()).map(r => [r.element_token, r.label]);
  const input = {pid:7, window_id:12}, win = {...input, title:'Doc'};
  const source = {title:'Doc', role:'AXPage', controls, token:controls[1][0]};
  const read = caption => navigationView(input, source, win, {state:'observed', complete_group:true,
    elements:rows(crypto.randomUUID()), feedback:{caption, token:source.token}});
  assert.equal(read('Doc — 页码 2/2').native_navigation_count, 2);
  assert.equal(read('Doc Page 2 of 2').native_navigation_only, true);
  for (const title of ['Doc', 'Other Page 2 of 2', 'Doc Page 1 of 2', 'Doc 页码 2/3']) assert.equal(read(title), undefined);
});

test('PDF wait reads only the live caption and never borrows a page from another scope', async t => {
  for (const fault of ['ok','document','total','modal','revoke','layout','layout-doc','moved','switch','wrong-app','final']) {
    const key = crypto.randomUUID();
    const initial = {window_title:'Book.pdf',screenshot_frame_valid:true,native_navigation_count:2,
      elements:[...[1,2].map(n=>({role:'AXPage',label:'第 '+n+' 页',element_token:'nav:'+key+':'+n,
        actions:['AXScrollToVisible']})),{role:'AXWindow',label:'Book.pdf – 页码：1/2'}]};
    if (fault==='modal') initial.elements.push({role:'AXPopover'});
    let layout = false, changed = false, probes = 0;
    const f = await feedbackFixture(t, initial, (...a) => a.length === 3 ? 1 :
      JSON.stringify({frames:1,changes:0,video:true,structural:layout}),fault==='wrong-app'?'other.app':'com.apple.Preview');
    const adapter = new McpDriverAdapter({
      navigationSurface(pid,window_id) {
        probes++;
        return {pid,window_id,title:'Book.pdf',on_current_space:true,is_on_screen:true,is_minimized:false,
          bounds:{x:fault==='moved' && probes===4?5:0,y:0,width:300,height:200}};
      },
      pageStatus() {
        if (fault==='revoke' && changed) f.current = null;
        return {documentKey:['document','layout-doc'].includes(fault) && changed?'replacement':'never-expose-this-key',
          caption:changed?'Book.pdf – 页码：2/'+(fault==='total'?3:2):'Book.pdf – 页码：1/2'};
      }
    });
    adapter.driver={};
    adapter.setEnabled(true);
    f.broker.driver.pageFeedback = adapter.pageFeedback.bind(adapter);
    const probe = extra => f.broker.handle(f.request('observe',{target_ref:f.target,local_wait_probe:true,...extra}));
    const a = await probe();
    assert.equal(a.status,'completed_known',fault);
    const ref = a.result.observation_ref;
    assert.equal(JSON.stringify(a).includes('never-expose-this-key'),false);
    if (['modal','wrong-app'].includes(fault)) {
      assert.ok(!a.result.page_status_ready);
      assert.equal(probes,0);
      continue;
    }
    assert.equal(a.result.page_status_ready,true,fault);
    changed=true;
    layout=fault==='layout'||fault==='layout-doc';
    initial.elements.at(-1).label='Book.pdf – 页码：2/2';
    if (fault==='switch') await probe();
    const b=await probe({local_wait_page_ref:ref,local_wait_final:fault==='final'});
    if (['ok','layout','moved'].includes(fault)) {
      assert.equal(b.status,'completed_known',fault);
      assert.equal(b.result.elements.at(-1).label,'Book.pdf – 页码：2/2');
      assert.equal(f.reads,fault==='ok'?2:3);
      if (fault==='ok') {
        assert.equal(b.result.native_page_status,true);
        assert.equal(b.result.elements.length,1);
        assert.ok(!b.result.model_image_path && !b.result.capture_id && !b.result.elements[0].element_token);
        assert.equal(JSON.stringify(b).includes('never-expose-this-key'),false);
        assert.equal((await probe({local_wait_page_ref:ref})).error_code,'stale_observation');
      }
    } else {
      assert.notEqual(b.status,'completed_known',fault);
      assert.ok(!b.result?.elements,fault);
    }
    assert.equal(f.writes,0);
  }
});

test('PDF wait can reuse fresh discovery identity but must read a new page, never its old value', async t => {
  for (const fault of ['ok','expired','ambiguous','title','total','changed','malformed','text']) {
    const initial = {window_title:'Report.pdf',screenshot_frame_valid:true,native_navigation_count:2,
      elements:[...[1,2].map(n=>({role:'AXPage',label:'第 '+n+' 页',element_token:'nav:'+crypto.randomUUID()+':'+n,
        actions:['AXScrollToVisible']})),{role:'AXWindow',label:'Report.pdf – 页码：1/2'}]};
    if (fault==='ambiguous') initial.elements.push({role:'AXStaticText',label:'Report.pdf 1/2'});
    const f = await feedbackFixture(t,initial,(...a)=>a.length===3 ? 1 :
      JSON.stringify({frames:1,changes:0,video:true}),'com.apple.Preview');
    let page=1;
    const adapter = new McpDriverAdapter({
      navigationSurface:(pid,window_id)=>({pid,window_id,title:'Report.pdf',on_current_space:true,
        is_on_screen:true,is_minimized:false,bounds:{x:0,y:0,width:300,height:200}}),
      pageStatus:()=>({documentKey:fault==='changed' && page===2?'other':'first',caption:'Report.pdf – 页码：'+page+'/2'}),
    });
    adapter.driver={};
    adapter.setEnabled(true);
    f.broker.driver.pageFeedback = adapter.pageFeedback.bind(adapter);
    const read = payload => f.broker.handle(f.request('observe',{target_ref:f.target,...payload}));
    const full = await read();
    assert.equal(full.status,'completed_known');
    assert.equal(full.result.page_status_ready,undefined);
    assert.equal(f.reads,2);
    if (fault==='expired') f.broker.taskGrants.get('gui_'+'d'.repeat(32)).last_observations['com.apple.Preview'].at -= 3000;
    page=2;
    initial.elements[2].label='Report.pdf – 页码：2/2';
    const anchors = [fault==='title'?'Other':'Report',fault==='total'?'/3':'/2'];
    const receipt = await read({local_wait_probe:true,...(fault==='text'?{}:
      {local_wait_page_anchors:fault==='malformed'?[7,'/2']:anchors})});
    if (['changed','malformed'].includes(fault)) {
      assert.equal(receipt.error_code,fault==='changed'?'stale_observation':'protocol_error');
    } else {
      assert.equal(receipt.status,'completed_known',fault);
      assert.equal(!!receipt.result.native_page_status,fault==='ok',fault);
      assert.equal(f.reads,fault==='ok'?2:3,fault);
      assert.equal(receipt.result.elements.find(e=>e.role==='AXWindow').label,'Report.pdf – 页码：2/2');
    }
    assert.equal(f.writes,0);
  }
});

test('feedback never releases a stale frame if the process changes while the driver reads', async t => {
  const f = await feedbackFixture(t);
  f.onRead = () => { f.current = null; };
  const action = await f.click();
  const result = await f.read(action);
  assert.equal(result.error_code, 'stale_observation');
  assert.equal(result.result?.elements, undefined);
  assert.equal(f.writes, 1);
  assert.equal(f.reads, 2);
  assert.equal(f.broker.pendingApproval, null);
});

test('window observation cannot address a token present only in a nested global snapshot', async t => {
  const f = await feedbackFixture(t);
  assert.equal(f.first.result.snapshot, undefined);
  const result = await f.broker.handle(f.request('click_element', {target_ref: f.target,
    observation_id: f.first.result.observation_ref, element_id: 'menu-outside-target'}));
  assert.equal(result.error_code, 'stale_observation');
  assert.equal(f.writes, 0);
});

test('unique running-app discovery skips the installed catalog only for an exact task query', async t => {
  const f = await feedbackFixture(t);
  const app = { ...f.current, ready: true, active: false };
  f.broker.runningApplications = () => [app];
  const search = args => f.broker.handle(f.request('list_apps', {query: 'Fixture', prefer_running: true, ...args}));
  for (const query of ['Fixture', 'FIXTURE.APP', '  fixture  ']) {
    const {result} = await search({query});
    assert.equal(result.discovery.scope, 'running_exact');
    assert.equal(result.discovery.selection_required, false);
    assert.equal(result.apps.length, 1);
    assert.equal(result.apps[0].name, 'Fixture');
    assert.equal(result.apps[0].pid, undefined);
    assert.equal(result.apps[0].process_start_identity, undefined);
    assert.equal(f.lists, 1);
  }
  for (const args of [{query: 'Fixt'}, {query: ''}, {cursor: 1}, {prefer_running: false}]) {
    const before = f.lists;
    const {result} = await search(args);
    assert.notEqual(result.discovery.scope, 'running_exact');
    assert.equal(f.lists, before + 1);
  }
  f.broker.runningApplications = () => { throw Error('not available'); };
  assert.equal((await search()).result.discovery.scope, 'installed_and_running');
});

test('an exact package name resolves the localized running process and never hides a collision', async t => {
  const f = await feedbackFixture(t);
  const localized = {...f.current, name: '本地看板', bundle_name: 'Fixture', ready: true, active: false};
  const search = query => f.broker.handle(f.request('list_apps', {query, prefer_running: true}));
  f.broker.runningApplications = query => {
    assert.equal(query, 'fixture');
    return [localized];
  };
  const before = f.lists;
  const {result} = await search('  FIXTURE  ');
  assert.equal(result.discovery.scope, 'running_exact');
  assert.equal(result.discovery.selection_required, false);
  assert.equal(f.lists, before);
  assert.equal(result.apps[0].name, '本地看板');
  assert.deepEqual(result.apps[0].aliases, ['Fixture']);
  assert.equal(result.apps[0].bundle_name, undefined);
  assert.equal(result.apps[0].launch_path, undefined);
  for (const other of [
    {name:'Fixture', bundle_id:'other.bundle', pid:91},
    {name:'Other', bundle_name:'Fixture', bundle_id:'another.bundle', pid:92},
  ]) {
    f.broker.runningApplications = () => [localized, other];
    const collision = (await search('Fixture')).result;
    assert.equal(collision.discovery.scope, 'installed_and_running');
    assert.equal(collision.discovery.selection_required, true);
  }
  f.broker.runningApplications = () => [localized];
  assert.equal((await search('Fixt')).result.discovery.scope, 'installed_and_running');
  assert.equal(f.writes, 0);
});

test('ambiguous, starting and departed running apps require selection even if the driver returns one app', async t => {
  const f = await feedbackFixture(t);
  const app = { ...f.current, ready: true };
  for (const apps of [
    [app, { ...app, pid: 43, bundle_id: 'different.app' }],
    [app, { ...app, pid: 43, name: 'Other name' }],
    [{...app, ready: false}], [{...app, pid: 43}],
  ]) {
    f.broker.runningApplications = () => apps;
    const {result} = await f.broker.handle(f.request('list_apps', {query: 'Fixture', prefer_running: true}));
    assert.equal(result.discovery.scope, 'installed_and_running');
    assert.equal(result.discovery.selection_required, true);
    assert.equal(result.apps.length, 1);
  }
  assert.equal(f.lists, 5);
  assert.equal(f.writes, 0);
});

test('application discovery binds process identities only on the returned page', async t => {
  const f = await feedbackFixture(t);
  const initial = f.broker.targets.size;
  const original = f.broker.driver.call;
  const apps = Array.from({ length: 600 }, (_, i) => ({
    name: 'Other ' + String(i).padStart(3, '0'), bundle_id: 'other.' + i, pid: i + 1000, running: true,
  }));
  f.broker.driver.call = async (tool, ...args) => tool === 'list_apps' ? {apps} : original(tool, ...args);
  let checked = 0;
  const current = f.broker.runningProcess;
  f.broker.runningProcess = pid => {
    if (pid === 42) return current(pid);
    checked++;
    return {...apps[pid - 1000], process_start_identity: 'mac:1000:1'};
  };
  const response = await f.broker.handle(f.request('list_apps', {query: 'Other', cursor: 4, limit: 3}));
  assert.equal(response.result.page.total, 600);
  assert.equal(response.result.page.next_cursor, 7);
  assert.equal(checked, 3);
  assert.equal(f.broker.targets.size, initial + 3);
  assert.equal((await f.click()).status, 'completed_known');
});

test('automatic feedback consumes only the latest same-task, same-window, same-service receipt', async t => {
  const f = await feedbackFixture(t);
  const action = await f.click();
  assert.equal(action.status, 'completed_known');
  assert.equal(f.lists, 1, 'native validation must not enumerate applications again');
  for (const extra of [{target_ref: f.other}, {screenshot_service: 'other'}, {feedback_for: 'b'.repeat(32)}]) {
    assert.equal((await f.read(action, extra)).error_code, 'feedback_unavailable');
    assert.equal(f.broker.pendingApproval, null);
  }
  assert.equal(f.reads, 1);
  assert.equal((await f.read(action)).status, 'completed_known');
  assert.equal((await f.click()).error_code, 'stale_observation');
  assert.equal(f.writes, 1);
  assert.equal(f.broker.pendingApproval, null);
  assert.equal((await f.read(action)).error_code, 'feedback_unavailable');
  assert.equal(f.reads, 2);
  assert.equal(f.writes, 1);
});

test('background dispatch never retries a partial ledger write or leaves an input in flight', async t => {
  const f = await feedbackFixture(t);
  const append = fs.appendFileSync;
  let attempts = 0;
  t.mock.method(fs, 'appendFileSync', (file, line, options) => {
    if (file !== f.broker.ledgerPath || JSON.parse(line).status !== 'dispatching')
      return append(file, line, options);
    attempts++;
    throw Object.assign(new Error('write interrupted'), {code:'ENOENT', syscall:'write'});
  });
  await assert.rejects(f.click(), /write interrupted/);
  assert.equal(attempts, 1);
  assert.equal(f.writes, 0);
  assert.equal(f.broker.inflight.size, 0);
  assert.equal(f.broker.dispatch.running.size, 0);
});

test('background dispatch rechecks a single process snapshot after the driver yields', async t => {
  for (const [change, expected] of [
    [{}, null], [{active:true}, 'background_unavailable'], [{active:undefined}, 'background_unavailable'],
    [{process_start_identity:'mac:1000:9999'}, 'target_not_found'], [null, 'target_not_found'],
  ]) {
    const f = await feedbackFixture(t);
    f.broker.backgroundOnly = true;
    const call = f.broker.driver.call;
    let probes = 0, final;
    f.broker.runningProcess = () => { probes++; return f.current; };
    f.broker.driver.call = async (tool, args, beforeInput) => {
      if (tool === 'click') {
        await Promise.resolve();
        f.current = change && {...f.current, ...change};
        probes = 0;
        final = beforeInput();
        if (final) throw Object.assign(new Error(final), {code:'failed_known', safeCode:final});
      }
      return call(tool, args);
    };
    await f.click();
    assert.equal(final, expected);
    assert.equal(probes, 1);
    assert.equal(f.writes, Number(!expected));
  }
});

test('background dispatch sees layout revocation on the same poll that starts feedback', async t => {
  for (const structural of [false, true]) {
    let inGate = false, reads = 0, final;
    const f = await feedbackFixture(t, null, (...args) => {
      if (args.length === 3) return 7;
      if (args.length === 1) return;
      if (inGate) reads++;
      return JSON.stringify({frames:3, changes:0, structural:inGate && structural});
    });
    f.broker.backgroundOnly = true;
    const call = f.broker.driver.call;
    const adapter = new McpDriverAdapter({executable:permissions._driver_identity.binary_path});
    adapter.call = async (tool, args, beforeInput) => {
      if (tool === 'click') {
        inGate = true;
        try { final = beforeInput(); } finally { inGate = false; }
        if (final) throw Object.assign(new Error(final), {code:'failed_known', safeCode:final});
      }
      return call(tool, args);
    };
    f.broker.driver = adapter;
    const result = await f.click();
    assert.equal(final, structural ? 'stale_observation' : null, result.error_code);
    assert.equal(reads, 1);
    assert.equal(f.writes, Number(!structural));
  }
});

test('native process revalidation fails closed even for same-second PID reuse before click and feedback', async t => {
  for (const after of [false, true]) {
    for (const change of [null, {process_start_identity: 'mac:1000:1235'}, {pid: 99}, {bundle_id: 'another.app'}]) {
      const f = await feedbackFixture(t);
      const action = after && await f.click();
      f.current = change && {...f.current, ...change};
      const response = after ? await f.read(action) : await f.click();
      assert.equal(response.error_code, 'target_not_found');
      assert.equal(f.lists, 1);
      assert.equal(f.writes, Number(after));
      assert.equal(f.reads, 1);
      assert.equal(f.broker.pendingApproval, null);
    }
  }
});

test('expired or revoked action feedback never starts a renewal or captures a frame', async t => {
  for (const reason of ['expiry', 'takeover', 'during_motion_wait']) {
    const f = await feedbackFixture(t);
    if (reason === 'during_motion_wait') f.broker.watchWindow = () => async () => {
      f.broker.revoke('user_takeover');
      return 'changed';
    };
    const action = await f.click();
    if (reason === 'expiry') f.broker.taskGrants.get('task').expires_at = 0;
    if (reason === 'takeover') f.broker.revoke('user_takeover');
    const response = await f.read(action);
    assert.notEqual(response.status, 'completed_known');
    assert.equal(f.broker.pendingApproval, null);
    assert.equal(f.reads, 1);
    assert.equal(f.writes, 1);
  }
});

test('write preflight rejects a reused pid with a changed process-start identity', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-process-reuse-'));
  let start = 'start-1';
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => {
    if (tool === 'check_permissions') return permissions;
    if (tool === 'list_apps') return { apps: [{ bundle_id: 'fixture.app', pid: 42, process_start_identity: start, running: true }] };
    if (tool === 'list_windows') return { windows: [{ pid: 42, window_id: 7, bounds: { x: 0, y: 0, width: 50, height: 50 } }] };
    return {};
  } } }));
  const apps = await broker.handle(message(broker, 'list_apps', { task_id: 'task' }));
  const windows = await broker.handle({ ...message(broker, 'list_windows', { task_id: 'task', target_ref: apps.result.apps[0].target_ref }), request_id: 'b'.repeat(32) });
  start = 'start-2';
  const action = { ...message(broker, 'press_key', { task_id: 'task', target_ref: windows.result.windows[0].target_ref, key: 'escape' }), request_id: 'c'.repeat(32) };
  const result = await requestAndApprove(broker, action, 'task', 'press_key');
  assert.equal(result.error_code, 'target_not_found');
});

test('write preflight rejects a running target when no trusted process-start identity exists', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-process-identity-missing-'));
  const missingPid = 999999;
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => {
    if (tool === 'check_permissions') return permissions;
    if (tool === 'list_apps') return { apps: [{ bundle_id: 'fixture.app', pid: missingPid, running: true }] };
    if (tool === 'list_windows') return { windows: [{ pid: missingPid, window_id: 7, bounds: { x: 0, y: 0, width: 50, height: 50 } }] };
    return {};
  } } }));
  const apps = await broker.handle(message(broker, 'list_apps', { task_id: 'task' }));
  const windows = await broker.handle({ ...message(broker, 'list_windows', { task_id: 'task', target_ref: apps.result.apps[0].target_ref }), request_id: 'b'.repeat(32) });
  const result = await requestAndApprove(broker, { ...message(broker, 'press_key', {
    task_id: 'task', target_ref: windows.result.windows[0].target_ref, key: 'escape',
  }), request_id: 'c'.repeat(32) }, 'task', 'press_key');
  assert.equal(result.error_code, 'target_identity_unavailable');
});

test('unknown app authorization intent falls back to an exact per-action approval', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-exact-approval-'));
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => {
    if (tool === 'check_permissions') return permissions;
    if (tool === 'list_apps') return { apps: [{ bundle_id: 'fixture.app', pid: 42, process_start_identity: 'start-1', running: true }] };
    if (tool === 'list_windows') return { windows: [{ pid: 42, window_id: 7, bounds: { x: 0, y: 0, width: 50, height: 50 } }] };
    if (tool === 'get_window_state') return { snapshot: { elements: [{ element_token: 's00000001:1' }] } };
    return {};
  } } }));
  const apps = await broker.handle(message(broker, 'list_apps', { task_id: 'task' }));
  const windows = await broker.handle({ ...message(broker, 'list_windows', { task_id: 'task', target_ref: apps.result.apps[0].target_ref }), request_id: 'b'.repeat(32) });
  const targetRef = windows.result.windows[0].target_ref;
  const observed = await requestAndApprove(broker, { ...message(broker, 'observe', { task_id: 'task', target_ref: targetRef }), request_id: 'c'.repeat(32) }, 'task', 'observe');
  const request = { ...message(broker, 'set_value', {
    task_id: 'task', target_ref: targetRef, observation_id: observed.result.observation_ref,
    element_id: 's00000001:1', text: 'hello', authorization: {
      purpose: 'application_interaction', display_name: 'Fixture', target_label: 'fill form',
    },
  }), request_id: 'd'.repeat(32) };
  const pending = broker.handle(request);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(broker.publicState().status, 'waiting_for_approval');
  assert.equal(broker.publicState().pending_approval.operation, 'set_value');
  approve(broker, 'task', 'set_value');
  assert.equal((await pending).status, 'completed_known');
  assert.equal(broker.taskGrants.has('task'), false);
});

test('caller disconnect cancels a pending observe and makes late approval invalid', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-disconnect-observe-'));
  let observes = 0;
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => {
    if (tool === 'check_permissions') return permissions;
    if (tool === 'list_apps') return { apps: [{ bundle_id: 'fixture.app', pid: 42, process_start_identity: 'start-1', running: true }] };
    if (tool === 'list_windows') return { windows: [{ pid: 42, window_id: 7, bounds: { x: 0, y: 0, width: 50, height: 50 } }] };
    if (tool === 'get_window_state') { observes += 1; return {}; }
    return {};
  } } }));
  const apps = await broker.handle(message(broker, 'list_apps', { task_id: 'task' }));
  const windows = await broker.handle({ ...message(broker, 'list_windows', { task_id: 'task', target_ref: apps.result.apps[0].target_ref }), request_id: 'e'.repeat(32) });
  const owner = { id: 'client-observe', settled: false };
  const waiting = broker.handle({ ...message(broker, 'observe', { task_id: 'task', target_ref: windows.result.windows[0].target_ref }), request_id: 'b'.repeat(32) }, owner);
  await new Promise(resolve => setImmediate(resolve));
  const approval = broker.publicState().pending_approval;
  assert.equal(broker.cancelOwner(owner.id), true);
  assert.equal((await waiting).error_code, 'caller_disconnected');
  assert.equal(observes, 0);
  assert.throws(() => broker.grantPending({
    approval_id: approval.approval_id, task_id: 'task', operation: 'observe', parameter_digest: approval.parameter_digest,
  }), /changed/);
});

test('disconnect after approval but before dispatch cancels with zero write dispatches', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-disconnect-before-dispatch-'));
  let writes = 0;
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => {
    if (tool === 'check_permissions') return permissions;
    if (tool === 'list_apps') return { apps: [{ bundle_id: 'fixture.app', pid: 42, process_start_identity: 'start-1', running: true }] };
    if (tool === 'press_key') writes += 1;
    return {};
  } } }));
  const apps = await broker.handle(message(broker, 'list_apps', { task_id: 'task' }));
  const owner = { id: 'client-write', settled: false };
  const waiting = broker.handle({ ...message(broker, 'press_key', {
    task_id: 'task', target_ref: apps.result.apps[0].target_ref, key: 'escape',
  }), request_id: 'b'.repeat(32) }, owner);
  await new Promise(resolve => setImmediate(resolve));
  approve(broker, 'task', 'press_key');
  broker.cancelOwner(owner.id);
  assert.equal((await waiting).error_code, 'caller_disconnected');
  assert.equal(writes, 0);
});

test('disconnect after write dispatch records unknown without replay', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-disconnect-after-dispatch-'));
  let writes = 0; let releaseWrite;
  const blocked = new Promise(resolve => { releaseWrite = resolve; });
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => {
    if (tool === 'check_permissions') return permissions;
    if (tool === 'list_apps') return { apps: [{ bundle_id: 'fixture.app', pid: 42, process_start_identity: 'start-1', running: true }] };
    if (tool === 'press_key') { writes += 1; await blocked; }
    return {};
  } } }));
  const apps = await broker.handle(message(broker, 'list_apps', { task_id: 'task' }));
  const owner = { id: 'client-dispatched', settled: false };
  const request = { ...message(broker, 'press_key', {
    task_id: 'task', target_ref: apps.result.apps[0].target_ref, key: 'escape',
  }), request_id: 'b'.repeat(32) };
  const waiting = broker.handle(request, owner);
  await new Promise(resolve => setImmediate(resolve)); approve(broker, 'task', 'press_key');
  while (writes === 0) await new Promise(resolve => setImmediate(resolve));
  broker.cancelOwner(owner.id); releaseWrite({});
  const result = await waiting;
  assert.equal(result.status, 'outcome_unknown');
  assert.equal(writes, 1);
  const duplicate = await broker.handle(request, owner);
  assert.equal(duplicate.status, 'outcome_unknown');
  assert.equal(writes, 1);
});

test('end_task is idempotent, task-scoped, and closes only its driver session', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-task-end-'));
  const ended = [];
  let failEndSession = false;
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async (tool, args) => {
    if (tool === 'check_permissions') return permissions;
    if (tool === 'launch_app') return { pid: tool.length + ended.length + 40, process_start_identity: `start-${ended.length}` };
    if (tool === 'end_session') {
      ended.push(args.session);
      if (failEndSession) throw new Error('cleanup failed');
      return { active: false };
    }
    return {};
  } } }));
  for (const taskId of ['task-a', 'task-b']) {
    const pending = broker.handle(message(broker, 'activate_app', {
      task_id: taskId, app: { bundle_id: 'com.netease.163music' }, delivery_mode: 'background',
      authorization: { purpose: 'media_search_play', display_name: 'Music', target_label: 'search', query: 'one' },
    }));
    await new Promise(resolve => setImmediate(resolve)); approve(broker, taskId, 'activate_app');
    assert.equal((await pending).status, 'completed_known');
  }
  assert.equal(broker.taskGrants.size, 2);
  broker.captures.set('bad-cleanup', { task_id: 'task-a', model_image_path: root });
  failEndSession = true;
  const terminal = { task_id: 'task-a', terminal_id: 'a'.repeat(64) };
  const first = await broker.handle({ ...message(broker, 'end_task', terminal), request_id: 'c'.repeat(32) });
  const repeated = await broker.handle({ ...message(broker, 'end_task', terminal), request_id: 'd'.repeat(32) });
  assert.equal(first.status, 'completed_known');
  assert.equal(first.result.driver_session_ended, false);
  assert.deepEqual(first.result.cleanup, { capture_file_failures: 1, driver_session_failed: true });
  assert.equal(repeated.result.already_ended, true);
  assert.equal(ended.length, 1);
  assert.equal(broker.taskGrants.has('task-a'), false);
  assert.equal(broker.taskGrants.has('task-b'), true);
  assert.equal(broker.captures.has('bad-cleanup'), false);
  assert.equal(broker.epoch, 1);
});

test('same chat gets a fresh native session after end, including overlapping old cleanup', async () => {
  const closed = new Set(); const calls = []; let reached; let resume;
  const entered = new Promise(resolve => { reached = resolve; });
  const barrier = new Promise(resolve => { resume = resolve; });
  const broker = ready(new ComputerBroker({ runtimeRoot: fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-session-turn-')), driver: { call: async (tool, args) => {
    if (tool === 'check_permissions') return permissions;
    calls.push({ tool, session: args.session });
    if (tool === 'end_session') { closed.add(args.session); reached(); await barrier; return { active: false }; }
    assert(!closed.has(args.session), 'closed native labels cannot be reused');
    return { apps: [{ bundle_id: 'fixture.app', pid: 42, process_start_identity: 'start-1', running: true }] };
  } } }));
  const request = (operation, fields = {}) => ({ ...message(broker, operation, { task_id: 'same-chat', ...fields }), request_id: crypto.randomBytes(16).toString('hex') });
  const first = await broker.handle(request('list_apps'));
  assert.equal(first.status, 'completed_known');
  const oldRef = first.result.apps[0].target_ref;
  const oldSession = calls.at(-1).session;
  const ending = broker.handle(request('end_task', { terminal_id: 'turn-one' })); await entered;
  const next = await broker.handle(request('list_apps'));
  assert.equal(next.status, 'completed_known');
  const nextRef = next.result.apps[0].target_ref;
  assert.notEqual(nextRef, oldRef);
  const nextSession = calls.at(-1).session; assert.notEqual(nextSession, oldSession);
  const expired = await broker.handle(request('activate_app', { target_ref: oldRef }));
  assert.equal(expired.error_code, 'target_not_found');
  assert.equal(expired.executed, false);
  resume(); await ending;
  assert.equal((await broker.handle(request('list_apps'))).result.apps[0].target_ref, nextRef);
  assert.equal(calls.at(-1).session, nextSession);
  const duplicate = await broker.handle(request('end_task', { terminal_id: 'turn-one' }));
  assert.equal(duplicate.result.already_ended, true);
  assert.equal((await broker.handle(request('list_apps'))).status, 'completed_known');
  assert.equal(calls.at(-1).session, nextSession);
  assert.equal(broker.grants.size, 0); assert.equal(broker.taskGrants.size, 0);
});

test('computer action and active-time budgets restart after a task ends', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-budget-window-'));
  let writes = 0;
  const broker = ready(new ComputerBroker({
    runtimeRoot: root,
    maxActions: 2,
    maxActiveMs: 10,
    driver: { call: async tool => {
      if (tool === 'check_permissions') return permissions;
      if (tool === 'list_apps') return { apps: [{ bundle_id: 'fixture.app', pid: 42, process_start_identity: 'start-1', running: true }] };
      if (tool === 'press_key') writes += 1;
      if (tool === 'end_session') return { active: false };
      return {};
    } },
  }));
  const taskId = 'same-chat-task';
  const discover = async requestId => broker.handle({
    ...message(broker, 'list_apps', { task_id: taskId }), request_id: requestId.repeat(32),
  });
  const press = async (targetRef, requestId) => requestAndApprove(broker, {
    ...message(broker, 'press_key', { task_id: taskId, target_ref: targetRef, key: 'escape' }),
    request_id: requestId.repeat(32),
  }, taskId, 'press_key');

  let apps = await discover('1');
  assert.equal((await press(apps.result.apps[0].target_ref, '2')).status, 'completed_known');
  broker.taskBudgets.get(taskId).started_at = 0;
  assert.equal((await press(apps.result.apps[0].target_ref, '3')).error_code, 'budget_exceeded');
  assert.equal(writes, 1);

  await broker.handle({
    ...message(broker, 'end_task', { task_id: taskId, terminal_id: 'f'.repeat(64) }),
    request_id: '4'.repeat(32),
  });
  assert.equal(broker.publicState().action_budget.used, 0);
  apps = await discover('5');
  assert.equal((await press(apps.result.apps[0].target_ref, '6')).status, 'completed_known');
  assert.equal(writes, 2);
});

test('app discovery exposes running apps only so targets are not buried in installed inventory', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-running-apps-'));
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => {
    if (tool === 'check_permissions') return permissions;
    if (tool === 'list_apps') return { apps: [
      { bundle_id: 'fixture.app', name: 'Fixture', pid: 42, running: true },
      { bundle_id: 'unused.app', name: 'Unused', running: false },
    ] };
    return {};
  } } }));
  const result = await broker.handle(message(broker, 'list_apps', { task_id: 'task', delivery_mode: 'background' }));
  assert.deepEqual(result.result.apps.map(app => app.bundle_id), ['fixture.app']);
  assert.equal('window_count' in result.result.apps[0], false);
  assert.equal(result.result.discovery.scope, 'running_only');
  assert.equal(result.result.discovery.installed_search_available, true);
  assert.equal(result.result.discovery.next_call.query, '<requested application name>');
});

test('discovery refs and semantic fingerprints are stable while real state changes remain visible', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-stable-discovery-'));
  let active = false;
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => {
    if (tool === 'check_permissions') return permissions;
    if (tool === 'list_apps') return { apps: [{ bundle_id: 'fixture.app', name: 'Fixture', pid: 42, process_start_identity: 'start-1', running: true, active }] };
    return {};
  } } }));
  const first = await broker.handle(message(broker, 'list_apps', { task_id: 'task' }));
  const second = await broker.handle({ ...message(broker, 'list_apps', { task_id: 'task' }), request_id: 'b'.repeat(32) });
  assert.equal(first.result.apps[0].target_ref, second.result.apps[0].target_ref);
  assert.equal(first.result.result_fingerprint, second.result.result_fingerprint);
  active = true;
  const changed = await broker.handle({ ...message(broker, 'list_apps', { task_id: 'task' }), request_id: 'c'.repeat(32) });
  assert.notEqual(first.result.result_fingerprint, changed.result.result_fingerprint);
});

test('discovery is sorted, bounded, pageable, and can find a non-running installed app', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-paged-discovery-'));
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => {
    if (tool === 'check_permissions') return permissions;
    if (tool === 'list_apps') return { apps: [
      { bundle_id: 'z.app', name: 'Zulu', pid: 2, running: true },
      { bundle_id: 'fixture.app', name: 'TCode Computer Fixture', running: false },
      { bundle_id: 'a.app', name: 'Alpha', pid: 1, running: true },
    ] };
    return {};
  } } }));
  const page = await broker.handle(message(broker, 'list_apps', { task_id: 'task', limit: 1 }));
  assert.equal(page.result.apps[0].name, 'Alpha');
  assert.equal(page.result.page.next_cursor, 1);
  const installed = await broker.handle({ ...message(broker, 'list_apps', { task_id: 'task', query: 'computer fixture' }), request_id: 'b'.repeat(32) });
  assert.equal(installed.result.apps[0].bundle_id, 'fixture.app');
  assert.equal(installed.result.apps[0].running, false);
});

test('installed app search matches its localized display name without exposing its path', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-localized-discovery-'));
  const bundle = path.join(root, 'Example.app');
  const localization = path.join(bundle, 'Contents', 'Resources', 'zh-Hans.lproj');
  fs.mkdirSync(localization, { recursive: true });
  fs.writeFileSync(path.join(localization, 'InfoPlist.strings'), '"CFBundleDisplayName" = "示例应用";\n', 'utf8');
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => {
    if (tool === 'check_permissions') return permissions;
    if (tool === 'list_apps') return { apps: [{ bundle_id: 'example.app', name: 'Example', launch_path: bundle, running: false }] };
    return {};
  } } }));
  const result = await broker.handle(message(broker, 'list_apps', { task_id: 'task', query: '示例应用' }));
  assert.equal(result.result.apps[0].bundle_id, 'example.app');
  assert.deepEqual(result.result.apps[0].aliases, ['示例应用']);
  assert.equal('launch_path' in result.result.apps[0], false);
});

test('host-issued target refs cannot cross task boundaries', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-target-owner-'));
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => {
    if (tool === 'check_permissions') return permissions;
    if (tool === 'list_apps') return { apps: [{ bundle_id: 'fixture.app', pid: 42, process_start_identity: 'start-1' }] };
    return {};
  } } }));
  const discovery = await broker.handle(message(broker, 'list_apps', { task_id: 'owner', delivery_mode: 'background' }));
  const targetRef = discovery.result.apps[0].target_ref;
  const stolen = await broker.handle(message(broker, 'list_windows', { task_id: 'other', target_ref: targetRef, delivery_mode: 'background' }));
  assert.equal(stolen.error_code, 'target_not_found');
});

test('driver evidence is returned for the task but persisted through a safe whitelist', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-evidence-')); const ledgerPath = path.join(root, 'ledger.jsonl');
  const broker = ready(new ComputerBroker({ runtimeRoot: root, ledgerPath, driver: { call: async tool => {
    if (tool === 'check_permissions') return permissions;
    throw Object.assign(new Error('rejected'), { code: 'failed_known', safeCode: 'failed_known', evidence: {
      raw_code: 'focus_lost', raw_message: 'private window title', effect: 'Refused', actual_delivery: 'foreground',
    } });
  } } }));
  const action = message(broker, 'type_text', { task_id: 'task', app: { bundle_id: 'fixture.app' }, text: 'fixture', delivery_mode: 'background' });
  const result = await requestAndApprove(broker, action, 'task', 'type_text');
  assert.equal(result.result.driver_error.raw_code, 'focus_lost');
  const persisted = fs.readFileSync(ledgerPath, 'utf8');
  assert.equal(persisted.includes('focus_lost'), true); assert.equal(persisted.includes('private window title'), false);
});

test('explicit navigation capability reuses one approval across search, results, selection and playback', async () => {
  for (const bundle_id of ['generic.browser', 'generic.player']) {
    const app = { bundle_id, pid: 42, process_start_identity: 'start-1' };
    const bounds = { x: 0, y: 0, width: 50, height: 50 };
    let writes = 0; let phase = 'search';
    const broker = ready(new ComputerBroker({ runtimeRoot: fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-navigation-')), driver: { call: async tool => {
      if (tool === 'check_permissions') return permissions;
      if (tool === 'list_apps') return { apps: [app] };
      if (tool === 'list_windows') return { windows: [{ pid: 42, window_id: 7, bounds }] };
      if (tool === 'get_window_state') return { capture_id: crypto.randomBytes(8).toString('hex'), elements: [
        { element_token: 'root', role: 'AXWindow' }, { element_token: 'send', role: 'AXButton', label: 'Send' },
        { element_token: 'phase', role: 'AXStaticText', label: phase },
      ], window_bounds: bounds, screenshot_width: 100, screenshot_height: 100, _image: fakePng(100, 100) };
      if (tool === 'press_key') phase = 'results';
      if (tool === 'click') { assert.equal(phase, 'results'); phase = 'selected'; }
      if (tool === 'double_click') { assert.equal(phase, 'selected'); phase = 'playing'; }
      writes++; return {};
    } } }));
    const intent = { task_id: 'task', text: '搜索山丘并播放', turn_id: 'turn-human', user_message_id: 'human' };
    const proof = crypto.createHmac('sha256', Buffer.from(broker.secret, 'hex')).update(JSON.stringify(intent)).digest('hex');
    const request = (operation, payload = {}) => ({ ...message(broker, operation, { task_id: 'task', task_consent_required: true,
      task_intent: intent, task_intent_proof: proof, delivery_mode: 'foreground', ...payload }), request_id: crypto.randomBytes(16).toString('hex') });
    const apps = await broker.handle(request('list_apps'));
    const first = broker.handle(request('activate_app', { target_ref: apps.result.apps[0].target_ref }));
    await new Promise(resolve => setImmediate(resolve));
    const approval = broker.publicState().pending_approval;
    broker.grantPending({ ...approval, navigation: true });
    const target_ref = (await first).result.window_target_ref;
    for (const [operation, args] of [
      ['type_text', { text: '山丘' }], ['press_key', { key: 'return' }],
      ['click_at', { x: 20, y: 20, coordinate_space: 'pixel', reference_width: 100, reference_height: 100 }],
      ['double_click', { x: 30, y: 30, coordinate_space: 'pixel', reference_width: 100, reference_height: 100 }],
    ]) {
      const observed = await broker.handle(request('observe', { target_ref }));
      const pending = broker.handle(request(operation, { target_ref, observation_id: observed.result.observation_ref, ...args }));
      await new Promise(resolve => setImmediate(resolve));
      assert.equal(broker.publicState().pending_approval, null, operation);
      assert.equal((await pending).status, 'completed_known', operation);
    }
    assert.equal(broker.taskGrants.get('task').commit_attempted, undefined);
    assert.equal(phase, 'playing');
    assert.equal(fs.readFileSync(broker.ledgerPath, 'utf8').split('\n').filter(line => line.includes('"event":"approval"')).length, 1);
    assert.equal((await broker.handle(request('observe', { target_ref, task_id: 'other' }))).error_code, 'target_not_found');
    const observed = await broker.handle(request('observe', { target_ref }));
    const send = broker.handle(request('click_element', { target_ref, observation_id: observed.result.observation_ref, element_id: 'send' }));
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(broker.publicState().pending_approval.operation, 'click_element');
    broker.rejectPending(broker.publicState().pending_approval);
    assert.equal((await send).status, 'rejected');
    const count = writes;
    broker.revoke('test');
    assert.equal((await broker.handle(request('click_at', { target_ref, observation_id: observed.result.observation_ref,
      x: 20, y: 20, coordinate_space: 'pixel', reference_width: 100, reference_height: 100 }))).status, 'rejected');
    assert.equal(writes, count);
  }
});

test('explicit single-message capability binds intent and consumes Enter/click equivalently before an unknown receipt', async () => {
  for (const firstOperation of ['press_key', 'click_element']) {
    const app = { bundle_id: 'generic.messenger', pid: 42, process_start_identity: 'start-1' };
    const bounds = { x: 0, y: 0, width: 50, height: 50 };
    let body = ''; let sends = 0;
    const broker = ready(new ComputerBroker({ runtimeRoot: fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-message-capability-')), driver: { call: async (tool, args) => {
      if (tool === 'check_permissions') return permissions;
      if (tool === 'list_apps') return { apps: [app] };
      if (tool === 'list_windows') return { windows: [{ pid: 42, window_id: 7, bounds }] };
      if (tool === 'get_window_state') return { elements: [
        { element_token: 'recipient', role: 'AXStaticText', label: '宝贝' },
        { element_token: 'body', role: 'AXTextArea', label: body },
        { element_token: 'send', role: 'AXButton', label: 'Send' },
      ] };
      if (tool === 'type_text' && args.text === '你好') body = args.text;
      if (tool === 'press_key' || tool === 'click' && args.element_token === 'send') {
        sends++; throw Object.assign(new Error('unknown native send'), { code: 'outcome_unknown' });
      }
      return {};
    } } }));
    const intent = { task_id: 'task', text: '给宝贝发送你好一次', turn_id: 'turn-human', user_message_id: 'human' };
    const proof = crypto.createHmac('sha256', Buffer.from(broker.secret, 'hex')).update(JSON.stringify(intent)).digest('hex');
    const request = (operation, payload = {}) => ({ ...message(broker, operation, { task_id: 'task', task_consent_required: true,
      task_intent: intent, task_intent_proof: proof, delivery_mode: 'foreground', ...payload }), request_id: crypto.randomBytes(16).toString('hex') });
    const apps = await broker.handle(request('list_apps'));
    const first = broker.handle(request('activate_app', { target_ref: apps.result.apps[0].target_ref }));
    await new Promise(resolve => setImmediate(resolve));
    const approval = broker.publicState().pending_approval;
    assert.throws(() => broker.grantPending({ ...approval, single_message: { recipient: '别人', text: '你好' } }));
    broker.grantPending({ ...approval, single_message: { recipient: '宝贝', text: '你好' } });
    const target_ref = (await first).result.window_target_ref;
    const observe = () => broker.handle(request('observe', { target_ref }));
    await observe();
    assert.equal((await broker.handle(request('type_text', { target_ref, text: '宝贝' }))).status, 'completed_known');
    await observe();
    assert.equal((await broker.handle(request('type_text', { target_ref, text: '你好' }))).status, 'completed_known');
    const observed = await observe();
    const sendArgs = firstOperation === 'press_key' ? { key: 'return' } : { element_id: 'send' };
    const pending = broker.handle(request(firstOperation, { target_ref, observation_id: observed.result.observation_ref, ...sendArgs }));
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(broker.publicState().pending_approval, null);
    assert.equal((await pending).status, 'outcome_unknown');
    const fresh = await observe();
    const alternate = firstOperation === 'press_key' ? 'click_element' : 'press_key';
    const result = await broker.handle(request(alternate, { target_ref, observation_id: fresh.result.observation_ref,
      ...(alternate === 'press_key' ? { key: 'return' } : { element_id: 'send' }) }));
    assert.equal(result.error_code, 'commit_already_attempted');
    assert.equal(sends, 1);
    assert.equal(broker.taskGrants.get('task').commit_attempted.intent_id, broker.taskGrants.get('task').commit_intent_id);
    assert.equal(fs.readFileSync(broker.ledgerPath, 'utf8').split('\n').filter(line => line.includes('"event":"approval"')).length, 1);
  }
});

test('trusted human intent enters Host approval and resumes the original call without model permission fields', async () => {
  for (const bundle_id of ['fixture.app', 'com.netease.163music', 'com.tencent.xinWeChat']) {
    const app = { bundle_id, pid: 42, process_start_identity: 'start-1' };
    const writes = [];
    const bounds = { x: 0, y: 0, width: 50, height: 50 };
    const broker = ready(new ComputerBroker({ runtimeRoot: fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-human-intent-')), driver: { call: async (tool, args) => {
      if (tool === 'check_permissions') return permissions;
      if (tool === 'list_apps') return { apps: [app] };
      if (tool === 'list_windows') return { windows: [{ pid: 42, window_id: 7, bounds }] };
      if (tool === 'get_window_state') return { capture_id: crypto.randomBytes(8).toString('hex'), elements: [
        { element_token: 's1:0', label: 'Fixture window', role: 'AXWindow', depth: 0, screenshot_frame: { x: 0, y: 0, w: 100, h: 100 } },
        { element_token: 's1:1', label: 'Item', role: 'AXButton', depth: 1, screenshot_frame: { x: 10, y: 10, w: 20, h: 20 } },
        { element_token: 's1:2', label: 'Send' },
      ], window_bounds: bounds, screenshot_width: 100, screenshot_height: 100, _image: fakePng(100, 100) };
      writes.push({ tool, args }); return {};
    } } }));
    const intent = { task_id: 'task', text: 'PRIVATE-HUMAN-TASK', turn_id: 'turn-human', user_message_id: 'human' };
    const proof = crypto.createHmac('sha256', Buffer.from(broker.secret, 'hex')).update(JSON.stringify(intent)).digest('hex');
    const request = (operation, payload = {}) => ({ ...message(broker, operation, { task_id: 'task', task_consent_required: true,
      task_intent: intent, task_intent_proof: proof, delivery_mode: 'foreground', ...payload }), request_id: crypto.randomBytes(16).toString('hex') });
    const apps = await broker.handle(request('list_apps'));
    const target_ref = apps.result.apps[0].target_ref;
    assert.equal((await broker.handle(request('activate_app', { target_ref, task_intent_proof: '0'.repeat(64) }))).error_code, 'task_intent_invalid');
    assert.equal(broker.publicState().pending_approval, null); assert.equal(writes.length, 0);
    assert.equal((await broker.handle(request('activate_app', { target_ref, task_id: 'other-task' }))).error_code, 'target_not_found');
    const first = request('activate_app', { target_ref });
    const pendingResult = broker.handle(first);
    await new Promise(resolve => setImmediate(resolve));
    const pending = broker.publicState().pending_approval;
    assert.equal(pending.operation, 'activate_app'); assert.equal(writes.length, 0);
    assert.match(pending.action_summary.allowed, /PRIVATE-HUMAN-TASK/);
    assert.equal(JSON.stringify(broker.publicState({ forModel: true })).includes(intent.text), false);
    approve(broker, 'task', 'activate_app');
    const activated = await pendingResult;
    assert.equal(activated.action_id, first.action_id); assert.equal(activated.status, 'completed_known');
    assert.equal(writes.length, 1);
    assert.equal((await broker.handle(first)).action_id, first.action_id); assert.equal(writes.length, 1);
    const windows = await broker.handle(request('list_windows', { target_ref }));
    const windowRef = windows.result.windows[0].target_ref;
    const observe = () => broker.handle(request('observe', { target_ref: windowRef }));
    const observed = await observe(); assert.equal(broker.publicState().pending_approval, null);
    const action = request('double_click', { target_ref: windowRef, observation_id: observed.result.observation_ref, element_id: 's1:1' });
    const actionResult = broker.handle(action);
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(broker.publicState().pending_approval, null);
    assert.equal((await actionResult).status, 'completed_known');
    const next = await observe();
    assert.equal((await broker.handle(request('double_click', { target_ref: windowRef, observation_id: next.result.observation_ref, element_id: 's1:1' }))).status, 'completed_known');
    assert.equal(broker.publicState().pending_approval, null);
    for (const operation of ['right_click', 'open_menu', 'select_option', 'click_element']) {
      const current = await observe();
      assert.equal((await broker.handle(request(operation, { target_ref: windowRef, observation_id: current.result.observation_ref, element_id: 's1:1' }))).status, 'completed_known');
      assert.equal(broker.publicState().pending_approval, null);
    }
    const pixelObservation = await observe();
    assert.equal((await broker.handle(request('right_click', { target_ref: windowRef, observation_id: pixelObservation.result.observation_ref,
      x: 20, y: 20, coordinate_space: 'pixel', reference_width: 100, reference_height: 100 }))).status, 'completed_known');
    assert.equal(broker.publicState().pending_approval, null);
    const forged = await broker.handle(request('observe', { target_ref: windowRef, task_intent_proof: '0'.repeat(64) }));
    assert.equal(forged.error_code, 'task_intent_invalid');
    const missing = await broker.handle(request('observe', { target_ref: windowRef, task_intent: undefined }));
    assert.equal(missing.error_code, 'task_intent_required');
    assert.equal(fs.readFileSync(broker.ledgerPath, 'utf8').includes(intent.text), false);
    const lastObserved = await observe();
    const late = broker.handle(request('click_element', { target_ref: windowRef, observation_id: lastObserved.result.observation_ref, element_id: 's1:2' }));
    await new Promise(resolve => setImmediate(resolve));
    const latePending = broker.publicState().pending_approval;
    await broker.handle(request('end_task', { terminal_id: 'finished' }));
    assert.equal((await late).status, 'cancelled');
    assert.throws(() => broker.grantPending({ approval_id: latePending.approval_id, task_id: 'task', operation: 'click_element', parameter_digest: latePending.parameter_digest }));
    assert.equal(writes.some(call => call.args.element_token === 's1:2'), false);
    assert.equal(broker.taskGrants.size, 0);
  }
});

test('continuous task reserves an approved commit even when its native outcome is unknown', async () => {
  const app = { bundle_id: 'fixture.app', pid: 42, process_start_identity: 'start-1' };
  const bounds = { x: 0, y: 0, width: 50, height: 50 };
  let sends = 0;
  const broker = ready(new ComputerBroker({ runtimeRoot: fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-task-commit-')), driver: { call: async tool => {
    if (tool === 'check_permissions') return permissions;
    if (tool === 'list_apps') return { apps: [app] };
    if (tool === 'list_windows') return { windows: [{ pid: 42, window_id: 7, bounds }] };
    if (tool === 'get_window_state') return { elements: [{ element_token: 's1:1', label: 'Send' }], window_bounds: bounds };
    sends++; throw Object.assign(new Error('unknown'), { code: 'outcome_unknown' });
  } } }));
  const task_intent = { task_id: 'task', text: 'Send exactly one fixture message', turn_id: 'turn-human', user_message_id: 'human' };
  const task_intent_proof = crypto.createHmac('sha256', Buffer.from(broker.secret, 'hex')).update(JSON.stringify(task_intent)).digest('hex');
  const request = (operation, args = {}) => ({ ...message(broker, operation, { task_id: 'task', task_intent, task_intent_proof, delivery_mode: 'foreground', ...args }), request_id: crypto.randomBytes(16).toString('hex') });
  const apps = await broker.handle(request('list_apps'));
  const windows = await broker.handle(request('list_windows', { target_ref: apps.result.apps[0].target_ref }));
  const target_ref = windows.result.windows[0].target_ref;
  const observed = await requestAndApprove(broker, request('observe', { target_ref }), 'task', 'observe');
  const result = await requestAndApprove(broker, request('click_element', { target_ref, observation_id: observed.result.observation_ref, element_id: 's1:1' }), 'task', 'click_element');
  assert.equal(result.status, 'outcome_unknown'); assert.equal(sends, 1);
  const fresh = await broker.handle(request('observe', { target_ref }));
  const retry = await broker.handle(request('press_key', { target_ref, observation_id: fresh.result.observation_ref, key: 'return' }));
  assert.equal(retry.error_code, 'commit_already_attempted'); assert.equal(sends, 1);
  assert.equal(broker.publicState().pending_approval, null);
});

test('foreground menus and atomic input retain the exact target without upgrading background or bypassing cancellation', async () => {
  for (const mode of ['foreground', 'double', 'click', 'type', 'replace', 'replace_revoked', 'key', 'background', 'token', 'open_menu', 'ended', 'revoked']) {
    const calls = [];
    const app = { bundle_id: 'fixture.app', pid: 42, process_start_identity: 'start-1' };
    const bounds = { x: 0, y: 0, width: 50, height: 50 };
    let broker;
    const request = (operation, payload = {}) => ({ ...message(broker, operation, { task_id: 'task', ...payload }), request_id: crypto.randomBytes(16).toString('hex') });
    broker = ready(new ComputerBroker({ runtimeRoot: fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-menu-focus-')), driver: { call: async (tool, args) => {
      if (tool === 'check_permissions') return permissions;
      if (tool === 'list_apps') return { apps: [app] };
      if (tool === 'list_windows') return { windows: [{ pid: 42, window_id: 7, bounds }] };
      if (tool === 'get_window_state') return { capture_id: 'cap', elements: [{ element_token: 's1:1', label: 'Item' }], window_bounds: bounds, screenshot_width: 100, screenshot_height: 100, _image: fakePng(100, 100) };
      if (tool === 'end_session') return {};
      calls.push({ tool, args });
      if (tool === 'press_key' && mode === 'replace_revoked') broker.revoke('test');
      if (tool === 'bring_to_front') {
        if (mode === 'ended') await broker.handle(request('end_task', { terminal_id: 'finished' }));
        if (mode === 'revoked') broker.revoke('test');
      }
      return {};
    } } }));
    const delivery_mode = mode === 'background' ? 'background' : 'foreground';
    const apps = await broker.handle(request('list_apps'));
    const windows = await broker.handle(request('list_windows', { target_ref: apps.result.apps[0].target_ref }));
    const target_ref = windows.result.windows[0].target_ref;
    const observed = await requestAndApprove(broker, request('observe', { target_ref, delivery_mode,
      authorization: { purpose: 'app_task', target_label: 'open Item menu', controls: [{ label: 'Item', operations: ['right_click', 'open_menu'] }] },
    }), 'task', 'observe');
    const operation = mode === 'open_menu' ? 'open_menu' : mode === 'double' ? 'double_click' : mode === 'click' ? 'click_at' : ['type', 'replace', 'replace_revoked'].includes(mode) ? 'type_text' : mode === 'key' ? 'press_key' : 'right_click';
    const token = mode === 'token' || mode === 'open_menu';
    const action = request(operation, { target_ref, delivery_mode, observation_id: observed.result.observation_ref,
      ...(['type', 'replace', 'replace_revoked'].includes(mode) ? { text: '山丘', ...(['replace', 'replace_revoked'].includes(mode) ? { input_mode: 'replace' } : {}) } : mode === 'key' ? { key: 'a', modifiers: ['cmd'] } : {}),
      ...(token ? { element_id: 's1:1' } : { x: 20, y: 20, coordinate_space: 'pixel', reference_width: 100, reference_height: 100 }),
    });
    const result = await requestAndApprove(broker, action, 'task', operation);
    if (mode === 'ended' || mode === 'revoked' || mode === 'replace_revoked') {
      assert.equal(result.status, 'outcome_unknown', mode);
      assert.deepEqual(calls.map(call => call.tool), mode === 'replace_revoked' ? ['bring_to_front', 'press_key'] : ['bring_to_front'], mode);
    } else {
      assert.equal(result.status, 'completed_known', JSON.stringify(result));
      const driverTool = operation === 'double_click' ? 'double_click' : operation === 'click_at' ? 'click' : ['type_text', 'press_key'].includes(operation) ? operation : 'right_click';
      assert.deepEqual(calls.map(call => call.tool), mode === 'replace' ? ['bring_to_front', 'press_key', 'type_text'] : ['foreground', 'double', 'click', 'type', 'key'].includes(mode) ? ['bring_to_front', driverTool] : [driverTool], mode);
      if (mode === 'replace') {
        assert.equal(calls[1].args.key, 'a'); assert.deepEqual(calls[1].args.modifiers, ['cmd']);
        assert.equal(calls[1].args.x, 20); assert.equal(calls[2].args.x, undefined);
        assert.equal(calls[2].args.y, undefined); assert.equal(calls[2].args.text, '山丘');
        assert.equal(calls[2].args.input_mode, undefined);
      }
      assert.equal(calls.at(-1).args.delivery_mode, delivery_mode);
      assert.equal(calls.at(-1).args.action, undefined);
    }
    for (const call of calls) { assert.equal(call.args.pid, 42); assert.equal(call.args.window_id, 7); }
    if (mode === 'foreground') {
      const ledger = fs.readFileSync(broker.ledgerPath, 'utf8');
      assert.equal(ledger.includes('exact_menu_target_foreground'), true);
    }
  }
});

test('atomic keyboard input consumes the exact image contract, scales once and rejects stale/moved captures', async () => {
  for (const scale of [1, 2]) for (const operation of ['type_text', 'press_key']) {
    let capture = 0; const writes = []; let moved = false;
    const app = { bundle_id: 'fixture.app', pid: 42, process_start_identity: 'start-1' };
    const bounds = { x: 0, y: 0, width: 100, height: 50 };
    const broker = ready(new ComputerBroker({ runtimeRoot: fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-atomic-')), driver: { call: async (tool, args) => {
      if (tool === 'check_permissions') return permissions;
      if (tool === 'list_apps') return { apps: [app] };
      if (tool === 'list_windows') return { windows: [{ pid: 42, window_id: 7, bounds: moved ? { ...bounds, x: 10 } : bounds }] };
      if (tool === 'get_window_state') return { capture_id: `cap-${++capture}`, elements: [], window_bounds: bounds,
        screenshot_width: 100 * scale, screenshot_height: 50 * scale, _image: fakePng(100 * scale, 50 * scale) };
      writes.push({ tool, args }); return {};
    } } }));
    const request = (op, fields = {}) => ({ ...message(broker, op, { task_id: 'task', delivery_mode: 'foreground', ...fields }), request_id: crypto.randomBytes(16).toString('hex') });
    const apps = await broker.handle(request('list_apps'));
    const windows = await broker.handle(request('list_windows', { target_ref: apps.result.apps[0].target_ref }));
    const target_ref = windows.result.windows[0].target_ref;
    const observe = () => requestAndApprove(broker, request('observe', { target_ref }), 'task', 'observe');
    const observed = await observe();
    const input = { target_ref, observation_id: observed.result.observation_ref, x: 0.25, y: 0.5,
      coordinate_space: 'normalized', reference_width: 100 * scale, reference_height: 50 * scale,
      ...(operation === 'type_text' ? { text: '山丘' } : { key: 'return' }) };
    assert.equal((await broker.handle(request(operation, { ...input, y: undefined }))).executed, false);
    assert.equal((await broker.handle(request(operation, { ...input, element_id: 's1:1' }))).executed, false);
    assert.equal(writes.length, 0);
    const result = await requestAndApprove(broker, request(operation, input), 'task', operation);
    assert.equal(result.status, 'completed_known', JSON.stringify(result));
    assert.equal(writes.length, 2); assert.equal(writes[0].tool, 'bring_to_front');
    assert.equal(writes[1].tool, operation);
    assert.equal(writes[1].args.x, 25 * scale); assert.equal(writes[1].args.y, 25 * scale);
    assert.equal(writes[1].args.window_id, 7); assert.equal(writes[1].args.reference_width, undefined);
    assert.equal(writes[1].args.capture_binding, undefined);
    const newer = await observe();
    assert.equal((await requestAndApprove(broker, request(operation, input), 'task', operation)).executed, false);
    assert.equal(writes.length, 2);
    const current = await observe(); moved = true;
    assert.equal((await requestAndApprove(broker, request(operation, { ...input, observation_id: current.result.observation_ref }), 'task', operation)).executed, false);
    assert.equal(writes.filter(item => item.tool === operation).length, 1);
    assert.notEqual(newer.result.observation_ref, current.result.observation_ref);
  }
});

test('end_task during asynchronous native preflight fences already-approved writes', async () => {
  for (const terminal of ['end_task', 'revoke']) {
  for (const inputOperation of ['double_click', 'type_text', 'press_key']) {
  for (const blockedTool of ['check_permissions', 'list_apps', 'list_windows']) {
    let block = false; let entered; let resume; let writes = 0;
    const reached = new Promise(resolve => { entered = resolve; });
    const barrier = new Promise(resolve => { resume = resolve; });
    const app = { bundle_id: 'fixture.app', pid: 42, process_start_identity: 'start-1' };
    const bounds = { x: 0, y: 0, width: 50, height: 50 };
    const broker = ready(new ComputerBroker({ runtimeRoot: fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-task-fence-')), driver: { call: async tool => {
      if (block && tool === blockedTool) { block = false; entered(); await barrier; }
      if (tool === 'check_permissions') return permissions;
      if (tool === 'list_apps') return { apps: [app] };
      if (tool === 'list_windows') return { windows: [{ pid: 42, window_id: 7, bounds }] };
      if (tool === 'get_window_state') return { capture_id: 'cap', elements: [{ element_token: 's1:1', label: 'Item' }], window_bounds: bounds, screenshot_width: 100, screenshot_height: 100, _image: fakePng(100, 100) };
      if (tool === 'end_session') return { active: false };
      writes += 1; return {};
    } } }));
    const request = (operation, payload) => ({ ...message(broker, operation, { task_id: 'task', ...payload }), request_id: crypto.randomBytes(16).toString('hex') });
    const apps = await broker.handle(request('list_apps', {}));
    const windows = await broker.handle(request('list_windows', { target_ref: apps.result.apps[0].target_ref }));
    const target_ref = windows.result.windows[0].target_ref;
    const observed = await requestAndApprove(broker, request('observe', { target_ref, authorization: { purpose: 'app_task', target_label: 'open Item', controls: [{ label: 'Item', operations: ['double_click'] }] } }), 'task', 'observe');
    const pixel = blockedTool === 'list_windows';
    const action = request(inputOperation, { target_ref, observation_id: observed.result.observation_ref,
      ...(inputOperation === 'type_text' ? { text: 'query' } : inputOperation === 'press_key' ? { key: 'return' } : {}),
      ...(pixel ? { x: 20, y: 20, coordinate_space: 'pixel', reference_width: 100, reference_height: 100 } : { element_id: 's1:1' }) });
    block = true;
    const result = requestAndApprove(broker, action, 'task', inputOperation);
    await reached;
    if (terminal === 'revoke') broker.revoke('test');
    else await broker.handle(request('end_task', { terminal_id: 'finished' }));
    resume();
    const response = await result;
    assert.equal(response.executed, false, blockedTool);
    assert.equal(response.status, 'cancelled', `${terminal}/${inputOperation}/${blockedTool}`);
    assert.equal(writes, 0, blockedTool);
    assert.equal(broker.publicState().pending_approval, null);
    assert.equal(broker.grants.size, 0);
  }
  }
  }
});

test('every task purpose requires exact approval for commit keys, controls and unknown coordinates', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-commit-boundaries-'));
  const file = path.join(root, 'fixture.txt'); fs.writeFileSync(file, 'fixture');
  for (const [bundle_id, authorization] of [
    ['fixture.app', { purpose: 'app_task', target_label: 'task', controls: [{ label: 'Send', operations: ['click_element'] }] }],
    ['com.netease.163music', { purpose: 'media_search_play', query: '山丘' }],
    ['com.apple.finder', { purpose: 'local_document_read', file_root: root, file_path: file }],
    ['com.tencent.xinWeChat', { purpose: 'direct_message_send', recipient: '宝贝', message_text: '你好' }],
  ]) {
    let writes = 0;
    const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => {
      if (tool === 'check_permissions') return permissions;
      if (tool === 'get_window_state') return { elements: [{ element_token: 's1:1', label: 'Send' }] };
      writes += 1; return {};
    } } }));
    const base = { task_id: 'task', app: { bundle_id, pid: 42, process_start_identity: 'same-second' }, window: { window_id: 7 } };
    const request = (operation, extra) => ({ ...message(broker, operation, { ...base, ...extra }), request_id: crypto.randomBytes(16).toString('hex') });
    const observed = await requestAndApprove(broker, request('observe', { authorization: { display_name: 'fixture', target_label: 'bounded task', ...authorization } }), 'task', 'observe');
    assert.ok(broker.taskGrants.get('task'));
    for (const [operation, extra] of [
      ['click_element', { element_id: 's1:1' }], ['press_key', { key: 'return' }], ['press_key', { key: 'space' }],
      ['click_at', { x: 0.5, y: 0.5, coordinate_space: 'normalized', reference_width: 100, reference_height: 100 }],
    ]) {
      const result = broker.handle(request(operation, { observation_id: observed.result.observation_ref, ...extra }));
      await new Promise(resolve => setImmediate(resolve));
      const pending = broker.publicState().pending_approval;
      assert.ok(pending, `${authorization.purpose}:${operation}`);
      assert.equal(pending.action_summary.approval_kind, 'action');
      assert.equal(writes, 0);
      if (operation === 'click_element') assert.match(pending.action_summary.exact_action, /点击“Send”/);
      if (operation === 'press_key') assert.match(pending.action_summary.exact_action, new RegExp(extra.key));
      if (operation === 'click_at') assert.match(pending.action_summary.exact_action, /按截图位置执行/);
      assert.doesNotMatch(pending.action_summary.exact_action, /PID|s1:1|观察：|normalized|foreground|click_element|click_at/);
      broker.rejectPending(pending); await result;
    }
  }
});

test('mouse send is single-use across routes even after an unknown delivery', async () => {
  for (const unknown of [false, true]) {
    let writes = 0;
    const broker = ready(new ComputerBroker({ runtimeRoot: fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-send-once-')), driver: { call: async tool => {
      if (tool === 'check_permissions') return permissions;
      if (tool === 'get_window_state') return { elements: [{ element_token: 's1:1', label: '发送' }] };
      writes += 1;
      if (unknown) throw Object.assign(new Error('timeout'), { code: 'outcome_unknown' });
      return {};
    } } }));
    const base = { task_id: 'task', app: { bundle_id: 'com.tencent.xinWeChat', pid: 42, process_start_identity: 'wx' }, window: { window_id: 7 } };
    const request = (operation, extra) => ({ ...message(broker, operation, { ...base, ...extra }), request_id: crypto.randomBytes(16).toString('hex') });
    const observed = await requestAndApprove(broker, request('observe', { authorization: { purpose: 'direct_message_send', display_name: '微信', target_label: '单次消息', recipient: '宝贝', message_text: '你好' } }), 'task', 'observe');
    // A previously verified draft is the precondition under test, not a real send.
    broker.taskGrants.get('task').message_typed = true;
    const payload = { observation_id: observed.result.observation_ref, element_id: 's1:1' };
    const result = await requestAndApprove(broker, request('click_element', payload), 'task', 'click_element');
    assert.equal(result.status, unknown ? 'outcome_unknown' : 'completed_known');
    assert.equal(broker.taskGrants.get('task').sent, true);
    for (const [operation, extra] of [['press_key', { key: 'return' }], ['click_element', payload], ['double_click', payload]]) {
      assert.equal((await broker.handle(request(operation, extra))).error_code, 'message_already_sent');
    }
    assert.equal(writes, 1);
  }
});

test('exact sensitive approval text is local-only and cannot leak through model status or audit', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-private-approval-'));
  const secret = 'private-text-你好-<script>\n' + 'long'.repeat(1000);
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => tool === 'check_permissions' ? permissions : {} } }));
  const action = message(broker, 'type_text', { task_id: 'task', app: { bundle_id: 'fixture.app', pid: 42 }, text: secret });
  const waiting = broker.handle(action);
  await new Promise(resolve => setImmediate(resolve));
  const pending = broker.publicState().pending_approval;
  assert.ok(pending.action_summary.exact_action.includes(JSON.stringify(secret)));
  const status = await broker.handle({ ...message(broker, 'status', { task_id: 'task' }), request_id: 'b'.repeat(32) });
  assert.equal(status.result.pending_approval.action_summary, undefined);
  assert.equal(JSON.stringify(status).includes('private-text'), false);
  approve(broker, 'task', 'type_text');
  const result = await waiting;
  assert.equal(JSON.stringify(result).includes('private-text'), false);
  assert.equal(fs.readFileSync(broker.ledgerPath, 'utf8').includes('private-text'), false);
});

test('revoke while a write waits in the host queue causes zero late Driver dispatches', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-computer-queue-revoke-'));
  let writeCalls = 0; let releaseFirst;
  const firstBlocked = new Promise(resolve => { releaseFirst = resolve; });
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: {
    call: async tool => {
      if (tool === 'check_permissions') return permissions;
      writeCalls += 1;
      if (writeCalls === 1) await firstBlocked;
      return { summary: 'done' };
    },
    stop: async () => {},
  } }));
  const app = { bundle_id: 'fixture.app' };
  const first = requestAndApprove(broker, message(broker, 'type_text', { task_id: 'one', app, text: 'one', delivery_mode: 'background' }), 'one', 'type_text');
  while (writeCalls === 0) await new Promise(resolve => setImmediate(resolve));
  const secondRequest = message(broker, 'type_text', { task_id: 'two', app, text: 'two', delivery_mode: 'background' });
  const second = requestAndApprove(broker, secondRequest, 'two', 'type_text');
  await new Promise(resolve => setImmediate(resolve));
  broker.revoke('user_stop');
  releaseFirst();
  assert.equal((await first).status, 'outcome_unknown');
  const secondResult = await second;
  assert.equal(secondResult.status, 'cancelled'); assert.equal(secondResult.error_code, 'control_revoked');
  assert.equal(writeCalls, 1);
  const ledger = fs.readFileSync(broker.ledgerPath, 'utf8');
  assert.equal(ledger.includes(secondRequest.action_id), false);
});

test('official Driver refusal preserves bounded recovery without exposing native text', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-upstream-refusal-'));
  const executable = path.join(root, 'cua-driver');
  fs.writeFileSync(executable, 'fixture');
  let reply;
  let resolveExit;
  const exit = new Promise(resolve => { resolveExit = resolve; });
  class EmbeddedCuaDriverHost extends BackgroundHost {
    async start() { return { socketPath: '/tmp/fixture.sock', pid: 77, generation: 'generation', driverVersion: '0.35.2', contractVersion: '0.8.0' }; }
    waitForExit() { return exit; }
    async stop() { resolveExit({ success: true }); }
    uniffiDestroy() {}
  }
  const adapter = new McpDriverAdapter({ executable, sdkLoader: async () => ({
    EmbeddedCuaDriverHost, CuaDriver: { connect: () => ({
      metadata: async () => ({ embedded: true, pid: 77, driverVersion: '0.35.2', hostBundleId: 'com.tcode.desktop' }),
      callTool: async () => reply, uniffiDestroy() {},
    }) },
  }) });
  try {
    for (const action of [undefined, { effect: 4, delivery: { mode: 0 }, error: { code: 'background_unavailable' } }]) {
      reply = { isError: true, text: 'private native text', action, images: [],
        structuredJson: JSON.stringify({ effect: 'refused', escalation: { recommended: 'px', reason: 'private native text' }, delivered_chars: 0, retryable: true }), rawJson: '{}' };
      await assert.rejects(adapter.call('type_text', { text: 'query' }), error => {
        assert.deepEqual(error.publicResult, { escalation: { recommended: 'px' }, delivered_chars: 0, retryable: true });
        assert.equal(JSON.stringify(error.publicResult).includes('private'), false);
        return true;
      });
    }
    reply = { isError: false, images: [], structuredJson: JSON.stringify({ effect: 'unverifiable', escalation: { recommended: 'px' } }), rawJson: '{}' };
    assert.equal((await adapter.call('type_text', { text: 'query' })).escalation.recommended, 'px');
    reply = { isError: false, images: [], action: { effect: 2, delivery: { mode: 0 } },
      structuredJson: JSON.stringify({ route: 'synthetic_events' }), rawJson: '{}' };
    const pointer = await adapter.call('click', { x: 20, y: 30, delivery_mode: 'background' });
    assert.equal(pointer.escalation.recommended, 'foreground');
    assert.equal(pointer.action_receipt.verification, 'pending');
    reply.action.delivery.mode = 1;
    assert.equal((await adapter.call('click', { x: 20, y: 30, delivery_mode: 'foreground' })).escalation, undefined);
  } finally { await adapter.stop(); fs.rmSync(root, { recursive: true, force: true }); }
});


test('launched installed-app ref survives a known foreground confirmation failure', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-launch-recovery-'));
  let launches = 0;
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async (tool, args) => {
    if (tool === 'check_permissions') return permissions;
    if (tool === 'list_apps') return { apps: [{ bundle_id: 'fixture.app', pid: 0, running: false }] };
    if (tool === 'launch_app') { launches++; return { pid: 42, process_start_identity: 'start-42' }; }
    if (tool === 'list_windows') return { windows: args.pid === 42 ? [{ pid: 42, window_id: 7, bounds: { x: 0, y: 0, width: 50, height: 50 } }] : [] };
    if (tool === 'bring_to_front') throw Object.assign(new Error('focus changed'), { code: 'failed_known', safeCode: 'bring_to_front_exact_window_unverified' });
    return {};
  } } }));
  try {
    const request = (operation, payload) => ({ ...message(broker, operation, payload), request_id: crypto.randomBytes(16).toString('hex') });
    const apps = await broker.handle(request('list_apps', { task_id: 'task', query: 'fixture' }));
    const ref = apps.result.apps[0].target_ref;
    const activation = await requestAndApprove(broker, request('activate_app', { task_id: 'task', target_ref: ref, delivery_mode: 'foreground' }), 'task', 'activate_app');
    assert.equal(activation.error_code, 'bring_to_front_exact_window_unverified');
    const windows = await broker.handle(request('list_windows', { task_id: 'task', target_ref: ref }));
    assert.equal(windows.result.windows.length, 1);
    assert.equal(launches, 1);
  } finally { await broker.stop(); fs.rmSync(root, { recursive: true, force: true }); }
});

test('computer status uses one timestamp to select the active task scope', t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-state-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const broker = new ComputerBroker({ runtimeRoot: root });
  broker.taskGrants.set('task', {
    task_id: 'task', purpose: 'app_task', display_name: 'Fixture', expires_at: 101, max_actions: 10,
  });
  let now = 100;
  t.mock.method(Date, 'now', () => now++);
  assert.equal(broker.publicState().active_scope.display_name, 'Fixture');
  assert.equal(broker.publicState().active_scope, null);
});

test('preview uses only current observed capture and disappears on revocation', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-preview-'));
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async () => permissions } }));
  const file = path.join(root, 'preview.png'); fs.writeFileSync(file, 'fixture');
  broker.latestPreview = { model_image_path: file, task_id: 'task', app: 'fixture.app', at: 123, epoch: broker.epoch, generation: broker.generation };
  assert.equal(broker.preview().observed_at, 123);
  broker.latestPreview.display_name = '网易云音乐';
  assert.equal(broker.preview().app, '网易云音乐');
  assert.equal(broker.preview().task_id, 'task');
  broker.revoke('user_takeover');
  assert.equal(broker.preview(), null);
  fs.rmSync(root, { recursive: true, force: true });
});


test('observation without a coordinate contract directs rediscovery, not pixel retries', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-hidden-surface-'));
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async tool => {
    if (tool === 'check_permissions') return permissions;
    if (tool === 'list_windows') return { windows: [{ window_id: 7 }] };
    return { screenshot_width: 100, screenshot_height: 100, elements: [], _image: fakePng(100, 100),
      background_input: { observation: { frame_freshness: 'unknown' } } };
  } } }));
  try {
    const result = await requestAndApprove(broker, message(broker, 'observe', {
      task_id: 'hidden', app: { bundle_id: 'fixture.app' }, window: { window_id: 7 },
    }), 'hidden', 'observe');
    assert.equal(result.result.coordinate_contract, undefined);
    assert.equal(result.result.actionable_elements_available, false);
    assert.equal(result.result.model_image_path, undefined);
    assert.match(result.result._note, /Rediscover the app and list_windows/);
    assert.match(result.result._note, /does not authorize pixel input/);
  } finally { fs.rmSync(root, { recursive: true, force: true }); }
});

test('a lock before discovery or during a turn prevents reads, writes and implicit resume', async t => {
  for (const when of ['before', 'during', 'event']) {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-locked-'));
    let locked = when === 'before';
    const calls = [];
    const broker = ready(new ComputerBroker({ runtimeRoot: root, screenLocked: () => locked, driver: {
      call: async tool => { calls.push(tool); return tool === 'check_permissions' ? permissions : { apps: [] }; },
      stop: async () => {},
    } }));
    t.after(async () => { await broker.stop(); fs.rmSync(root, {recursive: true, force: true}); });
    const request = (op, extra = {}) => broker.handle({ ...message(broker, op, { task_id:'task', ...extra }),
      request_id:crypto.randomBytes(16).toString('hex') });
    if (!locked) assert.equal((await request('list_apps')).status, 'completed_known');
    if (when === 'event') broker.revoke('screen_locked');
    else locked = true;
    const before = calls.length;
    for (const operation of ['list_apps', 'observe', 'click_element', 'activate_app']) {
      const result = await request(operation, operation === 'click_element'
        ? {element_id: 'button1', observation_id: 'obs_' + 'a'.repeat(32)} : {});
      assert.equal(result.error_code, 'screen_locked', `${when}/${operation}`);
      assert.equal(result.executed, false);
      assert.equal(result.result.next_operation, 'stop');
    }
    locked = false;
    assert.equal((await request('list_apps')).error_code, 'screen_locked');
    assert.equal(calls.length, before);
    assert.equal(broker.publicState().pending_approval, null);
    assert.equal((await request('end_task', {terminal_id: 'locked-turn'})).status, 'completed_known');
    assert.equal((await request('list_apps')).status, 'completed_known');
  }
});

test('explicit user stop blocks rediscovery until the human turn ends', async () => {
  for (const reason of ['emergency_stop', 'pause', 'user_takeover']) {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-stop-fence-'));
    let calls = 0;
    const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: {
      call: async tool => { if (tool === 'check_permissions') return permissions; calls++; return { apps: [], active: false }; },
      stop: async () => {},
    } }));
    const request = (operation, extra = {}) => ({ ...message(broker, operation, { task_id:'task', ...extra }), request_id:crypto.randomBytes(16).toString('hex') });
    try {
      assert.equal((await broker.handle(request('list_apps'))).status, 'completed_known');
      broker.revoke(reason);
      const before = calls;
      for (const operation of ['list_apps', 'list_windows', 'observe', 'activate_app']) {
        const result = await broker.handle(request(operation));
        assert.equal(result.error_code, 'control_revoked', `${reason}/${operation}`);
        assert.equal(result.result.user_stopped, true);
      }
      assert.equal(calls, before, 'stopped tasks must not restart or discover via the driver');
      assert.equal(broker.publicState().pending_approval, null);
      await broker.handle(request('end_task', { terminal_id:'finished-turn' }));
      assert.equal((await broker.handle(request('list_apps'))).status, 'completed_known', 'a new human turn can discover again');
    } finally { await broker.stop(); fs.rmSync(root, { recursive:true, force:true }); }
  }
});

test('passive status polls and end-session cleanup do not restart a stopped driver', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-preview-stop-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const driver = new McpDriverAdapter({ executable: '/unused', sdkLoader: assert.fail });
  const broker = new ComputerBroker({ runtimeRoot: root, driver });
  broker.revoke('emergency_stop');
  await broker.driverStop;
  const state = await broker.refreshPermissions();
  assert.equal(state.status, 'paused');
  assert.deepEqual(await driver.call('end_session', { session: 'finished' }), { active: false });
  assert.equal(driver.host, null);
});

test('local preview stacks only exact, authorized windows and releases them with their task', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-preview-grants-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const apps = ['music', 'pet'].map((name, i) => ({
    name, bundle_id: name + '.app', pid: 41 + i, process_start_identity: name, running: true,
  }));
  const bounds = { x: 0, y: 0, width: 100, height: 50 };
  const broker = ready(new ComputerBroker({ runtimeRoot: root, driver: { call: async (tool, args) => {
    if (tool === 'check_permissions') return permissions;
    if (tool === 'list_apps') return { apps };
    if (tool === 'list_windows') return { windows: [{ pid: args.pid, window_id: args.pid + 10, bounds }] };
    if (tool === 'get_window_state') return { capture_id: crypto.randomUUID(), elements: [], window_bounds: bounds,
      screenshot_width: 100, screenshot_height: 50, _image: fakePng(100, 50) };
    if (tool === 'end_session') return {};
    throw Error(tool);
  } } }));
  async function request(task, op, fields = {}) {
    return broker.handle({ ...message(broker, op, { task_id: task, delivery_mode: 'background', ...fields }),
      request_id: crypto.randomBytes(16).toString('hex') });
  }
  async function observe(task, app, optIn, extra) {
    const found = await request(task, 'list_apps', { query: app.name });
    const windows = await request(task, 'list_windows', { target_ref: found.result.apps[0].target_ref });
    const target_ref = windows.result.windows[0].target_ref;
    const result = request(task, 'observe', { target_ref,
      authorization: { purpose: 'app_task', target_label: 'Read this window', window_scope: 'current' } });
    await new Promise(resolve => setImmediate(resolve));
    const approval = broker.publicState().pending_approval;
    assert.equal(Boolean(approval.action_summary.local_preview_proposal), extra);
    if (extra) assert.ok(broker.previewTargets().some(card => card.app === 'music'), 'previously authorized preview survives a new approval');
    broker.grantPending({ ...approval, local_preview: optIn });
    assert.equal((await result).status, 'completed_known');
    return target_ref;
  }
  const keys = () => broker.previewTargets().map(card => card.key);
  const a = await observe('one', apps[0], false, false);
  await observe('one', apps[1], false, true);
  assert.deepEqual(keys(), [a]);
  const b = await observe('one', apps[1], true, true);
  assert.deepEqual(keys(), [b, a]);
  await observe('one', apps[1], false, false);
  assert.deepEqual(keys(), [b, a], 'the local feed keeps its existing consent');
  assert.deepEqual(broker.taskGrants.get('one').allowed_apps, ['music.app']);
  const other = await observe('two', apps[0], false, false);
  assert.deepEqual(keys(), [other, b], 'one card per shared window across concurrent tasks');
  await request('two', 'end_task', { terminal_id: 'second-finished' });
  assert.deepEqual(keys(), [b, a], 'ending a different task keeps both live windows');
  const scope = broker.taskGrants.get('one');
  scope.expires_at = Date.now() - 1;
  assert.deepEqual(keys(), []);
  scope.expires_at = Date.now() + 60000;
  scope.driver_generation--;
  assert.deepEqual(keys(), []);
  scope.driver_generation++;
  broker.revoke('emergency_stop');
  assert.deepEqual(keys(), []);
});

test('local capture renewal preserves full pixels, handles translation and fences changes/stop', async () => {
  for (const scenario of ['expired', 'moved', 'changed', 'resized', 'stopped']) {
    let reads = 0, clicks = 0, moved = false, broker;
    const app = { bundle_id: 'fixture.app', pid: 42, process_start_identity: 'start-1' };
    const bounds = { x: 0, y: 0, width: 100, height: 50 };
    const currentBounds = () => ({ ...bounds, x: moved ? 80 : 0, width: scenario === 'resized' && moved ? 200 : 100 });
    broker = ready(new ComputerBroker({ runtimeRoot: fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-renew-')), driver: { call: async (tool, args) => {
      if (tool === 'check_permissions') return permissions;
      if (tool === 'list_apps') return { apps: [app] };
      if (tool === 'list_windows') return { windows: [{ pid: 42, window_id: 7, bounds: currentBounds() }] };
      if (tool === 'get_window_state') {
        reads++;
        const image = fakePng(100, 50);
        if (scenario === 'changed' && reads > 1) image.data = Buffer.concat([Buffer.from(image.data, 'base64'), Buffer.from('changed')]).toString('base64');
        if (scenario === 'stopped' && reads > 1) broker.revoke('emergency_stop');
        return { capture_id: `cap-${reads}`, elements: [], window_bounds: currentBounds(), screenshot_width: 100, screenshot_height: 50, _image: image };
      }
      if (tool === 'click') { clicks++; assert.equal(args.capture_id, 'cap-2'); assert.equal(args.x, 25); }
      return {};
    } } }));
    const request = (op, fields = {}) => ({ ...message(broker, op, { task_id: 'task', delivery_mode: 'foreground', ...fields }), request_id: crypto.randomBytes(16).toString('hex') });
    const apps = await broker.handle(request('list_apps'));
    const windows = await broker.handle(request('list_windows', { target_ref: apps.result.apps[0].target_ref }));
    const target_ref = windows.result.windows[0].target_ref;
    const observed = await requestAndApprove(broker, request('observe', { target_ref }), 'task', 'observe');
    broker.captures.get('cap-1').at -= 70_000;
    moved = ['moved', 'resized'].includes(scenario);
    const result = await requestAndApprove(broker, request('click_at', { target_ref, observation_id: observed.result.observation_ref,
      x: 25, y: 25, coordinate_space: 'pixel', reference_width: 100, reference_height: 50 }), 'task', 'click_at');
    const allowed = ['expired', 'moved'].includes(scenario);
    assert.equal(clicks, allowed ? 1 : 0, scenario);
    assert.equal(result.status === 'completed_known', allowed, `${scenario}: ${JSON.stringify(result)}`);
    assert.equal(reads, scenario === 'resized' ? 1 : 2);
    assert.equal(broker.observations.size, scenario === 'stopped' ? 0 : 1, 'local refresh must not become a model observation');
  }
});

test('capture errors retain concrete codes and exhausted recovery cannot dispatch again', async () => {
  for (const code of ['capture_expired', 'capture_not_found', 'capture_binding_failed']) {
    assert.equal(classifyDriverError({ structuredContent: { code, effect: 'refused' } }), code);
  }
  const broker = ready(new ComputerBroker({ runtimeRoot: fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-recovery-cap-')), driver: { call: async tool => {
    if (tool === 'check_permissions') return permissions;
    throw new Error(`unexpected input ${tool}`);
  } } }));
  broker.recovery.set('task', { attempts: 2, needsObserve: false });
  const result = await requestAndApprove(broker, message(broker, 'press_key', { task_id: 'task', app: { bundle_id: 'fixture.app' }, key: 'return' }), 'task', 'press_key');
  assert.equal(result.error_code, 'recovery_budget_exceeded');
  assert.equal(result.executed, false);
});

test('local wait reads only the previously observed window without a model capture or renewal', async () => {
  const app = { bundle_id: 'fixture.wait', pid: 42, process_start_identity: 'start' };
  let reads = 0;
  const bounds = { x: 0, y: 0, width: 50, height: 50 };
  const broker = ready(new ComputerBroker({ runtimeRoot: fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-wait-')),
    driver: { call: async tool => {
      if (tool === 'check_permissions') return permissions;
      if (tool === 'list_apps') return { apps: [app] };
      if (tool === 'list_windows') return { windows: [7, 8].map(window_id => ({ pid: 42, window_id, bounds })) };
      if (tool === 'get_window_state') return { capture_id: 'cap-' + ++reads,
        elements: [{ role: 'AXStaticText', label: 'job 0/3' }], _image: fakePng(100, 100),
        window_bounds: bounds, screenshot_width: 100, screenshot_height: 100 };
      return {};
    } } }));
  const intent = { task_id: 'task', text: '查看任务结果', turn_id: 'turn-human', user_message_id: 'human' };
  const proof = crypto.createHmac('sha256', Buffer.from(broker.secret, 'hex')).update(JSON.stringify(intent)).digest('hex');
  const request = (operation, fields) => ({ ...message(broker, operation, { task_id: 'task', ...fields }),
    request_id: crypto.randomBytes(16).toString('hex') });
  const discovery = await broker.handle(request('list_apps', {}));
  const windows = await broker.handle(request('list_windows', { target_ref: discovery.result.apps[0].target_ref }));
  const [first, second] = windows.result.windows;
  const observe = (window, probe) => request('observe', { target_ref: window.target_ref, task_intent: intent,
    task_intent_proof: proof, screenshot_service: 'kimi', local_wait_probe: probe });
  assert.equal((await broker.handle(observe(first, true))).error_code, 'local_wait_scope_unavailable');
  const initial = await requestAndApprove(broker, observe(first, false), 'task', 'observe');
  assert.ok(initial.result.model_image_path, initial.error_code);
  const local = await broker.handle(observe(first, true));
  assert.equal(local.status, 'completed_known', local.error_code);
  assert.equal(local.result.elements[0].label, 'job 0/3');
  assert.equal(local.result.model_image_path, undefined);
  assert.equal(local.result.coordinate_contract, undefined);
  assert.equal((await broker.handle(observe(second, true))).error_code, 'local_wait_scope_unavailable');
  broker.taskGrants.get('task').expires_at = Date.now() - 1;
  assert.equal((await broker.handle(observe(first, true))).error_code, 'local_wait_scope_unavailable');
  assert.equal(reads, 2);
  assert.equal(broker.publicState().pending_approval, null);
});
