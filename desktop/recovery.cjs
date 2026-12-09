function createRecoveryController({ healthCheck, restart, onHealthy = () => {}, setTimer = setTimeout, clearTimer = clearTimeout }) {
  let timer;
  let inFlight;
  let failures = 0;
  let rendererReloadRequested = false;

  function cancel() {
    if (timer) clearTimer(timer);
    timer = undefined;
  }

  async function recover(reason = 'unknown') {
    if (reason === 'renderer-exit') rendererReloadRequested = true;
    if (inFlight) return inFlight;
    cancel();
    inFlight = (async () => {
      let healthy = false;
      try { healthy = await healthCheck(); } catch {}
      const recoveryReason = rendererReloadRequested ? 'renderer-exit' : reason;
      rendererReloadRequested = false;
      try {
        if (healthy) await onHealthy(recoveryReason);
        else await restart();
        failures = 0;
        return healthy ? 'healthy' : 'restarted';
      } catch (error) {
        failures += 1;
        schedule(recoveryReason);
        throw error;
      }
    })().finally(() => {
      inFlight = undefined;
      if (rendererReloadRequested) schedule('renderer-exit');
    });
    return inFlight;
  }

  function schedule(reason = 'backend-exit') {
    if (reason === 'renderer-exit') {
      rendererReloadRequested = true;
      if (inFlight) return;
    }
    if (timer) return;
    const delay = Math.min(30_000, 1_000 * (2 ** Math.min(failures, 5)));
    timer = setTimer(() => {
      timer = undefined;
      void recover(reason).catch(() => {});
    }, delay);
  }

  return { recover, schedule, cancel };
}

module.exports = { createRecoveryController };
