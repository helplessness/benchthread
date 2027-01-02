const fs = require('node:fs');
const path = require('node:path');
const { execFileSync } = require('node:child_process');

function buildNative(output, sources, options) {
  const inputs = sources.map(source => path.resolve(__dirname, '../native', source));
  const target = path.resolve(__dirname, '../vendor', output);
  if (fs.existsSync(target)) {
    const builtAt = fs.statSync(target).mtimeMs;
    if (inputs.every(input => fs.statSync(input).mtimeMs <= builtAt)) return;
  }

  fs.mkdirSync(path.dirname(target), { recursive: true });
  const temp = target + '.' + process.pid;
  try {
    execFileSync('xcrun', [
      'clang', '-fobjc-arc', '-arch', 'arm64', '-arch', 'x86_64', ...options, inputs[0], '-o', temp,
    ], { stdio: 'inherit' });
    fs.renameSync(temp, target);
  } finally {
    fs.rmSync(temp, { force: true });
  }
}

if (process.platform === 'darwin') {
  const headers = path.resolve(path.dirname(fs.realpathSync(process.execPath)), '../include/node');
  buildNative('preview-input.node', ['preview-input.m', 'window-read.m', 'notification-access.m', 'file-panel.m', 'navigation.m', 'verified-input.m', 'capture-privacy.m', 'task-cursor.m', 'window-feed.m'], [
    '-bundle', '-undefined', 'dynamic_lookup', '-I', headers,
    '-framework', 'Cocoa', '-framework', 'UserNotifications', '-framework', 'ApplicationServices',
    '-weak_framework', 'ScreenCaptureKit', '-framework', 'CoreMedia', '-framework', 'CoreVideo',
  ]);
  buildNative('wait-text', ['wait-text.m'], [
    '-framework', 'Foundation', '-framework', 'Vision', '-framework', 'CoreGraphics',
  ]);
}
