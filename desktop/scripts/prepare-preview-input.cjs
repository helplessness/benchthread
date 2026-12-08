const fs = require('node:fs');
const path = require('node:path');
const { execFileSync } = require('node:child_process');

if (process.platform === 'darwin') {
  const source = path.resolve(__dirname, '../native/preview-input.m');
  const output = path.resolve(__dirname, '../vendor/preview-input.node');
  if (!fs.existsSync(output) || fs.statSync(output).mtimeMs < Math.max(fs.statSync(source).mtimeMs, fs.statSync(path.join(path.dirname(source), "file-panel.m")).mtimeMs)) {
    const headers = path.resolve(path.dirname(fs.realpathSync(process.execPath)), '../include/node');
    fs.mkdirSync(path.dirname(output), { recursive: true });
    const temp = output + '.' + process.pid;
    try {
      execFileSync('xcrun', ['clang', '-fobjc-arc', '-arch', 'arm64', '-arch', 'x86_64', '-bundle',
        '-undefined', 'dynamic_lookup', '-I', headers, '-framework', 'Cocoa', '-framework', 'ApplicationServices', source, '-o', temp], { stdio: 'inherit' });
      fs.renameSync(temp, output);
    } finally {
      fs.rmSync(temp, { force: true });
    }
  }
  const waitSource = path.resolve(__dirname, '../native/wait-text.m');
  const waitBinary = path.resolve(__dirname, '../vendor/wait-text');
  if (!fs.existsSync(waitBinary) || fs.statSync(waitBinary).mtimeMs < fs.statSync(waitSource).mtimeMs) {
    const temp = waitBinary + '.' + process.pid;
    try {
      execFileSync('xcrun', ['clang', '-fobjc-arc', '-arch', 'arm64', '-arch', 'x86_64',
        '-framework', 'Foundation', '-framework', 'Vision', '-framework', 'CoreGraphics', waitSource, '-o', temp]);
      fs.renameSync(temp, waitBinary);
    } finally {
      fs.rmSync(temp, { force: true });
    }
  }
}
