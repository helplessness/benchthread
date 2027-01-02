// Run against a disposable scripts.tests.research_local_fixture --packaged-web
// instance only. The fixture provides a single-use login and synthetic workspaces.
const assert = require('node:assert/strict');
const { readFileSync, mkdirSync } = require('node:fs');
const { join } = require('node:path');
const { chromium } = require(process.env.PLAYWRIGHT_CORE || 'playwright-core');
const { origin, start, web, local } = JSON.parse(readFileSync(process.env.PHONE_WEB_FIXTURE, 'utf8'));
const output = process.env.PHONE_EVIDENCE;
assert.ok(web && local && /^http:\/\/127\.0\.0\.1:\d+$/.test(origin));
assert.ok(new URL(start).origin === origin && /^\/start\/[\w-]{43}$/.test(new URL(start).pathname));

(async () => {
  if (output) mkdirSync(output, { recursive: true });
  const browser = await chromium.launch({
    headless: true, executablePath: process.env.CHROME_EXECUTABLE,
    args: ['--use-mock-keychain', '--password-store=basic', '--disable-background-networking', '--disable-extensions'],
  });
  try {
    const context = await browser.newContext({
      viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true, locale: 'zh-CN',
      deviceScaleFactor: 2, colorScheme: 'light', reducedMotion: 'reduce', serviceWorkers: 'block',
    });
    await context.route('**/*', r => new URL(r.request().url()).origin === origin ? r.continue() : r.abort());
    const page = await context.newPage();
    const errors = [], draft = '请核对这两条数据。';
    let uploads = 0, sends = 0;
    page.setDefaultTimeout(8500);
    page.on('pageerror', e => errors.push(e.message));
    page.on('request', r => {
      if (r.method() !== 'POST') return;
      const path = new URL(r.url()).pathname;
      if (path.endsWith('/files/upload')) uploads++;
      if (/guide|\/chat\/|send_message/.test(path)) sends++;
    });
    page.on('websocket', socket => socket.on('framesent', ({ payload }) => {
      if (/"type"\s*:\s*"(?:message|chat|send_message|guide|queue)"|请核对这两条数据/.test(String(payload))) sends++;
    }));
    const waitForLayout = () => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
    const snap = async name => {
      await waitForLayout();
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), name);
      if (output) await page.screenshot({ path: join(output, name + '.png'), animations: 'disabled', scale: 'css' });
    };
    const button = name => page.getByRole('button', { name, exact: true }).first();
    const tap = name => button(name).tap();
    const back = async () => { await page.goBack(); await waitForLayout(); };
    const te = page.locator('[data-composer] textarea:visible').first();
    const panel = page.locator('.task-create-panel');
    const attachment = page.locator('[data-composer]').getByText('sample.txt', { exact: true });
    await page.goto(start);
    await te.waitFor();
    await tap('开启新对话');
    await panel.waitFor();
    await back();
    await panel.waitFor({ state: 'hidden' });
    await tap('选择工作区');
    await button('创建任务').waitFor();
    await snap('01-workspace');
    await tap('创建任务');
    await panel.waitFor({ state: 'hidden' });
    await page.locator('.mobile-heading').filter({ hasText: 'lab' }).waitFor();
    await tap('添加附件');
    await page.locator('input[type=file]').first().setInputFiles({
      name: 'sample.txt', mimeType: 'text/plain', buffer: Buffer.from('A 12\nB 15'),
    });
    await attachment.waitFor();
    await te.fill(draft);
    // Prove offline prevention independently from a pending model catalog.
    await page.locator('[data-composer] button[type=submit]:enabled').waitFor({ timeout: 30000 });
    assert.ok(await button('发送消息').isEnabled());
    await te.press('Enter');
    assert.equal(await te.inputValue(), draft + '\n');
    await te.fill(draft);
    await snap('02-attachment');
    await context.setOffline(true);
    await page.locator('.mobile-heading').filter({ hasText: '网络已断开' }).waitFor();
    assert.ok(await button('发送消息').isDisabled());
    await snap('03-offline');
    await context.setOffline(false);
    await page.locator('.mobile-heading').filter({ hasText: '网络已断开' }).waitFor({ state: 'hidden' });
    assert.ok(await button('发送消息').isEnabled());
    await tap('任务');
    await button('全部可见').waitFor();
    await snap('04-board');
    await back();
    await button('全部可见').waitFor({ state: 'hidden' });
    await attachment.waitFor();
    assert.equal(await te.inputValue(), draft);
    await snap('05-restored');
    await tap('我的');
    await tap('设置');
    await button('关闭设置窗口').waitFor();
    const settings = page.getByRole('dialog', { name: '设置' });
    await settings.getByText('常规', { exact: true }).first().waitFor({ state: 'attached' });
    assert.equal(await settings.getByText('移动访问', { exact: true }).count(), 0);
    assert.equal(await settings.locator('option', { hasText: '移动访问' }).count(), 0);
    await snap('06-settings');
    await back();
    await button('关闭设置窗口').waitFor({ state: 'hidden' });
    await tap('会话');
    await te.focus();
    await waitForLayout();
    await page.setViewportSize({ width: 390, height: 448 });
    await page.locator('html[data-phone-keyboard=open]').waitFor();
    await snap('07-keyboard');
    assert.ok(!(await page.locator('.mobile-tabs').isVisible()));
    assert.ok(await te.evaluate(el => el.getBoundingClientRect().bottom <= innerHeight));
    await te.blur();
    for (const [width, height, screen] of [[320, 568, '08-compact'], [844, 390, '09-landscape']]) {
      await page.setViewportSize({ width, height });
      await page.locator('.mobile-tabs').waitFor();
      await snap(screen);
      assert.ok(await button('发送消息').evaluate(el => {
        const box = el.getBoundingClientRect();
        return box.right <= innerWidth && box.bottom <= innerHeight && box.width >= 40 && box.height >= 40;
      }));
    }
    assert.equal(await te.inputValue(), draft);
    await attachment.waitFor();
    assert.deepEqual({ uploads, sends, errors }, { uploads: 1, sends: 0, errors: [] });
    console.log('Phone site on isolated Web passed', JSON.stringify({ uploads, sends, errors }));
  } finally { await browser.close(); }
})().catch(e => { console.error(String(e.stack || e).replaceAll(start, '[startup]')); process.exitCode = 1; });
