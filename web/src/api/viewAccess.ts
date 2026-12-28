// A rendered copy cannot grant another read. Refresh its authorization without
// retrieving file bodies, calling the MCP, or resetting an unrelated draft.
export const accessLost = '此内容已不可访问，请核对文件和站点权限。';

export type ViewCheck = (signal: AbortSignal) => Promise<boolean>;

export function watchSiteView(check: ViewCheck, denied: () => void) {
  const controller = new AbortController();
  let pending = false;
  const probe = async () => {
    if (pending || controller.signal.aborted) return;
    pending = true;
    try {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(7000)]);
      const allowed = await check(signal);
      if (!allowed && !signal.aborted) {
        stop();
        denied();
      }
    } catch {
      // Timeouts and interrupted renewal are not evidence of revocation.
      // Any new transfer still needs its own server-side authorization.
    } finally { pending = false; }
  };
  const timer = window.setInterval(probe, 8000);
  const resume = () => { if (!document.hidden) void probe(); };
  window.addEventListener('online', resume);
  document.addEventListener('visibilitychange', resume);
  function stop() {
    controller.abort();
    window.clearInterval(timer);
    window.removeEventListener('online', resume);
    document.removeEventListener('visibilitychange', resume);
  }
  return stop;
}

export function watchSiteResult(job: string, denied: () => void) {
  if (!/^exec-[0-9a-f]{32}$/.test(job)) return () => {};
  return watchSiteView(async signal => {
    const response = await fetch('/api/v1/compute/jobs/' + job + '/artifacts', {
      signal, cache: 'no-store', redirect: 'error', credentials: 'same-origin',
    });
    // Only small receipt metadata is returned here. Finish a successful
    // probe before its timeout aborts the unread stream. A denial is final
    // as soon as its headers arrive, even if its body never completes.
    if (response.ok) await response.arrayBuffer();
    return response.status !== 403 && response.status !== 404;
  }, denied);
}

// An empty event page checks access to a terminal receipt without reading
// the result repeatedly. The same receipt revision must still be current.
export function watchStationReceipt(job: string, revision: number, denied: () => void) {
  if (!/^exec-[0-9a-f]{32}$/.test(job) || !Number.isSafeInteger(revision) || revision < 1) return () => {};
  return watchSiteView(async signal => {
    const response = await fetch('/api/v1/compute/jobs/' + job + '/events?after=' + revision, {
      signal, cache: 'no-store', redirect: 'error', credentials: 'same-origin',
    });
    if ([403, 404, 409].includes(response.status)) return false;
    return !response.ok || (await response.json()).event_cursor === revision;
  }, denied);
}
