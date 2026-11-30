(() => {
  const ruler = document.querySelector('.startup-ruler');
  const deviation = document.getElementById('startup-deviation');
  const calibration = document.querySelector('.startup-calibration');
  const calibrationStatus = document.getElementById('startup-calibration-status');
  const motion = matchMedia('(prefers-reduced-motion: reduce)');
  let frame;
  let startedAt;

  function draw(now) {
    startedAt ??= now;
    const elapsed = (now - startedAt) / 1000;
    // Keep the instrument moving while Electron waits for the backend's ready signal.
    const amplitude = 8 + 20 / (1 + elapsed * .55);
    const offset = -Math.cos(elapsed * 3.9) * amplitude;
    ruler.style.setProperty('--needle-position', `${50 + offset}%`);

    const milliseconds = offset * .012;
    const magnitude = Math.abs(milliseconds).toFixed(3);
    const sign = magnitude === '0.000' ? '' : milliseconds < 0 ? '−' : '+';
    const reading = `${sign}${magnitude} ms`;
    if (deviation.textContent !== reading) deviation.textContent = reading;
    frame = requestAnimationFrame(draw);
  }

  function updateMotion() {
    cancelAnimationFrame(frame);
    startedAt = undefined;
    if (motion.matches || calibration.dataset.ready === 'true') {
      ruler.style.removeProperty('--needle-position');
      deviation.textContent = '0.000 ms';
    } else {
      frame = requestAnimationFrame(draw);
    }
  }

  document.addEventListener('benchthread:startup-ready', () => {
    calibration.dataset.ready = 'true';
    calibrationStatus.textContent = '已归零';
    calibration.querySelector('h1').textContent = '正在打开工作台';
    calibration.querySelector('p').textContent = '本地服务已就绪，正在加载本机工作区。';
    updateMotion();
  }, { once: true });
  motion.addEventListener('change', updateMotion);
  updateMotion();
})();
