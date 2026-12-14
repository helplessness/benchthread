// Run only against a fresh TCODE_WIKI_FIXTURE_MATERIALS=1 temporary workspace.
const { app, BrowserWindow } = require('electron');
const assert = require('node:assert/strict');

async function exercise() {
  const check = (ok, description) => { if (!ok) throw new Error(description); };
  const get = async path => {
    const response = await fetch('/api/paper-wiki/' + path);
    check(response.ok, 'Failed ' + path);
    return response.json();
  };
  const marker = await get('test-materials-fixture');
  check(marker.temporary && marker.model === 'stub', 'Requires the isolated materials fixture');
  const all = s => Array.from(document.querySelectorAll(s));
  const wait = async (fn, name) => {
    for (let i = 0; i < 125; i++) {
      const node = fn();
      if (node) return node;
      await new Promise(resolve => setTimeout(resolve, 40));
    }
    throw new Error(name + ': ' + document.body.innerText.slice(-800));
  };
  const find = (selector, text = '') => wait(() => all(selector).find(el =>
    el.textContent.includes(text) && el.getClientRects().length), selector + ' ' + text);
  const click = async (selector, text) => {
    const el = await find(selector, text);
    check(!el.disabled, 'Disabled: ' + selector + ' ' + text);
    el.click();
  };
  const input = (selector, text) => {
    const el = document.querySelector(selector);
    el.value = text;
    el.dispatchEvent(new Event(el.tagName === 'SELECT' ? 'change' : 'input', { bubbles: true }));
  };
  const fits = () => {
    for (const element of all('.wm-review,.wm-list,.wm-editor,.wm-line,.wiki-inbox main')) {
      check(element.scrollWidth <= element.clientWidth + 1,
        'Horizontal overflow: ' + element.className + ' ' + element.scrollWidth + '/' + element.clientWidth);
    }
  };
  const confirm = () => click('dialog[open] button.feedback-primary');
  const save = async message => {
    const before = document.querySelector('.wm-toggle');
    await click('.wm-editor button[type=submit]');
    await find('dialog[open]', '不会直接发布');
    await confirm();
    await wait(() => !before.isConnected, message);
    await find('.wm-toggle', message);
    check(document.querySelector('.wr-footer button').disabled, 'Revision should not preselect changes');
  };
  await click('.wiki-view-tabs button', '测量核验');
  await find('.wv-scope','已发布条目');
  await click('.wv-screen .we-empty button','查看待审核提案');
  const first=await find('input[aria-label="选中提案 ' + marker.proposal_id + '"] + button');
  check(first.getBoundingClientRect().top<innerHeight*.28,'Proposal hidden by utility controls');
  window.openReview = async () => {
  await click('input[aria-label="选中提案 ' + marker.proposal_id + '"] + button');
  const panel = await find('.wm-toggle','待归属 3');
  const claim=await find('.wr-claim','样品 A');
  const inbox = document.querySelector('.wiki-inbox').getBoundingClientRect();
  const area = claim.getBoundingClientRect();
  check(area.top - inbox.top < inbox.height * .35, 'First claim buried below controls');
  if (inbox.width >= 1000) check(area.width > inbox.width * .6,'Proposal list squeezed out the article');
  check(!document.querySelector('.wiki-inbox>aside').getClientRects().length,'Article should own the reader');
  check(panel.innerText.includes('待归属 3'),'Hidden measurement status');
  const host = document.querySelector('.wiki-inbox main');
  check(parseFloat(getComputedStyle(host).paddingBottom) === 0,
    'Article text can peek through below the sticky approval bar');
  host.scrollTop = 90;
  const savedTop = host.scrollTop;
  const paint = () => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  await click('.wm-toggle');
  await paint();
  check(!claim.getClientRects().length && !document.querySelector('.wr-footer').getClientRects().length,
    'Article approval controls compete with measurement editing');
  await click('.wm-toggle','返回结论审核');
  await paint();
  check(Math.abs(host.scrollTop - savedTop) <= 1 && claim.getClientRects().length, 'Lost article position');
  host.scrollTop = 0;
  check(panel.textContent.includes('待核实 1') && panel.textContent.includes('已匹配 1'), 'Unexpected measurement counts');
  };
  window.startReview = async () => {
  const openIndex=async()=>{
    if(!document.querySelector('.wr-index').getClientRects().length) await click('.wr-jump');
  };
  await openIndex();
  await click('.wr-select button','全选本页');
  await click('.wr-rows button','薄膜电导率');
  check(all('.wr-claim input[type=checkbox]:disabled:not(:checked)').length === 4, 'Unresolved records selected');
  await click('.wr-claim-actions button','确认实体归属');
  const editor = await find('.wm-editor','样品 A');
  const listBox = document.querySelector('.wm-list').getBoundingClientRect();
  const editorBox = editor.getBoundingClientRect();
  if (document.querySelector('.wm-review').clientWidth >= 830) {
    check(Math.abs(editorBox.top - listBox.top)<3 && editorBox.left >= listBox.right,
      'Wide editor should sit beside the measurement list');
  } else {
    check(editorBox.top>=listBox.bottom && editorBox.top<innerHeight*.78,'Narrow editor is buried or overlaps the list');
  }
  await click('.wm-line button','原文');
  await find('.wiki-source-pane','350 K');
  await click('.wiki-source-pane button','关闭证据');
  await click('.wm-editor button','选中同名对象');
  await find('.wm-editor','已选 2 条');
  input('.wm-editor [type=search]', '样品 A');
  await wait(() => all('.wm-editor option').some(o => o.textContent.includes('其他论文')), 'Manual search');
  input('.wm-editor [type=search]', '');
  await click('.wm-editor button','请 Agent 建议归属');
  await find('.wm-suggestion','薄膜样品');
  check(document.querySelector('.wm-editor [type=submit]').disabled, 'Suggestion selected without review');
  await click('.wm-suggestion button','使用建议');
  await find('.wm-editor p','归属到');
  await wait(() => document.querySelector('.wm-editor select').selectedOptions[0]?.textContent.includes('薄膜样品'),
    'Suggestion and selected option disagree');
  fits();
  document.querySelector('.wm-review').scrollIntoView({block:'start'});
  window.completeReview = async () => {
    await save('待归属 1');
    await click('.wm-toggle');
    await click('.wm-options button','待核实');
    await click('.wm-line label','样品 C');
    await find('.wm-issue');
    fits();
    check(document.querySelector('input[name=value]').value === '99', 'Expected wrong extraction');
    await click('.wm-editor button[type=submit]');
    await confirm();
    await find('.wm-editor [role=alert]');
    input('input[name=value]', '18');
    await save('待归属 2');
    await click('.wm-toggle');
    await click('.wm-line label','样品 C');
    await click('.wm-editor button','新建条目');
    await wait(() => all('.wm-editor option').some(o => o.value === 'material'), 'Approved material type');
    input('select[name=page_type]', 'material');
    fits();
    await save('已匹配 4');
    const pages = async () => (await get('pages?workspace_id=fixture')).pages;
    check(!(await pages()).some(p => p.title === '样品 C'), 'Published without approval');
    await openIndex();
    await click('.wr-rows button','样品 C');
    const claim = await find('.wr-claim','18 S/m');
    claim.querySelector('input').click();
    await click('.wr-footer button','批准所选');
    await confirm();
    await wait(() => !claim.isConnected, 'Approval');
    const newPage = (await pages()).find(p => p.title === '样品 C');
    check(newPage, 'Missing published page');
    const result = await get('pages/' + newPage.page_id + '/measurements?workspace_id=fixture');
    check(result.measurements.length === 1 && result.measurements[0].scope.metrics[0].value === 18,
      'Incorrect value after approval');
    const queue = await get('proposals?workspace_id=fixture&status=pending_review');
    check(queue.proposals.length === 1, 'No retained proposal');
    await click('.wiki-view-tabs button', '知识条目');
    await click('#wiki-page-directory button', '样品 C');
    await click('.wiki-data-appendix summary', '实验数据附录');
    const published = await find('.wiki-data-appendix td', '18 S/m');
    check(published.parentElement.innerText.includes('310 K'), 'Published condition missing');
    check(!published.parentElement.innerText.includes('99'), 'Original incorrect value visible');
    await click('.wiki-data-appendix button','查看原文证据');
    await find('.wiki-source-pane','310 K');
    await click('.wiki-source-pane button','关闭证据');
    return { width: innerWidth, revision: newPage.revision, pending: queue.proposals.length };
  };
  };
}

app.whenReady().then(async () => {
  const narrow = process.argv.includes('--narrow-web');
  const window = new BrowserWindow({ show: false, width: narrow ? 375 : 1100, height: 820 });
  const timer = setTimeout(() => app.exit(1), 35000);
  try {
    const base = process.env.TCODE_WIKI_FIXTURE_UI || 'http://127.0.0.1:5279';
    assert.equal(new URL(base).hostname, '127.0.0.1');
    await window.loadURL(base + '/tests/acceptance/wiki-entity-links.html' + (narrow ? '' : '?desktop'));
    await window.webContents.executeJavaScript('(' + exercise.toString() + ')()');
    const capture=async suffix=>{
      if(!process.env.TCODE_WIKI_CAPTURE) return;
      await new Promise(r=>setTimeout(r,220));
      const png=(await window.capturePage()).toPNG();
      require('node:fs').writeFileSync(process.env.TCODE_WIKI_CAPTURE.replace(/\.png$/,suffix+'.png'),png);
    };
    await capture('-queue');
    await window.webContents.executeJavaScript('window.openReview()');
    await capture('-detail');
    await window.webContents.executeJavaScript('window.startReview()');
    await capture('');
    console.log('Measurement review passed', await window.webContents.executeJavaScript('window.completeReview()'));
  } catch (error) {
    console.error(error);
    process.exitCode = 1;
  } finally {
    clearTimeout(timer);
    window.destroy();
    app.exit(process.exitCode || 0);
  }
});
