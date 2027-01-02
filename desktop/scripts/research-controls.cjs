'use strict';
// Dedicated, disposable browser process. Even the optional native acknowledgement
// probe never reveals the window or simulates a user's approval.
const fs = require('node:fs');
const path = require('node:path');
const {app, ipcMain, createTestWindow, background} = require('./test-electron.cjs');
const {Notification} = require('electron');
const {assertSender} = require('../native.cjs');
const {createTaskNotifications,registerResearchNotifications} = require('../task-notifications.cjs');
const base = path.resolve(process.argv.find(arg=>arg.startsWith('--fixture-dir=')).split('=')[1]);
const profile = path.join(base,'electron');
if (!background || !/^tcode-research-r(?:[48]|12)\.[a-zA-Z0-9_-]+$/.test(path.basename(base)) ||
  !fs.existsSync(profile) || !fs.lstatSync(profile).isDirectory() || fs.readdirSync(profile).length) {
  console.error('需要新的独立后台测试目录');
  app.exit(78);
  return;
}
app.setPath('userData',profile);
app.commandLine.appendSwitch('remote-debugging-address','127.0.0.1');
app.commandLine.appendSwitch('remote-debugging-port','0');
app.commandLine.appendSwitch('disable-background-networking');
app.commandLine.appendSwitch('disable-sync');
app.dock?.hide();
const local=process.argv.includes('--local-owner');
const handshake=local?'local-ui.json':process.argv.includes('--flow')?'flow-ui.json':'electron-ui.json';
const {origin}=JSON.parse(fs.readFileSync(path.join(base,handshake),'utf8'));
if (!/^http:\/\/127\.0\.0\.1:\d+$/.test(origin)) throw Error('只允许隔离后端');
const record=info=>fs.appendFileSync(path.join(base,'electron-fixture.log'),JSON.stringify(info)+'\n');
let win;
const stop=code=>{
  record({code,visible:win?.isVisible(),focused:win?.isFocused()});
  app.exit(code);
};
const native = process.argv.includes('--native-ack');
const notifications=createTaskNotifications(Notification);
app.whenReady().then(async()=>{
  win=createTestWindow({width:1140,height:860,webPreferences:{
    preload:path.resolve(__dirname,'../preload.cjs'),contextIsolation:true,sandbox:true,nodeIntegration:false,
  }});
  for (const event of ['show','focus']) win.on(event,()=>stop(2));
  const sender=win.webContents;
  sender.session.on('will-download',event=>event.preventDefault());
  sender.session.setPermissionRequestHandler((_contents,_permission,callback)=>callback(false));
  sender.session.webRequest.onBeforeRequest(({url},callback)=>{
    callback({cancel:!url.startsWith(origin+'/')&&!/^(about:blank|data:|blob:)/.test(url)});
  });
  sender.on('did-navigate-in-page',(_event,url,main)=>{
    if (main && url.endsWith('#finish-research-test')) stop(0);
  });
  registerResearchNotifications(ipcMain, notifications, event=>assertSender(event,win,origin),
    (receiver,id)=>receiver.send('desktop:notification-click',id),!native,{
      readAccess:process.platform==='darwin'?request=>require(path.join(base,'preview-input.node')).notificationAccess(request):undefined,
      canRequest:()=>false,
    });
  ipcMain.handle('desktop:dismiss-task-notice',(e,id)=>{assertSender(e,win,origin);notifications.dismiss(id);});
  await win.loadURL(local?'about:blank':origin+'/desktop.html?project=unselected');
  record({ready:true,native,platformSupport:Notification.isSupported()});
  setTimeout(()=>stop(3),180000);
}).catch(error=>{record({error:error.message});stop(1);});
