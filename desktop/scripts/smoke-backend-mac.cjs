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
  const testRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'tcode-packaged-backend-'));
  const runtimeRoot = path.join(testRoot, 'runtime');
  const logPath = path.join(testRoot, 'backend.log');
  let backend;
  try {
    const config = path.join(testRoot, 'config');
    fs.mkdirSync(config);
    fs.writeFileSync(path.join(config, 'plugins.json'), JSON.stringify({ plugins: [{
      name: 'paper-research-workflow', enabled: true,
      config: { library_wiki_enabled: true, library_wiki_vector_search_enabled: false, library_wiki_markdown_sync_enabled: false },
    }] }), { flag: 'wx' });
    backend = startBackend({
      projectRoot: root,
      runtimeRoot,
      logPath,
      backendExecutable,
      environment: {
        HOME: testRoot,
        TMPDIR: testRoot,
        TCODE_DESKTOP_TEST_INSTANCE: '1', TCODE_DESKTOP_FIXTURE_DIR: config,
        PATH: '/usr/bin:/bin:/usr/sbin:/sbin',
        TCODE_DESKTOP_PAUSE_REMOTE_SERVICES: '1',
      },
    });
    const origin = await backend.ready;
    const headers = { Origin: origin, Cookie: `tcode_desktop_gate=${backend.token}` };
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
    // Dynamic plugin imports can fail even if the host and HTML start successfully.
    const scope = await get('/api/workdirs');
    if (!scope.ok) throw new Error(`Cannot inspect packaged workspaces: ${scope.status}`);
    const { workspace_id: workspace, workdirs } = await scope.json();
    if (!workdirs.some(item => item.name === workspace)) {
      const created = await fetch(new URL('/api/workdirs', origin), {
        method: 'POST', headers: { ...headers, 'Content-Type': 'application/json' },
        body: JSON.stringify({ name: workspace }), signal: AbortSignal.timeout(10_000),
      });
      if (!created.ok) throw new Error(`Cannot prepare packaged workspace: ${created.status}`);
      await created.body?.cancel();
    }
    const types = await get('/api/paper-wiki/entity-types');
    if (!types.ok) throw new Error(`Packaged Wiki unavailable: ${types.status}`);
    const wiki = await types.json();
    if (!wiki.types?.some(item => item.type_id === 'paper')) throw new Error('Missing packaged Wiki defaults');
    console.log(JSON.stringify({ status: 'passed', architecture: process.arch, wikiTypes: wiki.types.length }));
  } catch (error) {
    if (fs.existsSync(logPath)) console.error(fs.readFileSync(logPath, 'utf8'));
    throw error;
  } finally {
    await backend?.stop();
    fs.rmSync(testRoot, { recursive: true, force: true });
  }
}

main().catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});
