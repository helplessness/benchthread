// electron-builder removes Electron's resource seals when it renames the
// bundle. Seal local mac builds without looking up a signing identity.
const { execFileSync } = require('node:child_process');
const { readdirSync } = require('node:fs');
const { join } = require('node:path');

module.exports = function sealLocalMac({ electronPlatformName, appOutDir, packager }) {
  if (electronPlatformName !== 'darwin') return;
  const bundle = join(appOutDir, packager.appInfo.productFilename + '.app');
  execFileSync(process.env.TCODE_DESKTOP_PYTHON || 'python3', [
    '-B', join(__dirname, '../../scripts/public_release.py'), '--desktop', bundle,
  ], { stdio: 'inherit' });
  if (packager.platformSpecificBuildOptions.identity !== null) return;
  const frameworks = join(bundle, 'Contents', 'Frameworks');
  const sign = (...args) => execFileSync('/usr/bin/codesign', args, { stdio: 'inherit' });
  const local = ['--force', '--sign', '-', '--timestamp=none'];
  // Sign only the framework subtree recursively. Re-signing the frozen
  // backend under Resources would change the release manifest's digest.
  for (const entry of readdirSync(frameworks, { withFileTypes: true })) {
    if (entry.isDirectory() && /\.(framework|app)$/.test(entry.name)) {
      sign(...local, '--deep', join(frameworks, entry.name));
    }
  }
  sign(...local, bundle);
  sign('--verify', '--deep', '--strict', bundle);
};
