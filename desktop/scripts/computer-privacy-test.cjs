// Offline only. Both test surfaces belong to this process or its own child.
// Never show a browser window, inject input, or send a frame to a provider.
const { app, BrowserWindow, nativeImage, systemPreferences } = require('electron');
const { spawn, execFileSync } = require('node:child_process');
const { once } = require('node:events');
const { createInterface } = require('node:readline');
const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');
const { McpDriverAdapter } = require('../computer.cjs');
const { checkedRegions, maskImage } = require('../capture-privacy.cjs');
const { script, captureLayout } = require('../browser-page.cjs');

app.setActivationPolicy('prohibited');
const root = fs.mkdtempSync('/tmp/tcode-privacy-');
app.setPath('userData', path.join(root, 'profile'));
app.on('window-all-closed', () => {});
process.env.CUA_TELEMETRY = '0';
let child, driver;
function pixel(image, x, y) {
  const {width} = image.getSize();
  const offset = 4 * (Math.floor(y) * width + Math.floor(x));
  return [...image.toBitmap().subarray(offset, offset+4)];
}
async function checkBrowser() {
  const win = new BrowserWindow({show:false, focusable:false, width:400, height:300,
    webPreferences:{sandbox:true, contextIsolation:true, backgroundThrottling:false}});
  const wc = win.webContents;
  await wc.loadURL('data:text/html,' + encodeURIComponent(
    '<style>body{background:white}input{position:absolute;left:60px;top:80px;width:160px;height:44px;background:red}</style>' +
    '<div id="box"></div><script>document.getElementById("box").attachShadow({mode:"open"}).innerHTML=\'<input style="position:absolute;left:60px;top:80px;width:160px;height:44px;background:red" type=password value=fixture>\'</script>'));
  const scan = () => wc.executeJavaScriptInIsolatedWorld(991,[{code:script(captureLayout,null)}]);
  const layout = await scan();
  const input = await wc.capturePage();
  const regions = checkedRegions(layout, await scan());
  assert.equal(regions.length, 1);
  const output = nativeImage.createFromBuffer(Buffer.from(maskImage(input.toPNG().toString('base64'), regions, 'png'), 'base64'));
  const {width, height} = output.getSize();
  const x = width * 170 / layout.width, y = height * 102 / layout.height;
  assert.notDeepEqual(pixel(input,x,y), [0,0,0,255]);
  assert.deepEqual(pixel(output,x,y), [0,0,0,255]);
  assert.deepEqual(pixel(output,20,20), [255,255,255,255]);
  assert.equal(win.isVisible() || win.isFocused(), false);
  win.destroy();
  console.log('hidden Chromium password mask verified');
}
async function checkNative() {
  assert(systemPreferences.isTrustedAccessibilityClient(false));
  assert.equal(systemPreferences.getMediaAccessStatus('screen'), 'granted');
  const native = require('../vendor/preview-input.node');
  const binary = path.join(root, 'FieldBoard');
  execFileSync('xcrun', ['clang','-fobjc-arc','-framework','Cocoa',path.join(__dirname,'../test/fixture/field-board.m'),'-o',binary]);
  child = spawn(binary, [], {stdio:['pipe','pipe','inherit']});
  const [id] = await once(createInterface({input:child.stdout}), 'line');
  const window_id = Number(id), pid = child.pid;
  assert(window_id > 0 && pid > 0 && !native.screenLocked());
  driver = new McpDriverAdapter({executable:path.join(__dirname,'../vendor/cua-driver'), hostBundleId:'com.github.Electron',
    capturePrivacy:(...p) => JSON.parse(native.capturePrivacy(...p))});
  await driver.start();
  const args = {session:'privacy', pid, window_id, max_dimension:1024, tree_format:'elements'};
  const state = await driver.call('get_window_state', args);
  const secure = (state.elements || state.snapshot.elements).find(e=>e.secure);
  assert.equal(state.capture_privacy,'masked');
  assert(!state.capture_id && !secure?.value);
  const output = nativeImage.createFromBuffer(Buffer.from(state._image.data,'base64'));
  const rect = secure.screenshot_frame;
  assert.deepEqual(pixel(output,rect.x+rect.w/2,rect.y+rect.h/2),[0,0,0,255]);
  driver.capturePrivacy = () => null;
  const held = await driver.call('get_window_state', args);
  assert.equal(held.capture_privacy,'withheld');
  assert(!held.capture_id && !held._image);
  assert.equal(child.exitCode,null);
  console.log('background AppKit password mask and unavailable AX hold verified');
}
const timer = setTimeout(() => { child?.kill(); app.exit(1); }, 30000);
app.whenReady().then(async()=>{
  let rc = 0;
  try { await checkBrowser(); await checkNative(); }
  catch(error) { console.error(error); rc=1; }
  finally {
    await driver?.stop(); child?.kill(); clearTimeout(timer);
    fs.rmSync(root,{recursive:true,force:true});
    app.exit(rc);
  }
});
