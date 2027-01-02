const test = require('node:test');
const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const { createTrayIcons, createTrayPanel, trayActivity } = require('../tray-panel.cjs');

test('tray reflects actual running state and approved app instead of the enabled switch', () => {
  assert.equal(trayActivity({ enabled: true, status: 'paused' }).running, false);
  assert.equal(trayActivity({ enabled: true, status: 'running', active_scope: { display_name: 'NeteaseMusic' } }).app, '网易云音乐');
  assert.equal(trayActivity({ enabled: false, status: 'running' }).running, false);
  const activity = trayActivity({ enabled: true, status: 'running', active_scope: { display_name: '网易云音乐' } }, { image: 'data:image/png;base64,x', app: '网易云音乐', observed_at: 123 });
  assert.deepEqual(activity, { running: true, label: '正在操作电脑', app: '网易云音乐', image: 'data:image/png;base64,x', observed_at: 123 });
});

test('tray dismisses on native blur, rejects foreign IPC, and clears preview state on hide', () => {
  let panel;
  let previewReads = 0;
  class Window extends EventEmitter {
    constructor() { super(); panel = this; this.visible = false; this.bounds = {height:240}; this.webContents = new EventEmitter(); this.webContents.mainFrame = {}; this.sent=[]; this.webContents.send=(...args)=>this.sent.push(args); this.webContents.setWindowOpenHandler=()=>{}; }
    setAlwaysOnTop(){} getBounds(){return this.bounds;} setBounds(b){this.bounds=b;}
    isVisible(){return this.visible;} show(){this.visible=true;} focus(){}
    hide(){if(this.visible){this.visible=false;this.emit('hide');}} destroy(){} async loadFile(){}
  }
  const handlers = new Map(); const tray = new EventEmitter();
  const icons = createTrayIcons({ createFromPath: file => ({
    file, resize(){return this;}, setTemplateImage(value){this.template=value;},
  }) });
  let running = false;
  tray.setImage=image=>{tray.image=image;}; tray.setTitle=text=>{tray.title=text;}; tray.setToolTip=text=>{tray.tip=text;};
  tray.getBounds=()=>({x:1900,y:0,width:70,height:25});
  const controller = createTrayPanel({ BrowserWindow: Window, tray,
    ipcMain: { handle:(name,fn)=>handlers.set(name,fn), removeHandler:name=>handlers.delete(name) },
    screen: { getDisplayMatching:()=>({workArea:{x:0,y:25,width:1920,height:1000}}) },
    icons, getState:()=>({enabled:true,status:running?'running':'paused'}),
    getPreview:()=>{ previewReads++; return null; }, showWindow(){}, quit(){} });
  assert.match(tray.image.file, /benchthreadTemplate\.png$/);
  assert.equal(tray.image.template, true);
  assert.equal(tray.title, '');
  assert.match(tray.tip, /^BenchThread/);
  running = true; controller.update();
  assert.match(tray.image.file, /computerTemplate\.png$/);
  assert.equal(tray.image.template, true);
  assert.match(tray.tip, /正在操作电脑/);
  assert.equal(tray.title, '电脑控制中');
  running = false; controller.update();
  assert.equal(tray.image, icons.idle);
  assert.equal(tray.title, '');
  panel.webContents.emit('did-finish-load');
  assert.equal(previewReads, 0, 'hidden tray reads no preview during page load');
  tray.emit('click'); assert.equal(panel.visible,true); assert.equal(panel.bounds.x,1620);
  assert.equal(previewReads, 1);
  panel.webContents.emit('did-finish-load');
  assert.equal(previewReads, 2, 'visible tray receives the current preview after reload');
  assert.equal(panel.sent.filter(([name]) => name === 'tray:state').length, 2);
  assert.throws(()=>handlers.get('tray:action')({sender:{},senderFrame:{url:'file:///untrusted'}}, 'quit'), /Untrusted/);
  panel.emit('blur'); assert.equal(panel.visible,false); assert.ok(panel.sent.some(([name])=>name==='tray:hidden'));
  controller.update(); assert.equal(previewReads, 2);
  tray.emit('click'); assert.equal(panel.visible,false, 'same tray click that blurs the popup must not reopen it');
  controller.destroy(); assert.equal(handlers.size,0);
});
