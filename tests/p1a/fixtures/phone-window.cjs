// Signed IPC against the shipped broker. The only driver is an in-memory window.
// Emit the one-time test handshake to a private subprocess pipe, never to a file.
'use strict';
const { ComputerBroker } = require('../../../desktop/computer.cjs');
const { createInterface } = require('node:readline');
const assert = require('node:assert/strict');
const app = { bundle_id: 'fixture.app', name: 'Test window', pid: 42, running: true, process_start_identity: 'test-1' };
const host_bundle_id = 'com.tcode.desktop';
const permissions = {
  accessibility: true, screen_recording: true, source: { attribution: 'host', embedded: true, host_bundle_id },
  _driver_identity: { embedded: true, pid: 77, generation: 'fixture', host_bundle_id, permission_mode: 'standard', binary_path: '' },
};
const png = Buffer.alloc(24);
Buffer.from([137,80,78,71,13,10,26,10]).copy(png);
png.writeUInt32BE(100, 16);
png.writeUInt32BE(100, 20);
let images = 0;
const driver = {
  async call(tool) {
    if (tool === 'check_permissions') return permissions;
    if (tool === 'list_apps') return {apps: [app]};
    if (tool === 'list_windows') return {windows: [{pid: 42, window_id: 7, is_on_screen: true}]};
    assert.equal(tool, 'get_window_state');
    images++;
    return {
      capture_id: 'phone-image', _image: {mime_type: 'image/png', data: png.toString('base64')}, elements: [],
      geometry: {x:0, y:0, width:100, height:100}, display:{id:'test-1',scale:2},
      coordinate_transform: {source:'capture_pixels',target:'screen_points'},
      screenshot_width:100, screenshot_height:100, screenshot_scale:1,
    };
  },
};

async function main() {
  const broker = new ComputerBroker({runtimeRoot: process.argv[2], driver});
  await broker.start();
  try {
    await broker.refreshPermissions();
    console.log(JSON.stringify(broker.startupPayload()));
    const lines = createInterface({ input: process.stdin });
    for await (const command of lines) {
      const grant = broker.publicState().pending_approval;
      if (command === 'grant') {
        assert.equal(grant.action_summary.phone_initiated, true);
        assert.equal(grant.action_summary.phone_preview, true);
        assert.equal(grant.action_summary.background_only, true);
        assert.equal(images, 0);
        broker.grantPending({...grant, duration:'task'});
      } else if (command === 'revoke') {
        broker.revoke();
      } else if (command === 'finish') {
        assert.equal(images, 1);
        assert.equal(broker.taskGrants.size, 0);
        break;
      } else {
        assert.fail('unrecognized fixture command');
      }
    }
  } finally { await broker.stop(); }
}
main().catch(error => { console.error(error.message); process.exit(1); });
