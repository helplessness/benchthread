// Run against the real Wiki acceptance routes with an isolated library.
const { app, BrowserWindow } = require('electron');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const args = process.argv.slice(2);
const example = args[0] === '--example';
const [extraction, pdf] = args.slice(example ? 1 : 0).map(file => path.resolve(file));
if (!extraction || !pdf) throw new Error('Pass [--example] extraction.json source.pdf');

app.whenReady().then(async () => {
  const desktop = new BrowserWindow({ show: false, width: 1140, height: 840 });
  const url = `${process.env.TCODE_WIKI_FIXTURE_UI || 'http://127.0.0.1:5189'}/tests/acceptance/wiki-entity-links.html`;
  assert.equal(new URL(url).hostname, '127.0.0.1');
  const timer = setTimeout(() => app.exit(1), 90000);
  const ui = (win, code) => win.webContents.executeJavaScript(`(async () => {
    async function wait(find) {
      for (let attempt = 0; attempt < 500; attempt++) {
        const result = find();
        if (result) return result;
        await new Promise(resolve => setTimeout(resolve, 100));
      }
      throw Error('Missing control: ' + find + '\\n' + document.body.innerText.slice(-1400));
    }
    const find = (selector, text, root = document) => [...root.querySelectorAll(selector)]
      .find(element => element.textContent.trim().includes(text) && element.getClientRects().length);
    ${code}
  })()`);
  const files = async (win, inputs) => {
    const client = win.webContents.debugger;
    client.attach('1.3');
    try {
      const { root } = await client.sendCommand('DOM.getDocument');
      for (const [selector, file] of inputs) {
        const { nodeId } = await client.sendCommand('DOM.querySelector', { nodeId: root.nodeId, selector });
        assert(nodeId, selector);
        await client.sendCommand('DOM.setFileInputFiles', { nodeId, files: [file] });
      }
    } finally {
      client.detach();
    }
  };
  const capture = async name => {
    const directory = process.env.WIKI_SCREENSHOT_DIR;
    if (directory) fs.writeFileSync(path.join(directory, `${name}.png`), (await desktop.webContents.capturePage()).toPNG());
  };
  try {
    await desktop.loadURL(`${url}?desktop`);
    await ui(desktop, `
      const fixture = await (await fetch('/api/paper-wiki/test-extraction-fixture')).json();
      if (!fixture.temporary) throw Error('Use only the temporary extraction fixture');
      (await wait(() => find('button', '待审核'))).click();
      (await wait(() => find('summary', '导入论文抽取结果'))).click();
    `);
    await files(desktop, [['input[name=extraction]', extraction], ['input[name=pdf]', pdf]]);
    if (example) {
      await ui(desktop, `
        (await wait(() => find('button', '生成待审 Proposal'))).click();
        const index = await wait(() => document.querySelector('.wr-index'));
        if (!index.getClientRects().length) (await wait(() => find('.wr-jump', ''))).click();
        await wait(() => find('.wr-rows button', 'Alpha'));
        (await wait(() => find('.wr-select button', '全选本页'))).click();
        const approve = await wait(() => find('.wr-footer button', '批准所选'));
        approve.click();
        (await wait(() => find('dialog[open] button.feedback-primary', ''))).click();
        await wait(() => !approve.isConnected);
        (await wait(() => find('.wiki-view-tabs button', '知识条目'))).click();
        (await wait(() => find('#wiki-page-directory button', 'Alpha'))).click();
        (await wait(() => find('.wiki-data-appendix summary', '实验数据附录'))).click();
        const row = await wait(() => find('.wiki-data-appendix tr', 'Before 24'));
        if (!row.innerText.includes('After 36')) throw Error('Second metric lost');
        find('button', '查看原文证据', row).click();
        await wait(() => find('.wiki-source-pane', 'Alpha 24 36'));
        (await wait(() => find('.wiki-source-pane button', '打开原文 PDF'))).click();
        await wait(() => document.querySelector('.wiki-source-pane iframe'));
        const fixture = await (await fetch('/api/paper-wiki/test-extraction-fixture')).json();
        if (!fixture.temporary || !fixture.isolated_shares) throw Error('Deletion requires isolated fixture');
        const click = async (selector, label = '') => (await wait(() => find(selector, label))).click();
        await click('.wk-source-header button', '关闭预览');
        await click('.wk-source-header button', '关闭证据');
        await click('.wk-trigger[aria-label="更多操作"]');
        await click('.wk-pop button', '实体类型管理');
        await click('.wk-trigger[aria-label="读物的更多操作"]');
        await click('.wk-pop button', '删除类型及页面');
        const input = await wait(() => document.querySelector('.wk-delete-type input'));
        const remove = find('.wk-delete-type button', '确认删除类型及页面');
        for (const value of ['', 'wrong', 'reading']) {
          input.value = value;
          input.dispatchEvent(new Event('input', { bubbles: true }));
          if (remove.disabled !== (value !== 'reading')) throw Error('Incorrect deletion guard');
        }
        remove.click();
        await wait(() => find('.wk-types [role=status]', '已删除类型'));
        if (find('.wk-type-row', 'reading') || !find('.wk-type-row', 'paper')) throw Error('Incorrect deletion scope');
      `);
      console.log('PASS: public extraction, approval, both readings, original PDF and scoped type deletion');
      return app.exit(0);
    }
    await ui(desktop, `
      (await wait(() => find('button', '生成待审 Proposal'))).click();
      const approve = (root, text) => {
        const box = find('label', text, root)?.querySelector('input[type=checkbox]');
        if (!box) throw Error('Missing record: ' + text);
        if (!box.checked) box.click();
      };
      const variants = [
        ['H334A', 'H334A（His334→Ala）', ['M004','M011','M017','M021','M025'], '17500'],
        ['H334N', 'H334N（His334→Asn）', ['M005','M012','M018','M022','M026'], '2600'],
        ['H334Q', 'H334Q（His334→Gln）', ['M006','M013','M019','M023','M027'], '100'],
      ];
      for (const [name, identity, ids, selectivity] of variants) {
        const title = await wait(() => [...document.querySelectorAll('main section span')]
          .find(el => el.textContent.trim() === 'CcStP ' + name));
        const section = title.closest('section');
        approve(section, identity);
        approve(section, '构建与表达');
        approve(section, 'Rsel = ' + selectivity);
        for (const id of ids) approve(section, id + ' · ');
      }
      const proteinTitle = await wait(() => [...document.querySelectorAll('main section span')]
        .find(el => el.textContent.trim() === 'CcStP'));
      const protein = proteinTitle.closest('section');
      approve(protein, 'Corynebacterium callunae starch phosphorylase (CcStP)');
      find('summary', '审核正文实体链接', [...document.querySelectorAll('main section span')]
        .find(el => el.textContent.trim() === 'CcStP H334N').closest('section')).click();
      find('button', '扫描正文', [...document.querySelectorAll('main section span')]
        .find(el => el.textContent.trim() === 'CcStP H334N').closest('section')).click();
      const variant = [...document.querySelectorAll('main section span')]
        .find(el => el.textContent.trim() === 'CcStP H334N').closest('section');
      const target = await wait(() => variant.querySelector('select[aria-label="「CcStP」的目标条目"] option[value="@1"]')?.parentElement);
      target.value = '@1';
      target.dispatchEvent(new Event('change', { bubbles: true }));
      find('button', '批准所选并应用').click();
      (await wait(() => find('dialog button', '确认继续'))).click();
      await wait(() => !find('button', '批准所选并应用'));
      const importPanel = (await wait(() => find('summary', '导入论文抽取结果'))).parentElement;
      if (!importPanel.open) importPanel.querySelector('summary').click();
    `);
    await files(desktop, [['input[name=extraction]', extraction], ['input[name=pdf]', pdf]]);
    await ui(desktop, `
      (await wait(() => find('button', '生成待审 Proposal'))).click();
      await wait(() => find('label', 'M002 · '));
      (await wait(() => find('button', '知识条目'))).click();
    `);
    const reading = `
      (await wait(() => find('#wiki-page-directory button', 'CcStP H334N'))).click();
      await wait(() => find('article h2', 'CcStP H334N'));
      const lead = await wait(() => document.querySelector('article [aria-label="简介"]'));
      if (!lead.textContent.includes('CcStP') || !lead.textContent.includes('变体')) throw Error('missing summary');
      await wait(() => find('article section[aria-label="变体身份与编号"]', '成熟酶'));
      await wait(() => find('article section[aria-label="构建与表达"]', 'pQE 70-StP'));
      await wait(() => find('article section[aria-label="底物谱与变体观察"]', 'Rsel = 2600'));
      const appendix = (await wait(() => find('summary', '动力学与测量'))).parentElement;
      const article = (await wait(() => find('article h2', 'CcStP H334N'))).closest('article');
      const activityLink = find('nav button', '活性与动力学', article);
      if (!activityLink || !(appendix.compareDocumentPosition(article.querySelector('#wiki-article-text')) & Node.DOCUMENT_POSITION_FOLLOWING)) {
        throw Error('variant measurements are not in the main article');
      }
      activityLink.click();
      if (!appendix.open) throw Error('variant measurements should be visible');
      if (document.querySelector('details[aria-label="实验数据附录"] select')) throw Error('filters leaked into article');
      const rows = [...appendix.querySelectorAll('tbody tr')];
      if (rows.length !== 5 || rows.some(row => !row.cells[1].textContent || !row.cells[3].querySelector('button')))
        throw Error('measurements incomplete');
      if (rows.some(row => /M00[0-9]|M0[12][0-9]/.test(row.cells[0].textContent))) throw Error('measurement IDs visible');
    `;
    await ui(desktop, reading);
    await capture('wiki-entity');
    await ui(desktop, `
      const identitySource = await wait(() => document.querySelector('article section[aria-label="变体身份与编号"] button[aria-label="查看来源"]'));
      const initialWidth = identitySource.closest('main').clientWidth;
      identitySource.click();
      const evidence = await wait(() => [...document.querySelectorAll('aside')].find(el => el.textContent.includes('结论证据')));
      (await wait(() => find('button', '打开原文 PDF', evidence))).click();
      const preview = await wait(() => document.querySelector('.wiki-source-pane .wiki-pdf-preview'));
      const pdfFrame = await wait(() => preview.querySelector('iframe'));
      const view = new URLSearchParams(new URL(pdfFrame.src).hash.slice(1));
      if (!view.get('page') || !(await fetch(pdfFrame.src)).ok) throw Error('evidence PDF unavailable');
      const reader = identitySource.closest('main');
      const panel = preview.closest('.wiki-source-pane');
      const bounds = panel.getBoundingClientRect();
      if (document.querySelector('dialog[open]') || reader.clientWidth !== initialWidth || panel.closest('.wiki-workarea') || bounds.width < 300) {
        throw Error('PDF must not shrink the reader');
      }
      (await wait(() => find('button', '查看原文证据', [...reader.querySelectorAll('#wiki-article-measurements tbody tr')].find(row => row.textContent.includes('第 4 页'))))).click();
      (await wait(() => find('button', '打开原文 PDF 第 4 页', evidence))).click();
      if (document.querySelector('.wiki-source-pane') !== panel) throw Error('source panel was replaced');
      const updatedPreview = await wait(() => document.querySelector('.wiki-pdf-preview'));
      if (!(await wait(() => updatedPreview.querySelector('iframe'))).src.endsWith('page=4')) throw Error('source page did not update');
      const scroll = reader.scrollTop;
      find('button', '关闭预览', panel).click();
      if (reader.scrollTop !== scroll) throw Error('closing PDF moved the Wiki scroll position');
      find('button', '关闭证据', evidence).click();
      (await wait(() => find('#wiki-entity-relations button', 'CcStP') || find('[data-wiki-page]', 'CcStP'))).click();
      await wait(() => find('article h2', 'CcStP'));
      await wait(() => find('article section[aria-label="名称、分类与结构特征"]', 'Corynebacterium callunae'));
      (await wait(() => find('article button', '返回上一篇'))).click();
      await wait(() => find('article h2', 'CcStP H334N'));
    `);
    await ui(desktop, `
      (await wait(() => find('article #wiki-article-references button', 'Catalytic mechanism'))).click();
      await wait(() => find('article section', '原文摘要'));
      const entitiesSection = await wait(() => [...document.querySelectorAll('article section')].find(el => el.textContent.includes('文中涉及的实体')));
      await wait(() => find('button', 'CcStP H334N', entitiesSection));
    `);
    const downloadPath = path.join(app.getPath('temp'), 'measurements-' + process.pid + '.xlsx');
    const download = new Promise(resolve => desktop.webContents.session.once('will-download', (_event, item) => {
      item.setSavePath(downloadPath);
      item.once('done', (_event, status) => resolve(status));
    }));
    await ui(desktop, `
      (await wait(() => find('article button', '返回上一篇'))).click();
      await wait(() => find('article h2', 'CcStP H334N'));
      const appendix = (await wait(() => find('summary', '动力学与测量'))).parentElement;
      if (!appendix.open) appendix.querySelector('summary').click();
      (await wait(() => find('button', '下载 Excel'))).click();
    `);
    assert.equal(await download, 'completed');
    assert.equal(fs.readFileSync(downloadPath).subarray(0, 4).toString('hex'), '504b0304');
    await ui(desktop, `
      for (let attempt = 0; attempt < 6; attempt++) {
        const back = find('article button', '返回搜索结果') || find('article button', '返回上一篇');
        if (!back) throw Error('missing back control');
        back.click();
        await new Promise(resolve => setTimeout(resolve, 250));
        if (find('#wiki-page-directory button', 'CcStP H334A')) break;
      }
      (await wait(() => find('#wiki-page-directory button', 'CcStP H334A'))).click();
      await wait(() => find('article button', '2 条待审核资料'));
    `);
    const narrow = new BrowserWindow({ show: false, width: 390, height: 780 });
    await narrow.loadURL(url);
    await ui(narrow, reading + `
      const table = document.querySelector('table');
      if (table.parentElement.clientWidth > window.innerWidth) throw Error('narrow screen overflow');
      (await wait(() => find('button', '查看原文证据', table))).click();
      (await wait(() => find('button', '打开原文 PDF', document.querySelector('.wiki-evidence-panel')))).click();
      const panel = await wait(() => document.querySelector('.wiki-source-pane'));
      const reader = document.querySelector('main:not([hidden])');
      if (reader.contains(panel) || panel.clientWidth > window.innerWidth || panel.closest('.wiki-workarea')) {
        throw Error('narrow PDF preview should fit the viewport independently');
      }
    `);
    console.log('PASS: extraction review, variant activity, inline PDF, Excel, pending records, narrow renderer');
    app.exit(0);
  } catch (error) {
    console.error(error);
    app.exit(1);
  } finally {
    clearTimeout(timer);
  }
});
