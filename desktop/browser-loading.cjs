const {createHash} = require('node:crypto');

function looksLikeLogin(value) {
  try {
    const {hostname, pathname, searchParams} = new URL(value);
    if (hostname === 'x.com' && pathname.startsWith('/i/jf/onboarding/') && searchParams.get('mode') === 'login') return true;
    return /^(login|signin|passport|sso)\./i.test(hostname) || /\/(login|sign[-_]?in|log[-_]?in|authwall|sso)(\/|$)/i.test(pathname);
  } catch { return false; }
}

// BrowserWindow's navigation events and the page state set by create() are
// authoritative. Remove all listeners on every exit, including timeout.
function waitForPage(page, predicate, maxMs) {
  const wc = page.contents;
  if (predicate() || page.closed || wc.isDestroyed?.()) return Promise.resolve();
  const events = ['did-start-navigation', 'did-redirect-navigation', 'did-navigate', 'did-navigate-in-page',
    'dom-ready', 'did-stop-loading', 'did-fail-load', 'destroyed'];
  return new Promise(resolve => {
    const done = () => {
      clearTimeout(timer);
      for (const event of events) wc.removeListener?.(event, check);
      resolve();
    };
    const check = () => {
      if (page.closed || wc.isDestroyed?.() || predicate()) done();
    };
    const timer = setTimeout(done, maxMs);
    for (const event of events) wc.on?.(event, check);
    check();
  });
}

function readStillValid(page, proof) {
  return !!proof && (!page.loadingDocument || page.earlyRead === proof) && !page.awaitingCommit && !page.takenOver &&
    !page.closed && !page.manual && !page.profile && !page.navigationError && page.httpStatus === 200 &&
    !!page.contents && !page.contents.isDestroyed?.() &&
    proof.revision === page.revision && proof.id === page.documentId &&
    proof.url === page.contents.getURL() && proof.title === page.contents.getTitle();
}

function currentRead(page) {
  return page.loadingDocument && readStillValid(page, page.earlyRead) ? page.earlyRead : null;
}

function provenLink(page, args, proof = currentRead(page)) {
  return !!(proof?.link && proof.href && args.action === 'click' && args.screenshot_mode === 'never' &&
    args.guard?.kind === 'link' && args.guard.url === proof.url && args.guard.href === proof.href &&
    args.page_revision === proof.revision && args.ref && !args.channel && !args.public_read_fallback);
}

// Hold the last explicit scroll on each side of a single verified public
// navigation. A different revision, unguarded action or manual page drops it.
// These coordinates never substitute for a fresh observation on return.
function scrollPositions(page, args, state, prior) {
  const {guard} = args, view = state.viewport;
  if (!page.parallelPublic || page.profile || page.manual || page.takenOver || page.closed || page.navigationError ||
      !guard || args.channel || args.public_read_fallback || args.screenshot_mode !== 'never' ||
      !view || !page.documentId || state.restricted || state.error || page.httpStatus !== 200 ||
      !state.url?.startsWith('https://') || looksLikeLogin(state.url) || !state.title || !state.h1 ||
      !Number.isInteger(state.history_index) || state.page_revision !== page.revision) return;
  const meta = {id:page.documentId,revision:page.revision};
  if (guard.kind === 'scroll' && state.scroll?.matched && guard.url === state.url && Number.isFinite(view.y)) {
    return {...meta, other:prior?.id === page.documentId ? prior.other : undefined,
      here:{url:state.url,title:state.title,h1:state.h1,index:state.history_index,
        y:view.y,viewport:view.height,until:performance.now()+8000}};
  }
  const from = prior?.here;
  if (!from || from.url !== guard.url || performance.now() >= from.until ||
      Math.abs(state.history_index-from.index) !== 1 || new URL(state.url).origin !== new URL(from.url).origin) return;
  if (guard.kind === 'link' && guard.href === state.url && state.url_changed && state.history_index === from.index+1)
    return {...meta,other:from};
  if (guard.kind === 'history' && state.history_matched) return {...meta,other:from};
}

// After a verified history move Chromium may restore its saved position
// again at load, even after several exact scrolls. Carry only the original
// landing and the last verified offset through consecutive guarded steps.
function scrollLanding(page, args, state, effect) {
  const view = state.viewport;
  if (!view || state.error || state.restricted || page.httpStatus !== 200 || !page.documentId ||
      page.manual || page.profile || page.takenOver || page.closed || page.loadingDocument ||
      page.navigationError || !state.url?.startsWith('https://') || looksLikeLogin(state.url) ||
      state.page_revision !== page.revision || !Number.isInteger(state.history_index)) return null;
  const height = view.max_y + view.height;
  if (args.guard?.kind === 'history' && state.history_matched === true) {
    return {id:page.documentId, revision:page.revision, url:state.url, index:state.history_index,
      y:view.y, last:view.y, viewport:view.height, height, title:state.title, h1:state.h1,
      until:performance.now()+8000};
  }
  const prior = effect?.landing;
  if (prior && state.scroll?.matched && !effect.restored && height === prior.height &&
      prior.id === page.documentId && prior.index === state.history_index && prior.url === state.url &&
      prior.title === state.title && prior.h1 === state.h1 && prior.viewport === view.height &&
      performance.now() < prior.until) return {...prior, last:view.y, revision:page.revision};
  return null;
}

// Retain only a request ID and a bounded time allowance. Chromium can
// batch script data events until completion, so size is only a budget hint.
function scriptBodyBudget(page, details) {
  if (details.resourceType !== 'script' || !page.scriptRequests.has(details.id) ||
      details.method !== 'GET' || details.statusCode !== 200 || details.fromCache ||
      !page.loadingDocument || page.closed || page.awaitingCommit || page.takenOver ||
      page.manual || page.profile || page.navigationError || page.httpStatus !== 200 ||
      page.contents.isDestroyed?.() || !details.frame || details.frame !== page.contents.mainFrame) return 0;
  const url = page.contents.getURL();
  if (!url.startsWith('https://') || !details.url.startsWith(new URL(url).origin + '/')) return 0;
  const headers = details.responseHeaders || {};
  const length = Object.keys(headers).find(k => k.toLowerCase() === 'content-length');
  const values = headers[length];
  if (!Array.isArray(values) || values.length !== 1 || !/^\d{1,10}$/.test(values[0])) return 0;
  const bytes = Number(values[0]);
  if (bytes < 256 * 1024) return 0;
  return Math.max(20, Math.min(32, Math.ceil(bytes / (32 * 1024)))) * 1000;
}

// After a verified public GET search a large script may still be arriving.
// A single passive wait replaces an immediate handoff to the planner. Never
// redispatch the submit, infer a result from HTTP 200 or follow a replacement.
async function awaitSearchScript(page, args, previousDocument, budget = 8000) {
  const {guard} = args;
  if (!((args.action === 'click' && guard?.kind === 'submit') ||
      (args.action === 'press' && guard?.kind === 'search' && args.key === 'Enter')) ||
      args.screenshot_mode !== 'never' || args.channel || args.public_read_fallback ||
      !guard.input || !guard.text || !guard.expected_link || !page.scriptRequests?.size ||
      !page.loadingDocument || page.closed || page.contents.isDestroyed?.() ||
      page.documentNumber !== previousDocument + 1 || !page.documentId) return false;
  const wc = page.contents, url = wc.getURL(), id = page.documentId;
  if (typeof guard.url !== 'string' || !guard.url.startsWith('https://') ||
      !url.startsWith(new URL(guard.url).origin + '/') || url === guard.url || looksLikeLogin(url) ||
      ![...new URL(url).searchParams.values()].includes(guard.text)) return false;
  const valid = () => !page.closed && !page.profile && !page.manual && !page.takenOver &&
    !page.awaitingCommit && !page.navigationError && !wc.isDestroyed?.() &&
    page.httpStatus === 200 && page.documentId === id && wc.getURL() === url;
  if (!valid()) return false;
  const settled = () => !valid() || !page.loadingDocument;
  await waitForPage(page, settled, budget);
  // Give a single confirmed large, non-cached response a bounded chance
  // to finish. A queued request, small asset or unrelated subframe cannot
  // extend the wait. This does not send another search or execute a script.
  if (!settled() && page.scriptRequests.size === 1) {
    const bodyBudget = page.largeScripts?.get(page.scriptRequests.values().next().value);
    if (bodyBudget) await waitForPage(page, settled, bodyBudget);
  }
  // Chromium can finish the last transfer just before the deadline and
  // deliver dom-ready while the renderer finishes running that script.
  // Only drain that event for the same document. Never extend an in-flight
  // download or treat an empty request set as proof of readiness.
  if (!settled() && !page.scriptRequests.size) await waitForPage(page, settled, 100);
  return valid() && !page.loadingDocument;
}

// The request layer can omit a fragment or preserve it in the URL. An
// explicit different fragment must never match. After commit the browser
// must show the entire destination including the requested fragment.
function matchesDestination(requestURL, destination) {
  return typeof destination === 'string' && !!destination &&
    (requestURL === destination || requestURL === destination.split('#')[0]);
}

// A navigation can be queued behind the previous document's requests. Allow
// one bounded drain of the original, authorized GET. No second click, history
// move or reload. Neither the old page nor a replacement can satisfy it.
async function awaitNavigation(page, args, effect, previous, budget = 8000) {
  const {guard} = args;
  const link = args.action === 'click' && guard?.kind === 'link';
  const history = ['back','forward'].includes(args.action) && guard?.kind === 'history';
  const dest = link ? guard.href : history && guard.visit?.url;
  const read = page.mainRead, wc = page.contents;
  if (!read?.allowed || !dest || (link ? effect?.linkURL : effect?.destination) !== dest ||
      args.screenshot_mode !== 'never' || args.channel || args.public_read_fallback ||
      !guard.url?.startsWith('https://') || !dest.startsWith(new URL(guard.url).origin + '/') ||
      !matchesDestination(read.url, dest) || guard.url.split('#')[0] === dest.split('#')[0] ||
      looksLikeLogin(dest) || !page.loadingDocument || read.sequence !== previous.sequence + 1) return false;
  const valid = () => page.mainRead === read && !page.profile && !page.manual && !page.closed &&
    !page.takenOver && !page.navigationError && !wc.isDestroyed?.() &&
    (page.awaitingCommit ? page.documentNumber === previous.number && wc.getURL() === guard.url :
      page.documentNumber === previous.number + 1 && page.httpStatus === 200 && wc.getURL() === dest);
  if (!valid() || (page.awaitingCommit ? read.finished || !wc.isLoadingMainFrame?.() :
      read.finished && !page.scriptRequests?.size)) return false;
  await waitForPage(page, () => !valid() || !page.loadingDocument, budget);
  return valid() && !page.loadingDocument && !page.awaitingCommit;
}

function sourceRead(page, details, source) {
  if (page.closed || page.manual || page.profile || page.takenOver || page.dataRequests.size < 2 ||
      details.method !== 'GET' || details.resourceType !== 'xhr' || details.referrer !== source ||
      !details.url.startsWith(new URL(source).origin + '/') || page.contents.isDestroyed?.() ||
      page.contents.getURL() !== source) return false;
  try {
    return !!details.frame && details.frame === page.contents.mainFrame && details.frame.url === source;
  } catch { return false; } // Detached frames have no reliable identity.
}

// Reuse the existing navigation timing sample. On multiplexed transports
// let Chromium schedule individual streams. This is a hint for one document
// only, and never affects origin checks or old-page data requests.
function noteTransport(page, timing) {
  if (!timing) return;
  page.nativeAssetDocument = null;
  if (!timing.multiplexed || !page.documentId || page.closed || page.profile || page.manual ||
      page.takenOver || page.httpStatus !== 200 || page.navigationError || page.awaitingCommit) return;
  page.nativeAssetDocument = page.documentId;
  page.assets?.release();
}

// Limit only the first burst of same-origin visual assets. This is a
// per-document queue, not a request filter. Scripts, styles, data and
// other frames always proceed; every released URL still goes through
// the normal network policy. Never hold a resource across a commit.
function assetBudget(page, args) {
  const {guard} = args, source = guard?.url;
  if (!['open','click','press','back','forward'].includes(args.action) ||
      !(guard?.expected_scroll || guard?.expected_search || guard?.expected_link) ||
      args.screenshot_mode !== 'never' || args.channel || args.public_read_fallback ||
      page.manual || page.takenOver || page.closed || page.profile ||
      !source?.startsWith('https://') || looksLikeLogin(source)) return;
  const wc = page.contents, prefix = new URL(source).origin + '/';
  if (page.documentId && page.nativeAssetDocument === page.documentId && wc.getURL() === source) return;
  const active = new Set(), queue = [];
  let timer, id, done = false, promoted = false;
  // During a parallel cold open, leave capacity for the document, styles
  // and scripts. One visual request can start immediately, plus a layout
  // font without waiting behind the icon queue. Never hold up DOM readiness
  // on the queue itself: restore all three slots at DOM ready or the ceiling.
  let starting = page.parallelPublic && args.action === 'open' && guard.kind === 'open' &&
    args.url === source && !!guard.expected_scroll;
  const capacity = font => starting ? (font ? 2 : 1) : 3;
  const pool = {count:0, fontPromotions:0, startupWaits:0, commit() {
    const url = wc.getURL();
    if (done || id || !page.documentId || page.httpStatus !== 200 || !url.startsWith(prefix) ||
        looksLikeLogin(url) || page.takenOver || page.closed || page.manual || page.profile) return;
    id = page.documentId;
    starting = starting && page.loadingDocument && url === source;
    page.scheduledAssets ||= new Set();
    page.assets = pool;
  }, defer(details) {
    if (done || !id || page.documentId !== id || page.awaitingCommit || page.takenOver || page.manual ||
        page.closed || page.profile || wc.isDestroyed?.() || details.method !== 'GET' ||
        !['image','font'].includes(details.resourceType) || !details.url.startsWith(prefix)) return;
    try {
      if (!details.frame || details.frame !== wc.mainFrame || details.frame.url !== wc.getURL()) return;
    } catch { return; }
    // Back/forward and related pages often request the same icons or fonts
    // again. Give Chromium its normal cache path on subsequent encounters.
    // Never store the URL, response, DNS answer or an authorization decision.
    if (page.scheduledAssets.size >= 256) return;
    const key = createHash('sha256').update(details.url).digest('hex');
    if (page.scheduledAssets.has(key)) return;
    page.scheduledAssets.add(key);
    const font = details.resourceType === 'font';
    if (active.size < capacity(font)) { active.add(details.id); return; }
    if (pool.count >= 128) return;
    // Start the ceiling at the first actual wait, not at the first asset.
    // A solitary preload can precede the burst by many seconds.
    if (!timer) timer = setTimeout(() => {
      // A click during this window has already sent the next main GET.
      // Avoid releasing an entire old burst just behind its request.
      if (page.documentId === id && page.linkPriority?.waitingForDestination())
        timer = setTimeout(pool.release, 2300);
      else pool.release();
    }, 700);
    pool.count++;
    if (starting && active.size < 3) pool.startupWaits++;
    return new Promise(resolve => queue.push({id:details.id, font, resolve}));
  }, finish(request) {
    if (active.delete(request)) drain();
  }, ready() {
    if (!starting || page.documentId !== id || page.awaitingCommit || page.loadingDocument) return;
    starting = false;
    drain();
  }, release() {
    done = true;
    clearTimeout(timer);
    if (page.assets === pool) page.assets = null;
    active.clear();
    for (const item of queue.splice(0)) item.resolve();
  }};
  function drain() {
    if (done || page.awaitingCommit || page.documentId !== id) return;
    while (queue.length && active.size < capacity(true)) {
      // Permit a font in the reserved slot. At normal capacity alternate
      // font promotion and FIFO so an older image cannot starve.
      const reserved = active.size >= capacity(false);
      const font = reserved || (!promoted && queue.length >= 3) ? queue.findIndex(item => item.font) : -1;
      if (reserved && font < 0) return;
      promoted = font > 0;
      if (promoted) pool.fontPromotions++;
      const next = promoted ? queue.splice(font, 1)[0] : queue.shift();
      active.add(next.id);
      next.resolve();
    }
  }
  return pool;
}

// A verified result can appear before its page fetches all the snippets.
// Cover only the gap between returning that result and binding the next
// action. Never hold the reads needed to *find* the requested link.
function prepareLink(page, args, result) {
  const source = result.url;
  const name = args.guard?.expected_link;
  if (typeof name !== 'string' || !name.trim() || args.screenshot_mode !== 'never' ||
      args.public_read_fallback || args.channel || page.profile || page.manual || page.takenOver ||
      page.closed || !page.documentId || page.loadingDocument || page.httpStatus !== 200 ||
      result.restricted !== false || result.target_pending || result.error || !source?.startsWith('https://') ||
      looksLikeLogin(source) || page.contents.getURL() !== source || result.page_revision !== page.revision) return;
  const normalize = s => s.replace(/\s+/g,' ').trim().toLowerCase();
  const expected = normalize(name);
  if (result.ambiguous_links?.includes(expected)) return;
  const matches = result.elements?.filter(el => el.tag === 'a' && !el.excluded && !el.href_truncated &&
    normalize(el.text || '') === expected);
  const href = matches?.[0]?.href;
  if (!href?.startsWith(new URL(source).origin + '/') || looksLikeLogin(href) ||
      href.split('#')[0] === source.split('#')[0] || matches.some(el => el.href !== href)) return;

  const wc = page.contents, id = page.documentId, revision = page.revision;
  let resume, timer;
  const pending = new Promise(resolve => { resume = resolve; });
  const events = ['did-start-navigation','did-navigate-in-page','did-fail-load','destroyed'];
  const gate = {count:0, href, release() {
    clearTimeout(timer);
    for (const event of events) wc.removeListener(event, gate.release);
    if (page.preparedLink === gate) page.preparedLink = null;
    resume();
  }, defer(details) {
    if (page.documentId !== id || page.revision !== revision || page.loadingDocument ||
        gate.count >= 128 || !sourceRead(page, details, source)) return;
    gate.count++;
    return pending;
  }};
  page.preparedLink?.release();
  page.preparedLink = gate;
  for (const event of events) wc.on(event, gate.release);
  timer = setTimeout(() => {
    // A slow tool handoff can outlast the first window. Extend only a
    // real backlog on the very same verified results page, once. A new
    // action still releases this gate immediately or takes it over.
    if (gate.count < 2 || page.preparedLink !== gate || page.documentId !== id ||
        page.revision !== revision || page.loadingDocument || page.takenOver || page.manual ||
        page.closed || page.profile || page.navigationError || wc.isDestroyed?.() ||
        wc.getURL() !== source) return gate.release();
    timer = setTimeout(gate.release, 850);
  }, 650);
}

// A departing results page may continue fetching dozens of summaries while
// the link the user requested competes for the same connection. Only defer
// *new* reads from that document, never the navigation or its resources.
function prioritizeLink(page, args) {
  const source = args.guard?.url;
  const followsLink = args.action === 'click' && args.guard?.kind === 'link';
  const history = ['back','forward'].includes(args.action) && args.guard?.kind === 'history';
  if (!(followsLink || history) || args.screenshot_mode !== 'never' ||
      args.channel || args.public_read_fallback || page.profile || page.manual || page.takenOver ||
      (page.loadingDocument && !provenLink(page, args)) || page.httpStatus !== 200 || !page.documentId ||
      typeof source !== 'string' || !source.startsWith('https://') || page.contents.getURL() !== source ||
      looksLikeLogin(source)) return;
  const wc = page.contents, id = page.documentId, outgoingAssets = page.assets;
  const prefix = new URL(source).origin + '/';
  const destination = followsLink ? args.guard.href : args.guard.visit?.url;
  let started = false, resume, pending, timer;
  const release = () => {
    clearTimeout(timer);
    wc.removeListener('did-start-navigation', start);
    for (const event of endEvents) wc.removeListener(event, release);
    resume?.();
    outgoingAssets?.release();
    if (page.linkPriority === priority) page.linkPriority = null;
  };
  const start = (event, url, sameDocument, mainFrame) => {
    if (!(event.isMainFrame ?? mainFrame)) return;
    const target = event.url ?? url;
    if (started || (event.isSameDocument ?? sameDocument) || !target?.startsWith(prefix) ||
        looksLikeLogin(target)) return release();
    started = true;
  };
  const committing = () => page.linkPriority === priority && !page.profile &&
    !page.manual && !page.closed && !page.takenOver && page.awaitingCommit &&
    page.documentId === id && !wc.isDestroyed?.() && wc.getURL() === source &&
    wc.isLoadingMainFrame?.() && !page.navigationError;
  const priority = {count:0, release, waitingForDestination() {
    const read = page.mainRead;
    return started && committing() && read?.allowed && !read.finished &&
      matchesDestination(read.url, destination) && source.split('#')[0] !== destination.split('#')[0];
  }, defer(details) {
    if (!started || !page.awaitingCommit || page.documentId !== id || priority.count >= 128 ||
        !sourceRead(page, details, source)) return;
    if (!pending) {
      pending = new Promise(resolve => { resume = resolve; });
      timer = setTimeout(() => {
        // A slow main-frame response may still be competing with this
        // burst. Do not release it back onto the same connection at once.
        if (priority.count < 2 || !committing()) return release();
        timer = setTimeout(() => {
          // Only a large backlog competing with the exact authorized live
          // GET can outlast the ordinary 8 s limit. Never extend the action.
          if (priority.count < 8 || !priority.waitingForDestination()) return release();
          timer = setTimeout(release, 8000);
        }, 5000);
      }, 3000);
    }
    priority.count++;
    return pending;
  }};
  const endEvents = ['dom-ready', 'did-stop-loading', 'did-fail-load', 'destroyed'];
  wc.on('did-start-navigation', start);
  for (const event of endEvents) wc.on(event, release);
  page.linkPriority = priority;
  return priority;
}

module.exports = {waitForPage, currentRead, readStillValid, provenLink, scrollLanding, scrollPositions, scriptBodyBudget, awaitSearchScript, awaitNavigation, assetBudget, noteTransport,
  prioritizeLink, prepareLink, looksLikeLogin};
