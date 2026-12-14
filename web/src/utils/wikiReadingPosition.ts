// Store only the location, not article content or a detached DOM tree.
export function wikiPosition(pane: HTMLElement, link: HTMLElement) {
  const pageId = link.dataset.wikiPage;
  return {
    pageId,
    occurrence: linksTo(pane, pageId).indexOf(link),
    offset: link.getBoundingClientRect().top - pane.getBoundingClientRect().top,
    scroll: pane.scrollTop,
    expanded: Array.from(pane.querySelectorAll<HTMLDetailsElement>('details[id][open]'), el => el.id),
  };
}

function linksTo(pane: HTMLElement, id?: string) {
  return Array.from(pane.querySelectorAll<HTMLElement>('[data-wiki-page]'))
    .filter(el => el.dataset.wikiPage === id);
}

// Below a long, asynchronously loaded table, scrollTop by itself is clamped
// before the table arrives. Keep the clicked word in place until layout settles.
export function restoreWikiPosition(pane: HTMLElement, saved: ReturnType<typeof wikiPosition>) {
  const article = pane.querySelector('article');
  if (!article) return;
  for (const section of article.querySelectorAll<HTMLDetailsElement>('details[id]')) {
    section.open = saved.expanded.includes(section.id);
  }
  const link = linksTo(pane, saved.pageId)[saved.occurrence];
  for (let parent = link?.parentElement; parent && parent !== pane; parent = parent.parentElement) {
    if (parent instanceof HTMLDetailsElement) parent.open = true;
  }
  const restore = () => {
    if (!link?.isConnected) { pane.scrollTop = saved.scroll; return; }
    const offset = Math.max(50, Math.min(saved.offset, pane.clientHeight - 30));
    pane.scrollTop += link.getBoundingClientRect().top - pane.getBoundingClientRect().top - offset;
  };
  (link || pane).focus({ preventScroll: true });
  restore();
  const observer = new ResizeObserver(restore);
  const events = ['wheel', 'touchstart', 'pointerdown', 'keydown'];
  const stop = () => {
    observer.disconnect();
    clearTimeout(timer);
    for (const type of events) pane.removeEventListener(type, stop, true);
  };
  const timer = window.setTimeout(stop, 3000);
  for (const type of events) pane.addEventListener(type, stop, true);
  observer.observe(article);
  return stop;
}
