// Render the real settings component in an isolated page. No desktop or connector is opened.
const assert = require('node:assert/strict');
const { resolve } = require('node:path');
const { chromium } = require(process.env.PLAYWRIGHT_CORE || 'playwright-core');

(async () => {
  const { build } = await import('vite');
  const { default: solid } = await import('vite-plugin-solid');
  const root = resolve(__dirname, '../..');
  const entry = resolve(root, 'test-pairing.tsx');
  const { output } = await build({
    root, configFile: false, logLevel: 'error',
    plugins: [solid(), {
      name: 'settings-test',
      resolveId(id) { if (id === entry) return id; },
      load(id) {
        if (id === entry) return `
          import { render } from 'solid-js/web';
          import Settings from './src/desktop-app/MobileSettings';
          render(() => <Settings sessionId="current"/>, document.body);
        `;
      },
    }],
    build: { write: false, rollupOptions: { input: entry, output: { inlineDynamicImports: true } } },
  });
  const browser = await chromium.launch({ headless: true, executablePath: process.env.CHROME_EXECUTABLE,
    args: ['--use-mock-keychain', '--password-store=basic', '--disable-background-networking'] });
  try {
    const page = await browser.newPage();
    const errors = [];
    page.setDefaultTimeout(4000);
    page.on('pageerror', e => errors.push(e.message));
    await page.route('**/*', r => r.abort());
    await page.clock.install();
    await page.evaluate(() => {
      const choices = ['current','other'].map(session => ({ session, title: session, workspace: '演示' }));
      window.requests = [];
      window.tcodeDesktop = { mobileAccess: async request => {
        let invitation;
        if (request.action === 'invite') {
          const id = String(window.requests.push(request));
          window.pending = {id, session: request.selection.session, access:request.access, options:request.options,
            expires: Date.now()/1000 + 120, code:'', approved:false};
          invitation = 'https://device.example.test/#' + id;
        }
        if (window.pending?.expires * 1000 <= Date.now() || request.action === 'decide') window.pending = null;
        return structuredClone({enabled:true, devices:[], addresses:[], choices, pending:window.pending, invitation});
      }};
    });
    await page.addScriptTag({type:'module', content:output.find(file => file.type === 'chunk').code});
    const button = name => page.getByRole('button', {name, exact:true});
    const qr = page.getByAltText('手机配对二维码');
    await page.getByLabel('可访问的范围').selectOption('workspace');
    await button('使用智能体').click();
    await page.getByLabel('手机处理工具审批').check();
    await button('扫码连接手机').click();
    const first = await qr.getAttribute('src');
    await page.clock.fastForward(121000);
    await page.getByText('二维码已过期', {exact:true}).waitFor();
    await page.clock.fastForward(20000);
    assert.equal(await qr.count(), 0);
    assert.equal(await page.evaluate(() => window.requests.length), 1);
    await button('刷新二维码').click();
    assert.notEqual(await qr.getAttribute('src'), first);
    const [original, refreshed] = await page.evaluate(() => window.requests);
    assert.deepEqual(refreshed, original);
    assert.equal(refreshed.access, 'agent');
    assert.deepEqual(refreshed.options, {scope:'workspace', approvals:true, computer:false, screen:false});
    await button('取消').click();
    assert.equal(await button('仅查看').getAttribute('aria-pressed'), 'true');
    await page.getByLabel('可访问的范围').selectOption('all');
    await page.getByLabel('授权会话').selectOption('other');
    assert.equal(await page.getByLabel('可访问的范围').inputValue(), 'session');
    await button('使用智能体').click();
    await button('扫码连接手机').click();
    await page.evaluate(() => Object.assign(window.pending, {id:'claim', code:'123456', name:'演示手机'}));
    await page.clock.fastForward(2000);
    await button('确认授权智能体').waitFor();
    await page.clock.fastForward(121000);
    assert.equal(await button('仅查看').getAttribute('aria-pressed'), 'true');
    assert.equal(await button('刷新二维码').count(), 0);
    assert.deepEqual(errors, []);
    console.log('OK: QR expiry, manual renewal, unchanged scope, cancellation, session change, expired claim');
  } finally {
    await browser.close();
  }
})().catch(e => { console.error(e); process.exitCode = 1; });
