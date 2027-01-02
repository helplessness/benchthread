// A navigation receipt covers one background click in a validated GUI lane.
// It never supplies pixels, field bindings or evidence about document contents.
const navToken = /^nav:[A-Fa-f0-9-]{36}:\d{1,2}$/;
const modal = new Set(['AXSheet', 'AXDialog', 'AXSystemDialog', 'AXAlert', 'AXPopover', 'AXMenu']);
const pageCounter = /(?:页码\s*[:：]?|\bpage)\s*(\d+)\s*(?:\/|of)\s*(\d+)\s*$/i;

function pageNumber(caption, title, total) {
  const m = typeof caption === 'string' && pageCounter.exec(caption);
  if (!m || !title || caption.slice(0, m.index).replace(/[\s–—-]+$/, '') !== title ||
      !Number.isSafeInteger(total) || total < 2 || Number(m[2]) !== total) return;
  const n = Number(m[1]);
  if (n >= 1 && n <= total) return n;
}

// Seed only from a complete, uniquely identified page group in an approved
// full observation. No document path, selected page or control token is cached.
function pageSource(result) {
  const rows = result.elements, title = result.window_title;
  if (!Array.isArray(rows) || !title || result.native_navigation_only || result.file_panel ||
      result.screenshot_frame_valid !== true || result.degraded_reason || result.image_contract_error ||
      result.on_current_space === false || result.capture_privacy === 'withheld' ||
      result.background_input?.observation?.frame_freshness === 'unknown' ||
      rows.some(e => e.modal || e.protected || e.secure || modal.has(e.role) || modal.has(e.subrole) ||
        ['AXSecureTextField','AXBusyIndicator','AXProgressIndicator'].includes(e.role))) return;
  const windows = rows.filter(e => e.role === 'AXWindow');
  const group = rows.filter(e => navToken.test(e.element_token));
  const total = group.length;
  if (windows.length !== 1 || total !== result.native_navigation_count || total > 40 ||
      group.some(e => e.role !== 'AXPage' || !e.label || e.actions?.length !== 1 || e.actions[0] !== 'AXScrollToVisible') ||
      new Set(group.map(e => e.label)).size !== total || !pageNumber(windows[0].label, title, total)) return;
  // A separate visible counter could also satisfy a subsequent wait.
  if (rows.some(row => row !== windows[0] && [row.title,row.label,row.description,row.value]
      .some(text => typeof text === 'string' && text.includes('/'+total)))) return;
  return {title, total, caption:windows[0].label};
}

function pageMatches(source, anchors) {
  return source?.canSeed && anchors?.length >= 2 && anchors.includes('/'+source.total) &&
    anchors.some(value => value.length >= 3 && source.title.includes(value)) &&
    anchors.every(value => source.title.includes(value) || value === '/'+source.total);
}

function navigationSource(taskId, result) {
  if (!/^gui_[a-f0-9]{32}$/.test(taskId) || !result.window_title
      || result.file_panel || result.degraded_reason || result.image_contract_error
      || result.on_current_space === false || result.capture_privacy === 'withheld'
      || result.background_input?.observation?.frame_freshness === 'unknown'
      || (!result.native_navigation_only && result.screenshot_frame_valid !== true)) return;
  const rows = result.elements || [];
  if (rows.filter(r => r.role === 'AXWindow').length !== 1
      || rows.some(r => r.modal || modal.has(r.role) || modal.has(r.subrole))) return;
  const controls = rows.filter(r => navToken.test(r.element_token));
  if (controls.length !== result.native_navigation_count || controls.length < 2 || controls.length > 40) return;
  const role = controls[0].role;
  if (!['AXPage', 'AXRadioButton'].includes(role) || controls.some(r => r.role !== role || !r.label)
      || new Set(controls.map(r => r.label)).size !== controls.length) return;
  return { title: result.window_title, role, controls: controls.map(r => [r.element_token, r.label]) };
}

function navigationView({pid, window_id}, expected, window, fresh) {
  const {title, role, controls, token} = expected;
  const {caption, token: receipt} = fresh?.feedback || {};
  const rows = fresh?.elements;
  const index = controls.findIndex(([key]) => key === token);
  if (index < 0 || receipt !== token || !caption || fresh?.state !== 'observed'
      || !Array.isArray(rows) || fresh.complete_group !== true || rows.length !== controls.length
      || window.pid !== pid || window.window_id !== window_id || window.on_current_space === false
      || window.is_minimized || (window.title !== title && window.title !== caption)) return;
  const labels = new Set(controls.map(([, label]) => label));
  const old = new Set(controls.map(([key]) => key));
  const tokens = new Set();
  const page = role === 'AXPage';
  for (const r of rows) {
    if (!labels.delete(r.label) || r.role !== role || r.enabled === false || r.offscreen || r.hidden
        || !navToken.test(r.element_token) || old.has(r.element_token)
        || r.actions?.length !== 1 || r.actions[0] !== (page ? 'AXScrollToVisible' : 'AXPress')) return;
    tokens.add(r.element_token);
  }
  if (tokens.size !== rows.length) return;
  if (page) {
    if (pageNumber(caption, title, rows.length) !== index + 1
        || rows.some((row, i) => row.label !== controls[i][1])) return;
  } else {
    const selected = rows.filter(r => r.selected === true);
    if (caption !== title || selected.length !== 1 || selected[0].label !== controls[index][1]) return;
  }
  return {pid, window_id, window_title: title, window_bounds: window.bounds,
    on_current_space: window.on_current_space, native_navigation_only: true,
    native_navigation_count: rows.length, returned_element_count: rows.length + 1,
    elements: [...rows, {role:'AXWindow', label:caption}]};
}

module.exports = { navigationSource, navigationView, pageSource, pageNumber, pageMatches };
