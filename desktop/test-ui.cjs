// A test profile isolates data. Visibility is a separate, per-launch choice.
function showTestUI(args = process.argv, env = process.env) {
  return !args.includes('--start-hidden') &&
    (args.includes('--show-test-ui') || env.TCODE_DESKTOP_SHOW_TEST_UI === '1');
}

function fixtureArgs(args) {
  return args.filter(arg => arg !== '--start-hidden' && arg !== '--show-test-ui');
}

// Never answer a native permission question affirmatively. Tests that exercise
// these interactions supply their own dialog fixtures, scoped to this process.
const testDialogs = {
  async showOpenDialog() { return { canceled: true, filePaths: [] }; },
  async showSaveDialog() { return { canceled: true }; },
  async showMessageBox(parent, options = parent) { return { response: options?.cancelId ?? -1 }; },
};

const hiddenWindow = Object.freeze({ show: false, focusable: false, skipTaskbar: true });
const dialogsByApp = new WeakMap();

function configureTestUI({ app, dialog }, testing, args = process.argv, env = process.env) {
  const background = testing && !showTestUI(args, env);
  if (background && !dialogsByApp.has(app)) {
    // Do this before ready. Hiding after 'show' has already interrupted the
    // foreground app. Accessory mode still permits hidden renderer windows.
    if (process.platform === 'darwin') app.setActivationPolicy('accessory');
    if (process.type === 'browser') {
      // Electron's fallback for an uncaught main-process error is a modal
      // error box. Preserve a nonzero exit code and the stack in the test log.
      process.on('uncaughtException', error => {
        console.error(error);
        process.exitCode = 1;
        if (!app.isReady()) return app.exit(1);
        // Let main.cjs clean up its backend in before-quit. Standalone
        // renderers have no such handler, and app.quit() alone returns 0.
        app.once('will-quit', () => app.exit(1));
        app.quit();
      });
    }
    dialogsByApp.set(app, { ...testDialogs });
  }
  return {
    background,
    dialog: background ? dialogsByApp.get(app) : dialog,
    windowOptions: background ? hiddenWindow : { show: !args.includes('--start-hidden') },
  };
}

module.exports = { showTestUI, fixtureArgs, configureTestUI, hiddenWindow };
