// All DOM functions run in the existing isolated Chromium world. They never
// activate the window, touch the system pointer or read a user's browser.
function script(fn, value) {
  const probe = [observe, waitForContent, interact, captureLayout, readableDocument, restoreScroll].includes(fn) ? ', ' + contentProbe.toString() : '';
  return '(' + fn.toString() + ')(' + JSON.stringify(value) + probe + ')';
}

// The initial read and the wake-up check must agree about visibility. A
// hidden template or a spinner in an unrelated sidebar is not a result.
function contentProbe() {
  const normalize = s => (s || '').replace(/\s+/g, ' ').trim().toLowerCase();
  const rendered = el => !!(el?.getClientRects().length && !el.closest('[hidden],[inert]') &&
    (!el.checkVisibility || el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true})));
  const busy = () => {
    const nodes = document.querySelectorAll('h1,h2,h3,[role="status"],main[aria-busy="true"],[role="main"][aria-busy="true"],main [aria-busy="true"],main [role="progressbar"][aria-label]');
    for (const el of nodes) {
      if ((el.getAttribute('aria-busy') === 'true' ||
          /^(searching|loading|正在(?:搜索|加载)|搜索中|加载中)[. …]*$/i.test((el.innerText || el.getAttribute('aria-label') || '').trim()))
          && rendered(el)) return true;
    }
    return false;
  };
  const matches = (el, expected) => el.tagName === 'A' && /^https?:/.test(el.href)
    && normalize(el.innerText || el.getAttribute('aria-label')) === expected && rendered(el);
  const identity = visit => !visit || (document.title === visit.title &&
    (document.querySelector('h1')?.innerText?.trim().slice(0,180) || '') === visit.h1);
  const text = literal => {
    if (!document.body?.innerText.includes(literal)) return false;
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      const el = node.parentElement;
      if (node.nodeValue.includes(literal) && el && rendered(el) && el.innerText?.includes(literal)) return true;
    }
    return false;
  };
  // A pushState URL can already be new while the old content is still on
  // screen. Compare a small in-memory sample, never expose it to the agent.
  const route = () => {
    const main = document.querySelector('main,[role="main"]') || document.body;
    return (main?.innerText || '').trim().slice(0, 600);
  };
  const canScroll = dy => !dy || (scrollY + dy >= -1 &&
    scrollY + dy <= document.scrollingElement.scrollHeight - innerHeight + 1);
  const privateField = el => el.type === 'password' ||
    /(?:^|\s)(?:current-password|new-password|one-time-code|cc-number|cc-csc)(?:$|\s)/i.test(el.autocomplete || '') ||
    /password|passcode|one[-_ ]?time[-_ ]?code|(?:^|\W)(?:otp|cvv|cvc)(?:\W|$)|card[-_ ]?number|密码|验证码|银行卡号/i.test(
      [el.name,el.id,el.placeholder,el.getAttribute('aria-label')].join(' '));
  const restricted = () => !!document.querySelector('dialog[open],[aria-modal="true"],input[type="password"],input[autocomplete="one-time-code"]');
  // While deferred scripts are pending, a name alone is not enough. Only a
  // rendered, unambiguous, ordinary link to another public document can be
  // bound. Re-run this check in the same JS turn as the actual click.
  const plainLink = (name, target) => {
    let href;
    for (const el of document.querySelectorAll('a[href]')) {
      if (!matches(el, name)) continue;
      if (href && el.href !== href) return null;
      href = el.href;
      if (el.closest('form,button,[role="button"],[aria-disabled="true"],[onclick]') ||
          el.matches('[download],[ping],[data-action],[target]:not([target="_self"])') ||
          el.getAttribute('role') && el.getAttribute('role') !== 'link') return null;
    }
    if (!href || href.length >= 180 || (target && (target.tagName !== 'A' ||
        target.href !== href || !matches(target, name)))) return null;
    const dest = new URL(href);
    if (dest.protocol !== 'https:' || dest.origin !== location.origin || dest.username || dest.password ||
        dest.hash || dest.search || dest.pathname === location.pathname) return null;
    return href;
  };
  return {normalize, rendered, busy, matches, identity, text, route, canScroll, privateField, restricted, plainLink};
}

// A deferred script may keep DOMContentLoaded pending long after parsing.
// Sample only a specific read or scroll, without building refs or executing
// page handlers. The host also pins the document, origin and revision.
function readableDocument({url, scroll, literal, link, waitMs}, getProbe = contentProbe) {
  // A parser-blocking resource can leave an empty document for seconds.
  // Listen in the isolated world instead of repeatedly crossing the bridge.
  // Waking up never establishes readiness; recheck the new state below.
  if (waitMs > 0 && location.href === url && document.readyState === 'loading') {
    return new Promise(resolve => {
      const finish = () => {
        clearTimeout(timer);
        document.removeEventListener('readystatechange', finish);
        resolve();
      };
      const timer = setTimeout(finish, Math.min(2000, waitMs));
      document.addEventListener('readystatechange', finish);
    }).then(() => readableDocument({url, scroll, literal, link}, getProbe));
  }
  if (location.href !== url || document.readyState !== 'interactive' || !document.body ||
      document.contentType !== 'text/html' || !document.title || !document.scrollingElement) return null;
  const probe = getProbe();
  if (probe.restricted() || probe.busy()) return null;
  const href = link && probe.plainLink(link);
  if (literal ? !probe.text(literal) : link ? !href : !scroll || !probe.canScroll(scroll)) return null;
  const h1 = document.querySelector('h1');
  if (!literal && (!h1 || !h1.innerText.trim() || !probe.rendered(h1))) return null;
  return {title:document.title, h1:h1?.innerText.trim().slice(0,180) || '', ...(href && {href, link}),
    y:scrollY, height:document.scrollingElement.scrollHeight, viewport:innerHeight, width:innerWidth};
}

// The isolated world inspects bounds only. Mask visible embedded surfaces
// as a whole: their field geometry need not share the top document's origin.
function captureLayout(_options, getProbe = contentProbe) {
  const {privateField} = getProbe();
  if (!innerWidth || !innerHeight || visualViewport?.scale !== 1) return null;
  const rects = [];
  const roots = [document];
  for (const root of roots) {
    for (const el of root.querySelectorAll('*')) {
      if (el.shadowRoot) roots.push(el.shadowRoot);
      if (!el.matches('iframe,frame,object,embed')) {
        if (!el.matches('input,textarea,[contenteditable]')) continue;
        if (!privateField(el) && !['circle','disc','square'].includes(getComputedStyle(el).webkitTextSecurity)) continue;
      }
      const {x,y,width:w,height:h} = el.getBoundingClientRect();
      if (w && h && x < innerWidth && y < innerHeight && x+w > 0 && y+h > 0) rects.push({x,y,w,h});
      if (rects.length > 128) return null;
    }
  }
  return {width:innerWidth, height:innerHeight, rects};
}

function observe(options, getProbe = contentProbe) {
  const {revision, expected, search:wantSearch, upcoming, literal, previousContent} = typeof options === 'number' ? {revision:options} : options;
  const probe = getProbe();
  globalThis.tcodeRefs=new Map();
  const elements = [];
  const forms = new Map();
  const controls = new Map();
  const shown = el => {
    const r = el.getBoundingClientRect();
    return !!(r.width && r.height && !el.closest('[hidden],[inert]') &&
      (!el.checkVisibility || el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true})));
  };
  const visible = el => {
    const r = el.getBoundingClientRect();
    return r.bottom > 0 && r.top < innerHeight && r.right > 0 && r.left < innerWidth;
  };
  const label = el => (el.innerText || el.getAttribute('aria-label') || el.placeholder || '').trim();
  const excluded = el => !!(el.closest('[rel~="sponsored"],[data-ad],[data-ad-id],[data-sponsored],video') ||
    el.querySelector('video') || /\b(?:sponsored|advertisement|video|ad)\b|广告|赞助|视频/i.test(label(el)) ||
    /(?:\/(?:videos?|ads?|adclick)\/|\.(?:mp4|mov|webm)(?:[?#]|$))/i.test(el.href));
  const signature = el => JSON.stringify([el.tagName, el.type, el.name, label(el), el.href,
    el.form?.action, el.form?.method, el.formAction, el.getAttribute('formmethod'), el.value, el.disabled]);
  const blocked = probe.restricted();
  const search = el => !probe.privateField(el) && (el.tagName === 'TEXTAREA' || (el.tagName === 'INPUT' && ['search', 'text'].includes(el.type))) &&
    (/search|搜索|搜一搜|查找|搜尋/i.test([el.type,el.placeholder,el.getAttribute('aria-label'),el.form?.getAttribute('role')].join(' ')) ||
      /^(q|wd|query|search|keyword)$/i.test(el.name || ''));
  const searchForm = form => !!form && Array.from(form.elements).some(el => search(el) && shown(el));
  const publicForm = (el, form) => {
    if (!form || form.method !== 'get' || (form.target && form.target !== '_self') ||
        el.hasAttribute('formaction') || el.hasAttribute('formmethod') || el.hasAttribute('formtarget') ||
        form.querySelector('input[type="password"],input[autocomplete="one-time-code"]')) return false;
    // Some search boxes have an unrelated, unnamed file chooser for image
    // search. Never submit a named file control or a selected file.
    if ([...form.querySelectorAll('input[type=file]')].some(f=>f.name || f.files?.length)
        || Array.from(form.elements).some(probe.privateField)) return false;
    try { return /^https?:$/.test(location.protocol) && new URL(form.action, location.href).origin === location.origin; }
    catch { return false; }
  };
  const candidates = document.querySelectorAll('a,button,input,textarea,select,[role="button"]');
  // Rank the literal requested controls before applying the observation
  // limit, retaining duplicate labels with different destinations.
  let ordered = candidates;
  const wanted = new Set([expected, ...(upcoming || [])].filter(Boolean).map(probe.normalize));
  const destinations = new Map();
  const ambiguous = new Set();
  if (wanted.size || wantSearch) {
    const priority = new Set();
    for (const el of candidates) {
      if (wanted.size && el.tagName === 'A') {
        const name = probe.normalize(label(el));
        if (!wanted.has(name) || !shown(el) || !el.getAttribute('href') || !/^https?:/.test(el.href)) continue;
        if (destinations.has(name) && destinations.get(name) !== el.href) ambiguous.add(name);
        destinations.set(name, el.href);
        priority.add(el);
      } else if (wantSearch && (search(el) || (el.form && el.type === 'submit'))) priority.add(el);
    }
    ordered = new Set([...priority, ...candidates]);
  }
  for (const el of ordered) {
    if (!shown(el)) continue;
    const ref = 'r' + revision + '-e' + elements.length;
    const tag = el.tagName.toLowerCase();
    const sensitive = (tag === 'input' || tag === 'textarea') && probe.privateField(el);
    const entry = {ref, tag, text:sensitive ? '[redacted]' : label(el).slice(0,160),
      value:sensitive ? '[redacted]' : String(el.value || '').slice(0,160)};
    if (visible(el)) entry.in_view = true;
    if (tag === 'a') {
      entry.href = String(el.href || '').slice(0,180);
      if (el.href?.length > 180) entry.href_truncated = true;
      if (excluded(el) || el.matches(':disabled,[aria-disabled="true"]') || el.hasAttribute('download')
          || (el.target && el.target !== '_self')) entry.excluded = true;
    }
    if (!blocked && !el.matches(':disabled,[aria-disabled="true"]') && publicForm(el, el.form)) {
      if (search(el) && !el.readOnly) entry.kind = 'search';
      else if (['button','input'].includes(tag) && /^(go|search|搜索|搜寻|搜尋|查找|搜索网页|search the web)$/i.test(entry.text || entry.value)
               && searchForm(el.form)) entry.kind = 'submit';
      if (entry.kind) {
        if (!forms.has(el.form)) forms.set(el.form, forms.size + 1);
        entry.form = forms.get(el.form);
      }
    }
    globalThis.tcodeRefs.set(ref, el);
    controls.set(ref, {el, form:el.form, kind:entry.kind, signature:signature(el)});
    elements.push(entry);
    if (elements.length >= 200) break;
  }
  // Kept inside this isolated world. A token is usable only while it still
  // names the same control with the same destination and value.
  globalThis.tcodeCheck = (ref, el, kind) => {
    const c = controls.get(ref);
    if (!c || c.el !== el || !el.isConnected || c.form !== el.form || c.signature !== signature(el) || !shown(el)) return false;
    if (!kind) return true;
    if (blocked || probe.restricted()
        || el.matches(':disabled,[aria-disabled="true"]')) return false;
    if (kind === 'link') {
      if (el.tagName !== 'A' || !el.getAttribute('href') || !/^https?:/.test(el.href) ||
          excluded(el) || el.hasAttribute('download') || (el.target && el.target !== '_self')) return false;
      // A second same-name target may have appeared during hydration,
      // after the Python side chose the only candidate in its snapshot.
      const name = probe.normalize(label(el));
      if (wanted.has(name)) {
        if (ambiguous.has(name)) return false;
        for (const other of document.querySelectorAll('a[href]')) {
          if (other !== el && other.href !== el.href && probe.normalize(label(other)) === name && shown(other))
            return false;
        }
      }
      return true;
    }
    return c.kind === kind && publicForm(el, el.form) && visible(el) && (kind !== 'search' || (!el.readOnly && search(el)));
  };
  const viewport = {y:scrollY, height:innerHeight, max_y:Math.max(0, document.scrollingElement.scrollHeight - innerHeight)};
  const titles = Array.from(document.querySelectorAll('h1,h2,h3'));
  const headings = titles.map(el=>el.innerText.trim()).filter(Boolean).slice(0,40);
  const visible_headings = titles.filter(el=>shown(el) && visible(el)).map(el=>el.innerText.trim().slice(0,100)).filter(Boolean).slice(0,10);
  let anchor;
  if (location.hash) {
    try {
      const node = document.getElementById(decodeURIComponent(location.hash.slice(1)));
      const title = node?.matches('h1,h2,h3,h4,h5,h6') ? node : node?.querySelector('h1,h2,h3,h4,h5,h6');
      if (title && shown(title)) anchor = {heading:title.innerText.trim().slice(0,180), in_view:visible(title)};
    } catch { /* Not a document fragment. */ }
  }
  const nav = globalThis.performance?.getEntriesByType?.('navigation')?.[0];
  // This timing sample is removed at the bridge, never treated as page evidence.
  const documentTiming = nav && {first_byte_ms:nav.responseStart, response_end_ms:nav.responseEnd,
    interactive_ms:nav.domInteractive, dom_ready_ms:nav.domContentLoadedEventEnd,
    multiplexed:nav.nextHopProtocol === 'h2' || nav.nextHopProtocol === 'h3'};
  return {headings, visible_headings, anchor, documentTiming, text:document.body?.innerText.slice(0,6000) || '', elements, viewport, restricted:blocked,
    pending_content:probe.busy(),
    ...(previousContent && {route_pending:!probe.route() || probe.route() === previousContent}),
    ...(ambiguous.size && {ambiguous_links:[...ambiguous]}),
    ...(literal && {wait_text_matched:!blocked && probe.text(literal)}),
    pending_controls:!elements.length && !!document.querySelector('a,button,input,textarea'),
    h1:document.querySelector('h1')?.innerText?.trim().slice(0,180) || ''};
}

// A mutation is a reason to look again, not evidence that the page is ready.
// Use a cheap current-state probe before sleeping, covering the gap between
// observing a busy document and registering the observer. Recheck CSS-only
// changes on a bounded timer even if no DOM mutation occurred.
function waitForContent({timeout, expected, busy, search, visit, literal, retryOnly, previousContent, scroll}, getProbe = contentProbe) {
  return new Promise(resolve => {
    const check = getProbe();
    let timer, queued, css;
    const finish = () => {
      observer.disconnect();
      clearTimeout(timer);
      clearTimeout(queued);
      clearTimeout(css);
      resolve(true);
    };
    const probe = () => {
      clearTimeout(queued);
      clearTimeout(css);
      queued = null;
      if (retryOnly) return;
      css = setTimeout(probe, 180);
      if (!check.identity(visit)) return;
      if (previousContent && (!check.route() || check.route() === previousContent)) return;
      if (!check.canScroll(scroll)) return;
      if (literal) {
        if (check.text(literal)) finish();
        return;
      }
      if (expected) {
        for (const anchor of document.querySelectorAll('a[href]')) {
          if (check.matches(anchor, expected)) return finish();
        }
        return;
      }
      if (search) {
        if ([...document.querySelectorAll('input:not(:disabled),textarea:not(:disabled)')].some(el =>
          check.rendered(el) && !el.readOnly && el.getBoundingClientRect().top < innerHeight &&
          el.getBoundingClientRect().bottom > 0 && /search|搜索|查找|搜尋|^q |^wd |^query |^keyword /i.test(
            [el.name, el.type, el.placeholder, el.getAttribute('aria-label'), el.form?.getAttribute('role')].join(' ')))) finish();
        return;
      }
      if (busy) {
        if (!check.busy()) finish();
      } else if ([...document.querySelectorAll('a,button,input,textarea')].some(check.rendered) ||
          (!document.querySelector('a,button,input,textarea') && document.body?.innerText.trim())) finish();
    };
    const observer = new MutationObserver(() => { queued ??= setTimeout(probe, 16); });
    observer.observe(document, {subtree:true, childList:true, characterData:true, attributes:true,
      attributeFilter:['class','style','hidden','disabled','inert','aria-busy','aria-label','href']});
    timer = setTimeout(finish, timeout);
    probe();
  });
}

function interact(args, getProbe = contentProbe) {
  const {action, ref, selector, guard} = args;
  const target = () => {
    if (ref) return globalThis.tcodeRefs?.get(ref);
    if (!selector) return document.activeElement;
    const matches = [...document.querySelectorAll(selector)].filter(el => el.getClientRects().length
      && (!el.checkVisibility || el.checkVisibility({checkOpacity:true,checkVisibilityCSS:true})));
    if (matches.length > 1) return 'ambiguous';
    return matches[0];
  };
  if (guard && (location.href !== guard.url || getProbe().restricted()))
    return {error:'stale_ref'};
  if (args.early && (document.readyState === 'loading' || args.early.viewport !== innerHeight ||
      args.early.width !== innerWidth || !getProbe().rendered(document.querySelector('h1'))))
    return {error:'stale_ref'};
  if (action === 'scroll') {
    const before = scrollY;
    const delta = args.delta_y == null ? (args.delta_x ? 0 : 600) : Number(args.delta_y);
    if (!Number.isFinite(delta)) return {error:'invalid_scroll_delta'};
    if (args.early) {
      const proof = args.early, probe = getProbe();
      if (before !== proof.y || !probe.identity(proof) || probe.busy() || !probe.canScroll(delta))
        return {error:'stale_ref'};
      const height = document.scrollingElement.scrollHeight;
      if (height !== proof.height) {
        // Hydration can resize the same document between the read and the
        // first scroll. Only return a new measurement BEFORE scrollBy.
        if (!proof.remeasured && Math.abs(height - proof.height) <= innerHeight)
          return {error:'stale_ref', reflow:{height, remeasured:true}};
        return {error:'stale_ref'};
      }
    }
    const max = Math.max(0, document.scrollingElement.scrollHeight - innerHeight);
    const expected = Math.max(0, Math.min(before + delta, max));
    window.scrollBy({left:Number(args.delta_x) || 0, top:delta, behavior:'instant'});
    const result = {before, delta, expected, initial:scrollY, height:document.scrollingElement.scrollHeight};
    if (args.cursor) result.pointer = { x: 0.96, y: 0.5, scroll: true };
    if (guard?.kind === 'scroll' && !args.delta_x) result.guardedURL = guard.url;
    return result;
  }
  const el = target();
  if (el === 'ambiguous') return {error:'ambiguous_selector'};
  if (!el?.isConnected || (ref && !globalThis.tcodeCheck?.(ref, el, guard?.kind))) return {error:'stale_ref'};
  if (el.matches(':disabled,[aria-disabled="true"]')) return {error:'browser_control_disabled'};
  if (getProbe().privateField(el)) return {error:'human_review_required'};
  const label = [el.innerText,el.getAttribute('aria-label'),el.name,el.type].filter(Boolean).join(' ');
  if (/password|credit|payment|购买|支付|转账|删除|发送|发布|签署|同意协议|captcha|验证码/i.test(label)) return {error:'human_review_required'};
  if (['fill','type','press'].includes(action) && !/search|搜索|搜一搜|查找/i.test(
      [el.type,el.placeholder,el.getAttribute('aria-label'),el.form?.getAttribute('role')].join(' '))
      && !/^(q|wd|query|search|keyword)$/i.test(el.name || '')) return {error:'human_review_required'};
  if (guard?.input) {
    const field = globalThis.tcodeRefs?.get(guard.input);
    if (!field || !globalThis.tcodeCheck?.(guard.input, field, 'search') || !field.form ||
        field.form !== el.form || field.value !== guard.text) return {error:'stale_ref'};
  }
  if (guard?.kind === 'link' && guard.href && el.href !== guard.href) return {error:'stale_ref'};
  if (args.early) {
    const proof = args.early, probe = getProbe();
    if (action !== 'click' || guard?.kind !== 'link' || !proof.link || guard.href !== proof.href ||
        !probe.identity(proof) || probe.busy() || proof.y !== scrollY ||
        probe.plainLink(proof.link, el) !== proof.href) return {error:'stale_ref'};
    const height = document.scrollingElement.scrollHeight;
    if (proof.height !== height || proof.bounds) {
      const {left, top, width, height:linkHeight} = el.getBoundingClientRect();
      const bounds = [left, top, width, linkHeight];
      if (!bounds.every(Number.isFinite) || width <= 0 || linkHeight <= 0) return {error:'stale_ref'};
      // No click has been dispatched. Only a bounded change to the document
      // height allows a second sample of this exact link in the same world.
      if (!proof.bounds && Math.abs(height - proof.height) <= innerHeight)
        return {error:'stale_ref', reflow:{height, bounds}};
      if (proof.height !== height || !bounds.every((value,i) => value === proof.bounds[i]))
        return {error:'stale_ref'};
    }
  }
  const result = {beforeURL: location.href};
  if (args.cursor) {
    const rect = el.getBoundingClientRect();
    const x = (rect.left + rect.width / 2) / innerWidth;
    const y = (rect.top + rect.height / 2) / innerHeight;
    if (rect.width > 0 && rect.height > 0 && x >= 0 && x < 1 && y >= 0 && y < 1)
      result.pointer = { x, y };
  }
  if (guard && (action === 'click' || action === 'press')) result.previousContent = getProbe().route();
  if (action === 'click') {
    if (guard?.kind === 'link' && el.tagName === 'A') result.linkURL = el.href;
    el.click();
  } else if (['fill','type'].includes(action)) {
    el.focus();
    if (guard && (el !== document.activeElement || !globalThis.tcodeCheck?.(ref, el, 'search'))) return {error:'stale_ref'};
    const setter = Object.getOwnPropertyDescriptor(el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype, 'value')?.set;
    if (!setter || el.readOnly || !el.isConnected) return {error:'browser_input_unavailable'};
    const value = (action === 'type' ? el.value : '') + String(args.text || '');
    setter.call(el, value);
    el.dispatchEvent(new Event('input', {bubbles:true}));
    el.dispatchEvent(new Event('change', {bubbles:true}));
    result.valueMatched = el.value === value;
  } else if (action === 'press') {
    el.focus();
    if (el !== document.activeElement) return {error:'browser_input_unavailable'};
    if (guard && !globalThis.tcodeCheck?.(ref, el, 'search')) return {error:'stale_ref'};
  }
  return result;
}

// Keep the clock in the host. Background tab timers can be throttled for
// hundreds of milliseconds, while a synchronous probe is available immediately.
function scrollSample({layoutOnly = false} = {}) {
  let reserved = false;
  const fonts = document.fonts?.status === 'loading';
  const images = Array.from(document.images).some(image => {
    if (image.complete || image.getClientRects?.().length === 0) return false;
    const rect = image.getBoundingClientRect();
    if (rect.top >= innerHeight || rect.bottom < 0 || rect.left >= globalThis.innerWidth || rect.right < 0) return false;
    // Hidden images report a zero rectangle at (0,0). For intermediate
    // DOM-only scrolls, an undecoded image with space already reserved at
    // its declared ratio needs stable geometry, not a completed download.
    if (rect.height === 0 && rect.width === 0 && image.closest?.('[hidden], [inert]')) return false;
    if (layoutOnly && rect.width > 0 && rect.height > 0) {
      const w = Number(image.getAttribute('width')), h = Number(image.getAttribute('height'));
      if (w > 0 && h > 0 && Math.abs(rect.width*h/w - rect.height) <= 2) {
        reserved = true;
        return false;
      }
    }
    return true;
  });
  const sample = {y:scrollY, height:document.scrollingElement?.scrollHeight, pending:fonts || images, reserved};
  // A font anywhere in the document can keep fonts.status pending. When
  // the caller only needs DOM coordinates, verify viewport geometry too.
  // Do not include any page text or treat unknown image sizes as stable.
  if (layoutOnly && fonts && !images && document.elementFromPoint && document.readyState !== 'loading' &&
      innerWidth > 0 && innerHeight > 0 && sample.height) {
    const layout = [innerWidth, innerHeight];
    for (const y of [0.2, 0.5, 0.8]) {
      const rect = document.elementFromPoint(innerWidth/2, innerHeight*y)?.getBoundingClientRect();
      if (!rect || !(rect.width > 0 && rect.height > 0)) return sample;
      layout.push(rect.left, rect.top, rect.width, rect.height);
    }
    if (layout.every(Number.isFinite)) sample.layout = layout.join(',');
  }
  return sample;
}

// One absolute correction only. A late layout change can put the viewport
// back at its exact origin after the requested position was already reached.
function restoreScroll({url, y, height, target, landing}, getProbe = contentProbe) {
  if (location.href !== url || scrollY !== y || document.readyState !== 'complete' ||
      document.scrollingElement?.scrollHeight !== height || Math.abs(target - y) > innerHeight) return false;
  const probe = getProbe();
  if (landing && (landing.viewport !== innerHeight || !probe.identity(landing) ||
      !probe.rendered(document.querySelector('h1')))) return false;
  if (probe.restricted() || probe.busy() || !probe.canScroll(target - y)) return false;
  window.scrollTo({top:target, behavior:'instant'});
  return true;
}

module.exports = {script, observe, interact, waitForContent, scrollSample, captureLayout, readableDocument, restoreScroll};
