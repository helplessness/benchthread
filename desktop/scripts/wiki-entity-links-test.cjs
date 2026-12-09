// Run Electron against the isolated Wiki acceptance fixture.
const { app, BrowserWindow } = require('electron');
const assert = require('node:assert/strict');

app.whenReady().then(async () => {
  const window = new BrowserWindow({ show: false, width: 1100, height: 780 });
  const timer = setTimeout(() => app.exit(1), 15000);
  try {
    await window.loadURL('http://127.0.0.1:5189/tests/acceptance/wiki-entity-links.html?desktop');
    const result = await window.webContents.executeJavaScript(`(async () => {
      async function find(selector, text) {
        for (let attempt = 0; attempt < 100; attempt++) {
          const match = [...document.querySelectorAll(selector)]
            .find(element => element.textContent.trim().includes(text) && element.getClientRects().length);
          if (match) return match;
          await new Promise(resolve => setTimeout(resolve, 50));
        }
        throw new Error('Missing visible control: ' + text);
      }
      (await find('#wiki-page-directory button', '目标条目')).click();
      await find('article h2', '目标条目');
      (await find('[data-wiki-page]', '后续条目')).click();
      await find('article h2', '后续条目');
      (await find('article button', '返回上一篇')).click();
      await find('article h2', '目标条目');
      (await find('article button', '返回搜索结果')).click();
      await find('#wiki-page-directory button', '目标条目');
      return { desktop: document.documentElement.dataset.desktop, returnedToResults: true };
    })()`);
    assert.deepEqual(result, { desktop: 'true', returnedToResults: true });
    console.log('Electron Wiki navigation passed');
    app.exit(0);
  } catch (error) {
    console.error(error);
    app.exit(1);
  } finally {
    clearTimeout(timer);
  }
});
