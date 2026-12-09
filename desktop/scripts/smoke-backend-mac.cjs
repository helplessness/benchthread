const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { startBackend } = require('../backend.cjs');

async function main() {
  const root = path.resolve(__dirname, '../..');
  const backendExecutable = path.resolve(process.env.TCODE_PACKAGED_BACKEND ||
    path.join(root, 'build/release/backend/tcode-backend'));
  fs.accessSync(backendExecutable, fs.constants.X_OK);
  const pluginsRoot = path.join(path.dirname(backendExecutable), '_internal/plugins');
  fs.accessSync(pluginsRoot, fs.constants.R_OK);
  if (fs.existsSync(path.join(pluginsRoot, 'third_party_fixtures'))) {
    throw new Error('Packaged backend contains developer plugin fixtures');
  }
  const configRoot = path.join(path.dirname(backendExecutable), '_internal/config');
  if (fs.existsSync(path.join(configRoot, 'templates'))) {
    throw new Error('Packaged backend contains source deployment templates');
  }
  const runtimeRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-packaged-backend-'));
  const logPath = path.join(runtimeRoot, 'backend.log');
  let backend;
  try {
    backend = startBackend({
      projectRoot: root,
      runtimeRoot,
      logPath,
      backendExecutable,
      environment: {
        HOME: runtimeRoot,
        TMPDIR: runtimeRoot,
        PATH: '/usr/bin:/bin:/usr/sbin:/sbin',
        TCODE_BOOTSTRAP_EMAIL: 'packaged-smoke@example.test',
        TCODE_BOOTSTRAP_PASSWORD: 'packaged-smoke-password',
        TCODE_DESKTOP_PAUSE_REMOTE_SERVICES: '1',
      },
    });
    const origin = await backend.ready;
    const headers = { Cookie: `tcode_desktop_gate=${backend.token}` };
    const get = pathname => fetch(new URL(pathname, origin), {
      headers, signal: AbortSignal.timeout(10_000),
    });
    const [health, desktop, services] = await Promise.all([
      get('/api/health'), get('/desktop.html'), get('/api/desktop/services'),
    ]);
    const html = await desktop.text();
    if (!health.ok || !desktop.ok || !/<html/i.test(html)) {
      throw new Error(`Unexpected response: health=${health.status}, desktop=${desktop.status}`);
    }
    if (!services.ok || (await services.json()).local_execution !== 'offline-single-process') {
      throw new Error(`Packaged native Seatbelt probe did not pass (services=${services.status})`);
    }
    if (html.includes(root)) throw new Error('Packaged frontend leaked a source-tree path');
    const entry = html.match(/<script\b[^>]*\bsrc="(\/assets\/desktop-[^"]+\.js)"/i)?.[1];
    if (!entry) throw new Error('Packaged frontend entry script is missing');
    const script = await get(entry);
    if (!script.ok || !script.headers.get('content-type')?.includes('javascript')) {
      throw new Error(`Packaged frontend entry script is unavailable: ${script.status}`);
    }
    await script.body.cancel();
    console.log(JSON.stringify({ status: 'passed', architecture: process.arch }));
  } catch (error) {
    if (fs.existsSync(logPath)) console.error(fs.readFileSync(logPath, 'utf8'));
    throw error;
  } finally {
    await backend?.stop();
    fs.rmSync(runtimeRoot, { recursive: true, force: true });
  }
}

main().catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});
