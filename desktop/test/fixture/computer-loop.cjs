// Real authenticated host, deterministic in-memory desktop. No OS input or network.
const { ComputerBroker } = require('../../computer.cjs');
const assert = require('node:assert/strict');
const app = { name: 'TestBoard', bundle_id: 'test.board', running: true, pid: 42, process_start_identity: 'fixture' };
let state = 0, frames = 0;
const reuse = process.argv[3] === 'reuse';
const sequence = ['sheets', 'wrong-sheet'].includes(process.argv[3]);
const sheetToken = i => 'nav:' + String(frames).repeat(36) + ':' + i;
function sheetState() {
  const labels = ['Overview', 'East', 'West'];
  return {pid: app.pid, window_id: 9, window_title: 'Board', screenshot_frame_valid: true,
    native_navigation_count: 3, elements_complete: false, truncated: true, elements: [
      {role: 'AXWindow', label: 'Board', element_index: 0},
      ...labels.map((label, i) => ({role: 'AXRadioButton', label, actions: ['AXPress'],
        element_token: sheetToken(i), enabled: true, selected: i === state})),
      {role: 'AXTable', label: 'Table 1, 2 rows, 1 column', element_index: 1, parent_index: 0},
      {role: 'AXRow', label:'1', element_index:2, parent_index:1},
      {role: 'AXCell', label:'Total', element_index:3, parent_index:2},
      {role: 'AXRow', label:'2', element_index:4, parent_index:1},
      {role: 'AXCell', label:String(127 * state), element_index:5, parent_index:4},
      {role: 'AXColumn', label:'A', element_index:6, parent_index:1},
    ]};
}
const titles = reuse ? ['Details', 'Settings', 'Tools', 'Style', 'Fonts', 'Done'] : ['Details', 'Settings', 'Done'];
const token = () => 'frame-' + frames + (reuse ? ':fixed-ax-index' : '');
const driver = {
  async call(tool, args) {
    if (tool === 'check_permissions') return { accessibility: true, screen_recording: true,
      source: { attribution: 'host', embedded: true, host_bundle_id: 'test.host' },
      _driver_identity: { embedded: true, permission_mode: 'standard', pid: 12, generation: 'one', host_bundle_id: 'test.host' } };
    if (tool === 'list_apps') return { apps: [app] };
    if (tool === 'list_windows') return { windows: [{ window_id: 9, pid: app.pid, title: 'Board' }] };
    if (tool === 'end_session') return {};
    assert.equal(args.pid, app.pid);
    assert.equal(args.window_id, 9);
    if (tool === 'get_window_state') {
      frames++;
      if (sequence) return sheetState();
      return { elements_complete: !reuse, elements: [
        { role: 'AXButton', label: titles[state], enabled: true, element_token: token() },
        // Exercise a realistic snapshot larger than asyncio's default 64 KiB.
        ...Array.from({length: reuse ? 0 : Number(process.argv[3])}, (_, i) => ({role: 'AXStaticText', title: 'item ' + i, description: 'a'.repeat(100)})),
      ] };
    }
    if (tool === 'click') {
      if (sequence) {
        assert.equal(args.element_token, sheetToken(state + 1));
        assert.equal(args.delivery_mode, 'background');
        if (process.argv[3] === 'sheets') state++;
        return {route: 'accessibility_navigation', action_receipt: {
          verification: 'pending', effect: 'unverifiable', delivery: 'background'}};
      }
      assert.equal(args.element_token, token());
      state++;
      return { action_receipt: { verification: 'pending', effect: 'unverifiable' }, delivery: { mode: 'background' } };
    }
    throw Error('unexpected test tool ' + tool);
  }
};
const broker = new ComputerBroker({runtimeRoot: process.argv[2], driver, backgroundOnly: true,
  screenLocked: () => process.argv[3] === 'locked', onStateChange() {
  const pending = broker.publicState().pending_approval;
  if (pending) setImmediate(() => {
    assert.equal(pending.operation, 'observe');
    broker.grantPending({ ...pending, duration: 'task', navigation: true });
  });
} });
broker.watchWindow = () => async () => 'changed';
broker.start().then(() => {
  process.stdout.write(JSON.stringify(broker.startupPayload()) + '\n');
  process.stdin.resume();
  process.stdin.once('end', async () => { await broker.stop(); process.exit(0); });
});
