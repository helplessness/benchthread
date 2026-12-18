// Run Electron against the isolated Wiki acceptance fixture.
const { app, createTestWindow } = require('./test-electron.cjs');
const assert = require('node:assert/strict');

app.whenReady().then(async () => {
  const web = process.argv.includes('--narrow-web');
  const window = createTestWindow({ width: web ? 375 : 1100, height: 780 });
  const timer = setTimeout(() => app.exit(1), 30000);
  try {
    const base = process.env.TCODE_WIKI_FIXTURE_UI || 'http://127.0.0.1:5189';
    await window.loadURL(base + '/tests/acceptance/wiki-entity-links.html' + (web ? '' : '?desktop'));
    const result = await window.webContents.executeJavaScript(`(async () => {
      const runReview = ${process.argv.includes('--review')};
      async function find(selector, text) {
        for (let attempt = 0; attempt < 100; attempt++) {
          const match = [...document.querySelectorAll(selector)]
            .find(element => element.textContent.trim().includes(text) && element.getClientRects().length);
          if (match) return match;
          await new Promise(resolve => setTimeout(resolve, 50));
        }
        throw new Error('Missing visible control: ' + text);
      }
      const check = (value, label) => { if (!value) throw new Error(label); };
      const fits = selector => {
        const element = document.querySelector(selector);
        check(element && element.getBoundingClientRect().width > 0 && element.scrollWidth <= element.clientWidth + 1, 'Clipped: ' + selector);
      };
      const result = await find('#wiki-page-directory button', '目标条目');
      const tags = [...document.querySelectorAll('.wk-result .wk-entity-type')];
      const tones = () => new Set(tags.map(tag => getComputedStyle(tag).color));
      check(tones().size === 7, 'Missing type colours: ' + [...tones()]);
      document.documentElement.classList.remove('studio-theme');
      check(tones().size === 7, 'Missing dark type colours');
      document.documentElement.classList.add('studio-theme');
      fits('.wk-mast'); fits('.wk-search'); fits('.wk-filters'); fits('.wk-results');
      result.click();
      await find('article h2', '目标条目');
      fits('article'); fits('.wk-reading-tools');
      const lead = await find('.wiki-article-lead [data-wiki-page]', '后续条目');
      const initialColor = getComputedStyle(lead).color;
      check(getComputedStyle(lead).color !== getComputedStyle(lead.parentElement).color, 'Link color matches the surrounding text');
      check(document.querySelectorAll('.wiki-article-lead [data-wiki-page]').length === 1, 'Ambiguous links in the lead');
      const appendix = document.querySelector('#wiki-article-text');
      check(document.querySelector('.wiki-article-lead strong')?.textContent === '目标条目', 'Entry name not emphasized');
      check(!appendix.textContent.includes('综合结论') && !appendix.textContent.includes('参见后续条目'), 'Excerpt duplicated');
      check(!appendix.querySelector('button:not([data-wiki-page])'), 'Link controls visible in reading mode');
      const labels = [...appendix.querySelectorAll('[data-wiki-page]')].map(el => el.textContent);
      check(labels.join(',') === '已指定目标,ＥＰ-２', 'Explicit, full-width, code, or stale link: ' + labels);
      (await find('article .wk-trigger','工具')).click();
      (await find('.wk-pop button','查看完整正文')).click();
      await find('#wiki-article-text button','补充实体链接');
      check(!lead.getClientRects().length, 'The full text should replace the reading view');
      check(appendix.textContent.includes('综合结论'), 'Original Markdown missing');
      (await find('#wiki-article-text [data-wiki-page]', '已指定目标')).click();
      await find('article h2','后续条目');
      (await find('article button','返回上一篇')).click();
      await find('article h2','目标条目');
      await find('#wiki-article-text button','补充实体链接');
      (await find('article button','返回条目')).click();
      const background = document.querySelector('#wiki-article-background');
      background.querySelector('summary').click();
      const key = await find('#wiki-article-background dt', '类别');
      check(+getComputedStyle(key).fontWeight >= 600 && +getComputedStyle(key.nextElementSibling).fontWeight < 600, 'Field hierarchy is missing');
      check(background.textContent.includes('已有 1 条'), 'Missing published status');
      (await find('#wiki-article-background button','再次生成基础知识')).click();
      const cancel = await find('dialog[open] button', '取消');
      check(document.activeElement === cancel, 'Confirmation must default to cancel');
      cancel.click();
      await find('#wiki-article-background button','再次生成基础知识');
      const lastLink = await find('#wiki-article-findings [data-wiki-page]', '后续条目');
      check(lastLink.hasAttribute('data-visited') && getComputedStyle(lastLink).color !== initialColor, 'Full text visit missing');
      lastLink.scrollIntoView({block:'center'});
      const before = lastLink.getBoundingClientRect().top;
      check(lastLink.closest('main').scrollTop > 0, 'The reader did not scroll');
      lastLink.click();
      await find('article h2', '后续条目');
      (await find('article button', '返回上一篇')).click();
      await find('article h2', '目标条目');
      const restored = await find('#wiki-article-findings [data-wiki-page]', '后续条目');
      check(document.querySelector('#wiki-article-background').open, 'Expanded section was lost');
      check(document.activeElement === restored, 'Keyboard focus not restored to the clicked occurrence');
      check(Math.abs(restored.getBoundingClientRect().top - before) < 3, 'Reading position lost');
      const pane = restored.closest('main');
      pane.dispatchEvent(new WheelEvent('wheel'));
      pane.scrollTop = 0;
      document.querySelector('#wiki-article-background').open = false;
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      check(pane.scrollTop === 0, 'Restoration overrode user scrolling');
      check(restored.hasAttribute('data-visited') && getComputedStyle(restored).color !== initialColor, 'Visited link color did not change');
      const unread = await find('#wiki-article-findings [data-wiki-page]', '另一条目');
      check(!unread.hasAttribute('data-visited') && getComputedStyle(unread).color === initialColor, 'Unrelated visit');
      (await find('article button', '返回搜索结果')).click();
      await find('#wiki-page-directory button', '目标条目');
      (await find('.wk-result-heading strong', '另一条目')).click();
      await find('article h2', '另一条目');
      await find('#wiki-article-findings strong', '另一条目');
      check(document.querySelectorAll('#wiki-article-findings strong').length === 1, 'Repeated emphasis on a page without a summary');
      (await find('article button', '返回搜索结果')).click();
      const search = document.querySelector('.wk-search input');
      const type = value => {
        search.value = value;
        search.dispatchEvent(new Event('input', {bubbles:true}));
      };
      type('后续条目');
      (await find('.wk-search button', '搜索')).click();
      const hit = await find('.wk-results mark', '后续条目');
      check(+getComputedStyle(hit).fontWeight >= 600, 'Search term not emphasized');
      type('还没有提交');
      check(hit.isConnected && hit.textContent === '后续条目', 'Unsubmitted query changed the result');
      type('');
      await find('.wk-result-heading strong', '另一条目');
      if (runReview) {
        const fixture = await fetch('/api/paper-wiki/test-reader-fixture').then(response => response.json());
        check(fixture.temporary && fixture.model === 'stub', 'Only use --review with the temporary reader fixture');
        const requests = () => performance.getEntriesByType('resource').filter(item => item.name.includes('/background?'));
        check(requests().length === 0, 'Cancelled generation reached the API');
        (await find('#wiki-page-directory button','目标条目')).click();
        (await find('#wiki-article-background summary', '已有 1 条')).click();
        (await find('#wiki-article-background button','再次生成基础知识')).click();
        (await find('dialog[open] button.feedback-primary','再次生成')).click();
        const busy = await find('#wiki-article-background button','正在生成');
        check(busy.disabled, 'Double submit possible');
        await find('#wiki-article-background button','查看待审核建议');
        check(requests().length === 1, 'Expected exactly one generation request');
        (await find('article button','返回搜索结果')).click();
        (await find('#wiki-page-directory button','目标条目')).click();
        (await find('#wiki-article-background summary','1 条待审核')).click();
        const review = await find('#wiki-article-background button','查看待审核建议');
        check(!review.closest('details').textContent.includes('再次生成'), 'Pending proposal allows duplicate generation');
        review.click();
        await find('.wr-claim', '这条新建议仍然需要人工确认。');
        check(document.querySelector('.wr-footer button')?.disabled, 'Model claim was preselected');
        (await find('.wr-note summary','备注与驳回')).click();
        const reason = (await find('.wr-note label','驳回原因')).querySelector('textarea');
        reason.value = '测试：保留已有条目';
        reason.dispatchEvent(new Event('input', {bubbles:true}));
        (await find('.wr-note button','驳回')).click();
        await find('.paper-wiki-workspace div', '修改建议已驳回');
        (await find('.wiki-view-tabs button','知识条目')).click();
        (await find('#wiki-article-background summary','已有 1 条')).click();
        await find('#wiki-article-background button','再次生成基础知识');
        (await find('article button','返回搜索结果')).click();
        const example = innerWidth < 600 ? '类型示例 method' : '类型示例 gene';
        (await find('.wk-result-heading strong', example)).click();
        const status = await find('#wiki-article-background summary', '基础知识');
        if (status.textContent.includes('尚未生成')) {
          status.click();
          (await find('#wiki-article-background button','生成基础知识')).click();
          (await find('#wiki-article-background button','查看待审核建议')).click();
          const suggestion = await find('.wr-claim','这条新建议仍然需要人工确认。');
          const select = suggestion.querySelector('input[type=checkbox]');
          check(!select.checked, 'New background was checked by default');
          select.click();
          (await find('.wr-footer button','批准所选')).click();
          (await find('dialog[open] button.feedback-primary','确认继续')).click();
          await find('.paper-wiki-workspace div','已应用选中的修改');
          (await find('.wiki-view-tabs button','知识条目')).click();
          (await find('.wk-result-heading strong', example)).click();
        }
        (await find('#wiki-article-background summary','已有 1 条')).click();
        await find('#wiki-article-background p','这条新建议仍然需要人工确认。');
        (await find('#wiki-article-background button','再次生成基础知识')).click();
        await find('dialog[open]', '已有 1 条基础知识');
        (await find('dialog[open] button','取消')).click();
        (await find('article button','返回搜索结果')).click();
      }
      return { desktop: document.documentElement.dataset.desktop === 'true', returnedToResults: true, width: innerWidth };
    })()`);
    assert.equal(result.desktop, !web);
    assert.equal(result.returnedToResults, true);
    const checks = process.argv.includes('--review') ? 'navigation and background review' : 'navigation';
    console.log('Wiki ' + checks + ' passed: ' + (web ? 'Web' : 'Desktop') + ' at ' + result.width + 'px');
    app.exit(0);
  } catch (error) {
    console.error(error);
    app.exit(1);
  } finally {
    clearTimeout(timer);
  }
});
