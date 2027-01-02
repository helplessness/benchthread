// A scroll event for the previous bottom can arrive after the next streamed
// block has already increased scrollHeight. A user gesture clears that target.
export function followsChatBottom(
  pane: Pick<HTMLElement, 'scrollTop' | 'scrollHeight' | 'clientHeight'>,
  followedTop?: number,
) {
  const bottom = Math.max(0, pane.scrollHeight - pane.clientHeight);
  // Removing the running dock can clamp scrollTop before the final answer
  // grows. Trust that clamp only while the auto target is still armed and
  // the layout actually changed. A gesture clears it even during a resize.
  return bottom - pane.scrollTop <= 4 || pane.scrollTop === followedTop
    || (followedTop !== undefined && pane.scrollTop < followedTop && Math.abs(bottom - followedTop) > 1);
}

// Fixed/popover scroll regions do not reliably chain to their DOM ancestors.
// Keep native scrolling inside the region; only forward at its vertical edge.
export function passVerticalScrollToParent(event: WheelEvent) {
  if (event.defaultPrevented || event.ctrlKey || event.metaKey || Math.abs(event.deltaY) <= Math.abs(event.deltaX)) return;
  const viewport = event.currentTarget as HTMLElement;
  const canMove = (element: HTMLElement) => /auto|scroll/.test(window.getComputedStyle(element).overflowY)
    && (event.deltaY < 0 ? element.scrollTop > 1 : element.scrollTop + element.clientHeight < element.scrollHeight - 1);
  let inner = event.target as HTMLElement | null;
  while (inner && inner !== viewport) {
    if (canMove(inner)) return;
    inner = inner.parentElement;
  }
  if (canMove(viewport)) return;
  let outer = viewport.parentElement;
  while (outer) {
    if (canMove(outer)) {
      event.preventDefault();
      const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? outer.clientHeight : 1;
      outer.scrollBy({ top: event.deltaY * unit, behavior: 'instant' });
      return;
    }
    outer = outer.parentElement;
  }
}
