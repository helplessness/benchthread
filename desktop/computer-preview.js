const frame = document.getElementById('frame');
const video = document.getElementById('video');
const status = document.getElementById('status');
const collapse = document.getElementById('collapse');
let observation = 0;
let key = '', generation = 0, stream = null, lastFrame = 0, frames = 0;
let retryTimer = null, retries = 0;
// Sample the existing exact-window preview locally at most 12 times/s.
// Only a change notification leaves this renderer, never pixels or a hash.
const sample = typeof OffscreenCanvas === 'function'
  ? new OffscreenCanvas(64, 40).getContext('2d', { willReadFrequently: true }) : null;
let previous = null, sampledAt = 0;
function sampleFrame(targetKey, streamId, stamp, metadata) {
  if (!sample || stamp - sampledAt < 83) return;
  sampledAt = stamp;
  sample.drawImage(video, 0, 0, 64, 40);
  const current = sample.getImageData(0, 0, 64, 40).data;
  let changed = 0;
  if (previous) {
    for (let i = 0; i < current.length; i += 4) {
      if (Math.abs(current[i] - previous[i]) + Math.abs(current[i + 1] - previous[i + 1])
        + Math.abs(current[i + 2] - previous[i + 2]) >= 36 && ++changed >= 3) break;
    }
  }
  // Older video tracks publish presentationTime only. It is still a hint,
  // never evidence that the requested operation succeeded.
  const at = metadata.captureTime ?? metadata.presentationTime;
  if (changed >= 3 && Number.isFinite(at) && at >= 0 && at <= stamp) {
    window.computerPreview.changed(targetKey, streamId, performance.timeOrigin + at);
  }
  previous = current;
}
function stopVideo() {
  clearTimeout(retryTimer); retryTimer = null;
  if (stream) console.debug(`TCODE_LOCAL_PREVIEW stopped frames=${frames}`);
  generation++;
  previous = null; sampledAt = 0;
  sample?.clearRect(0, 0, 64, 40);
  stream?.getTracks().forEach(track => track.stop());
  stream = null; video.srcObject = null; video.hidden = true;
  document.body.dataset.previewState = 'stopped';
}
async function startVideo(targetKey) {
  stopVideo();
  const attempt = generation;
  status.textContent = '正在连接画面'; status.hidden = false;
  try {
    const source = await window.computerPreview.source(targetKey);
    if (attempt !== generation) return;
    const next = await navigator.mediaDevices.getUserMedia({ audio: false, video: { mandatory: {
      chromeMediaSource: 'desktop', chromeMediaSourceId: source.id,
      maxWidth: 960, maxHeight: 720, maxFrameRate: 30,
    } } });
    if (attempt !== generation) { next.getTracks().forEach(track => track.stop()); return; }
    stream = next; video.srcObject = next; await video.play();
    if (attempt !== generation) return;
    lastFrame = performance.now();
    const track = next.getVideoTracks()[0];
    track.onended = () => unavailable(attempt);
    track.onmute = () => { video.hidden = true; status.textContent = '画面暂不可用'; status.hidden = false; };
    function onFrame(_now, metadata) {
      if (attempt !== generation) return;
      lastFrame = performance.now(); frames++;
      try { sampleFrame(targetKey, source.stream, lastFrame, metadata); } catch { previous = null; }
      retries = 0;
      if (frames % 50 === 0 || frames === 1) console.debug(`TCODE_LOCAL_PREVIEW live frames=${frames}`);
      const starting = !status.hidden;
      video.hidden = false; status.hidden = true;
      if (starting) renderPointers();
      document.body.dataset.previewState = 'live';
      document.body.dataset.frameCount = String(frames);
      video.requestVideoFrameCallback(onFrame);
    }
    video.requestVideoFrameCallback(onFrame);
  } catch { unavailable(attempt); }
}
function unavailable(attempt) {
  if (attempt !== generation) return;
  stopVideo(); status.hidden = false; status.textContent = '正在等待窗口画面恢复';
  document.body.dataset.previewState = 'unavailable';
  if (key && retries < 3) {
    const expected = generation, targetKey = key;
    retryTimer = setTimeout(() => {
      if (expected === generation && key === targetKey) void startVideo(targetKey);
    }, [500, 1500, 3000][retries++]);
  } else status.textContent = '窗口画面暂不可用';
}
setInterval(() => {
  if (stream && performance.now() - lastFrame > 4000) {
    video.hidden = true; status.hidden = false; status.textContent = '画面暂未更新';
    document.body.dataset.previewState = 'stalled';
  }
}, 1000);
const stack = document.getElementById('stack');
const frontIcon = document.getElementById('front-icon');
let cardSignature = '';
function showIcon(badge, card) {
  badge.textContent = Array.from(card.app)[0] || '•';
  if (card.icon) {
    const img = document.createElement('img');
    img.alt = ''; img.src = card.icon; badge.replaceChildren(img);
  }
}
function renderCards(state) {
  const cards = state?.cards || [];
  const signature = JSON.stringify([state?.key, state?.collapsed, cards]);
  if (cardSignature === signature) return;
  cardSignature = signature;
  stack.replaceChildren();
  frontIcon.hidden = cards.length < 2;
  if (frontIcon.hidden) frontIcon.replaceChildren();
  else showIcon(frontIcon, cards.find(card => card.key === state.key));
  stack.hidden = cards.length < 2 || state.collapsed;
  if (stack.hidden) return;
  for (const card of cards.filter(card => card.key !== state.key)) {
    const button = document.createElement('button');
    button.type = 'button'; button.setAttribute('aria-label', '查看' + card.app + '的预览');
    const badge = document.createElement('span');
    badge.className = 'badge'; badge.setAttribute('aria-hidden', 'true'); showIcon(badge, card);
    const name = document.createElement('span');
    name.className = 'name'; name.textContent = card.app;
    const arrow = document.createElement('span');
    arrow.className = 'switch'; arrow.textContent = '↑'; arrow.setAttribute('aria-hidden', 'true');
    button.append(badge, name, arrow);
    button.onclick = () => window.computerPreview.action('select', card.key).catch(() => {});
    stack.append(button);
  }
}
// Paint above the video, never into the sampled frame. Account for letterboxing.
let pointers = [];
function renderPointers() {
  frame.querySelectorAll('.action-tip').forEach(node => node.remove());
  if (!video.videoWidth || !video.videoHeight || !status.hidden || frame.hidden) return;
  const scale = Math.min(video.clientWidth / video.videoWidth, video.clientHeight / video.videoHeight);
  for (const { x, y, color, number } of pointers) {
    const marker = document.createElement('span');
    marker.className = 'action-tip' + (x > 0.85 ? ' right' : '') + (y > 0.8 ? ' low' : '');
    marker.style.setProperty('--tint', color);
    marker.style.left = (video.clientWidth / 2 + (x - 0.5) * video.videoWidth * scale) + 'px';
    marker.style.top = (video.clientHeight / 2 + (y - 0.5) * video.videoHeight * scale) + 'px';
    marker.textContent = String(number);
    marker.setAttribute('aria-hidden', 'true');
    frame.append(marker);
  }
}
video.addEventListener('resize', renderPointers);
video.addEventListener('playing', renderPointers);
window.computerPreview.onState(state => {
  renderCards(state);
  document.getElementById('app').textContent = state?.app || 'BenchThread';
  frame.hidden = !state || state.collapsed;
  const next = state && !state.collapsed ? state.key : '';
  // Retry a failed connection only on fresh broker evidence, not every status tick.
  if (next !== key || (next && observation !== state.observed_at && document.body.dataset.previewState === 'unavailable')) {
    key = next; retries = 0; if (key) void startVideo(key); else stopVideo();
  }
  observation = state?.observed_at;
  pointers = state?.pointers || [];
  renderPointers();
  collapse.setAttribute('aria-expanded', String(!state?.collapsed));
  collapse.title = state?.collapsed ? '展开预览' : '收起预览';
  collapse.setAttribute('aria-label', collapse.title);
  collapse.querySelector('svg').style.transform = state?.collapsed ? 'rotate(180deg)' : '';
});
const header = document.querySelector('header');
let dragPoint = null;
header.addEventListener('pointerdown', event => {
  if (!event.isPrimary || event.button !== 0 || event.target.closest('button')) return;
  header.setPointerCapture(event.pointerId);
  dragPoint = { x: event.screenX, y: event.screenY };
});
header.addEventListener('pointermove', event => {
  if (!dragPoint || !header.hasPointerCapture(event.pointerId)) return;
  const dx = event.screenX - dragPoint.x, dy = event.screenY - dragPoint.y;
  dragPoint = { x: event.screenX, y: event.screenY };
  if (dx || dy) void window.computerPreview.action('move', { dx, dy }).catch(() => {});
});
header.addEventListener('lostpointercapture', () => { dragPoint = null; });
// Keep clicks on preview controls from moving keyboard focus to a button.
document.addEventListener('mousedown', event => {
  if (event.button === 0 && event.target.closest('button')) event.preventDefault();
});
for (const action of ['stop', 'collapse', 'close']) {
  document.getElementById(action).addEventListener('click', () => {
    if (action !== 'collapse' || stream) { key = ''; stopVideo(); }
    void window.computerPreview.action(action).catch(() => {});
  });
}
window.addEventListener('pagehide', stopVideo);
document.addEventListener('keydown', event => {
  if (event.key === 'Escape') { key = ''; stopVideo(); void window.computerPreview.action('close'); }
});
