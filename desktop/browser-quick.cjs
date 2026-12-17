// Closed local commands for the manually controlled embedded tab only.
// Raw input never becomes code, a navigation URL or a model request.
function parseQuick(text) {
  if (typeof text !== 'string' || text.length > 60) return null;
  const s = text.trim().toLowerCase().replace(/[。！!]$/, '').replace(/^(?:请|帮我)/, '').trim();
  if (/^(再来一次|重复一次|再一次|repeat|again)$/.test(s)) return {kind:'repeat'};
  if (/^(返回|后退|返回上一页|退回上一页|go back|back)$/.test(s)) return {kind:'back'};
  if (/^(前进|前进一页|go forward|forward)$/.test(s)) return {kind:'forward'};
  if (/^(重置缩放|还原缩放|恢复原始大小|zoom reset)$/.test(s)) return {kind:'zoom', step:0};
  if (/^(?:再)?(?:放大(?:一点)?|zoom in)$/.test(s)) return {kind:'zoom', step:1};
  if (/^(?:再)?(?:缩小(?:一点)?|zoom out)$/.test(s)) return {kind:'zoom', step:-1};
  if (/^(回到顶部|回顶部|到页首|滚到顶部|top)$/.test(s)) return {kind:'scroll', edge:'top'};
  if (/^(到底部|到页尾|滚到底部|bottom)$/.test(s)) return {kind:'scroll', edge:'bottom'};
  const m = /^(?:再)?(?:往|向)?([上下])(?:翻|滚动?|滑动?)?(一点|一页|半页|\s*\d{1,4}\s*(?:像素|px))$/.exec(s)
    || /^(?:page|scroll) (up|down)(?: (\d{1,4}) ?px)?$/.exec(s);
  if (!m) return null;
  const direction = /^(上|up)$/.test(m[1]) ? -1 : 1;
  const unit = (m[2] || '一页').trim();
  if (unit === '一页' || unit === '半页') return {kind:'scroll', pages:direction * (unit === '一页' ? 1 : 0.5)};
  const pixels = unit === '一点' ? 160 : parseInt(unit,10);
  return pixels > 0 && pixels <= 2400 ? {kind:'scroll', pixels:direction*pixels} : null;
}

function pageToken(page) {
  return page.documentId ? page.documentId + '.' + page.revision : '';
}

// Runs in the existing isolated world. Compare and move synchronously. No
// synthetic pointer events, focus, form access or keyboard shortcuts.
function quickScroll({url, command, previous}) {
  const root = document.scrollingElement;
  if (location.href !== url || !root || (previous && (Math.abs(scrollY-previous.y) > 1
      || innerHeight !== previous.height || root.scrollHeight !== previous.total))) return null;
  const before = scrollY;
  const max = Math.max(0,root.scrollHeight - innerHeight);
  const distance = command.pixels || Math.round(innerHeight * (command.pages || 0));
  const target = command.edge === 'top' ? 0 : command.edge === 'bottom' ? max : Math.max(0,Math.min(max,before+distance));
  window.scrollTo({top:target,behavior:'instant'});
  if (Math.abs(scrollY - target) > 1) return null;
  return {before, y:scrollY, height:innerHeight, total:root.scrollHeight};
}

async function quickCommand(browser, page, host, request) {
  const wc = page.contents;
  const current = () => !page.closed && page.host === host && page.takenOver && !page.loginWait
    && request.pageToken && request.pageToken === pageToken(page) && !page.navigationPending
    && !page.loadingDocument && !wc.isDestroyed() && !wc.isLoadingMainFrame() && /^https?:\/\//.test(wc.getURL());
  const prior = page.quickLast;
  page.quickLast = null;
  if (!current()) return '当前页面已变化或尚未就绪，请重新确认。';
  const url = wc.getURL();
  let command = parseQuick(request.text);
  if (!command) return '未执行。只支持滚动、前进、后退和缩放。';
  const repeat = command.kind === 'repeat';
  if (repeat) {
    if (!prior || performance.now() - prior.at > 15000 || prior.token !== request.pageToken ||
        prior.zoom !== wc.getZoomFactor() || prior.url !== url) return '没有可以重复的操作。';
    command = prior.command;
  }
  const remember = position => {
    page.quickLast = {at:performance.now(),command,token:request.pageToken,zoom:wc.getZoomFactor(),url,position};
  };
  if (command.kind === 'scroll') {
    const params = {url,command,previous:repeat ? prior.position : null};
    const position = await browser.evaluate(page, '('+quickScroll.toString()+')('+JSON.stringify(params)+')',current).catch(()=>null);
    if (!current() || !position || wc.getURL() !== url) return '页面或位置已变化，未能确认滚动。';
    const distance = Math.round(position.y - position.before);
    if (!distance) return '页面已到边界。';
    if (!command.edge) remember(position);
    return '已向' + (distance > 0 ? '下' : '上') + '滚动 ' + Math.abs(distance) + ' 像素。';
  }
  if (command.kind === 'zoom') {
    const before = wc.getZoomFactor();
    const factor = command.step ? Math.min(2,Math.max(0.25,Math.round(before*100+command.step*10)/100)) : 1;
    page.fitWidth = false;
    wc.setZoomFactor(factor);
    const zoom = wc.getZoomFactor();
    if (!current() || Math.abs(zoom - factor)>0.001) return '未能确认缩放。';
    if (command.step && Math.abs(zoom-before)>0.001) remember(null);
    return '当前缩放为 ' + Math.round(zoom*100) + '%。';
  }
  const history = wc.navigationHistory;
  if (command.kind === 'back' && history.canGoBack()) { history.goBack(); return '正在后退。'; }
  if (command.kind === 'forward' && history.canGoForward()) { history.goForward(); return '正在前进。'; }
  return '当前没有可用的历史页面。';
}

module.exports = {parseQuick, pageToken, quickCommand};
