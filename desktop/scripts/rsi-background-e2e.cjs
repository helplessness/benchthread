// Keep the isolated Electron test from taking over a user's foreground chat.
// Keep the stock renderer, UI event handlers and app lifecycle.
const {app: desktop} = require('electron');
desktop.on('browser-window-created', (_, win) => {
  if (!process.argv.includes('--test-instance')) return;
  const hide = () => { if (!win.isDestroyed() && win.isVisible()) win.hide(); };
  win.on('show', hide);
  hide();
  win.webContents.on('did-finish-load', () => {
    if (!win.webContents.getURL().includes('/desktop.html')) return;
    hide();
    console.log('Background test window', !win.isVisible());
  });
});
