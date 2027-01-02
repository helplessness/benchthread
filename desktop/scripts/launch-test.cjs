const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn, execFileSync } = require('node:child_process');

const { showTestUI } = require('../test-ui.cjs');
const visible = showTestUI();
const fixture = process.argv[2] === '--fixture';
const independent = !fixture && !process.argv.includes('--smoke-test');
if (fixture && (!/^[\w-]+\.cjs$/.test(process.argv[3] || '') || !fs.existsSync(path.join(__dirname, process.argv[3])))) {
  throw new Error('请输入 desktop/scripts 下已有的测试脚本文件名');
}
const args = fixture
  ? [path.join(__dirname, process.argv[3]), ...process.argv.slice(4)]
  : [path.resolve(__dirname, '..'), ...process.argv.slice(2)];
if (independent && !args.includes('--test-instance')) args.push('--test-instance');
// Select Chromium's test key before Electron starts, including fixtures
// that do not import main.cjs. This launcher is never used by the daily app.
if (process.platform === 'darwin') args.unshift('--use-mock-keychain');
let executable = require('electron');
if (process.platform === 'darwin' && (!visible || independent)) {
  // A private bundle can opt out of the Dock even before Electron loads JS.
  // Leave the installed Electron and the regular application bundle untouched.
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-test-app-'));
  process.once('exit', () => fs.rmSync(root, { recursive: true, force: true }));
  const bundle = path.join(root, 'BenchThread Desktop Test.app');
  fs.cpSync(path.resolve(executable, '../../..'), bundle, { recursive: true, verbatimSymlinks: true, mode: fs.constants.COPYFILE_FICLONE });
  const plist = path.join(bundle, 'Contents/Info.plist');
  if (!visible) execFileSync('/usr/bin/plutil', ['-replace', 'LSUIElement', '-bool', 'YES', plist]);
  execFileSync('/usr/bin/plutil', ['-replace', 'CFBundleIdentifier', '-string', 'com.tcode.desktop.test', plist]);
  execFileSync('/usr/bin/plutil', ['-replace', 'CFBundleName', '-string', 'BenchThread Test', plist]);
  execFileSync('/usr/bin/plutil', ['-replace', 'CFBundleDisplayName', '-string', 'BenchThread Test', plist]);
  if (independent) {
    const entry = path.join(bundle, 'Contents/Resources/app');
    fs.mkdirSync(entry);
    fs.copyFileSync(path.join(__dirname, 'test-bootstrap.cjs'), path.join(entry, 'main.cjs'));
    fs.writeFileSync(path.join(entry, 'package.json'), JSON.stringify({ name: 'tcode-desktop-test', version: '0.1.0', main: 'main.cjs', tcodeDesktopRoot: path.resolve(__dirname, '..') }));
  }
  executable = path.join(bundle, 'Contents/MacOS/Electron');
}
if (independent && !visible) console.log('独立测试在后台运行。按 Ctrl+C 退出，启动时加 --show-test-ui 可查看界面。');
// A smoke run may also request an isolated profile. Own it until Electron exits.
const run = fixture || args.includes('--test-instance')
  ? require('../test-instance.cjs').createTestRun(os.tmpdir(), process.env)
  : null;
const child = spawn(executable, args, { stdio: 'inherit', env: run?.env ?? process.env });
// 'close' also fires after a failed spawn. Wait until Electron releases its profile.
if (run) child.once('close', run.cleanup);
child.on('error', error => { console.error(error.message); process.exitCode = 1; });
let stopping;
child.on('exit', (code, signal) => { process.exitCode = code ?? (stopping === signal ? 0 : 1); });
for (const signal of ['SIGINT', 'SIGTERM']) process.on(signal, () => {
  if (stopping) return;
  stopping = signal;
  child.kill(signal);
});
