// Install the policy synchronously, even in fixtures that start a server before
// loading main.cjs. The two entry points share the same test dialog fixtures.
const { app, BrowserWindow, WebContentsView, session, dialog: nativeDialog, ipcMain, nativeTheme } = require('electron');
const { configureTestUI, fixtureArgs } = require('../test-ui.cjs');
const { background, dialog, windowOptions } = configureTestUI({ app, dialog: nativeDialog }, true);

function createTestWindow({ webPreferences, ...options } = {}) {
  const win = new BrowserWindow({
    ...options, ...windowOptions,
    webPreferences: { backgroundThrottling: false, ...webPreferences, disableDialogs: background },
  });
  if (background) {
    const contents = win.webContents;
    const partition = contents.session;
    contents.setWindowOpenHandler(() => ({ action: 'deny' }));
    const preventPicker = (event, item, owner) => {
      if (owner === contents && !item.getSavePath()) event.preventDefault();
    };
    partition.on('will-download', preventPicker);
    win.once('closed', () => partition.off('will-download', preventPicker));
  }
  return win;
}

// These checks need an on-screen source for actual macOS capture or input.
// Never start their native fixtures just to run a hidden renderer test.
function skipUnlessVisible() {
  if (!background) return false;
  console.log('1..0 # SKIP 此项验证需要真实屏幕窗口，请显式添加 --show-test-ui');
  app.exit(0);
  return true;
}

module.exports = {
  app, dialog, ipcMain, nativeTheme, BrowserWindow, WebContentsView, session,
  background, createTestWindow, skipUnlessVisible, args: fixtureArgs(process.argv.slice(2)),
};
