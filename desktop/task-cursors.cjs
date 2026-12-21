// Cursor coordinates are display hints, never input. The renderer receives
// only a local slot, a host-selected tint and a fraction of an approved window.
const TINTS = ['#1261DB', '#AC37CE', '#008564', '#C14F00', '#CA275A', '#007C98', '#6643D0', '#856100'];
function inside(x, y) {
  return Number.isFinite(x) && Number.isFinite(y) && x >= 0 && y >= 0 && x < 1 && y < 1 ? { x, y } : null;
}

function nativePoint(operation, payload, observation, capture) {
  if (capture && Number.isFinite(payload.x) && Number.isFinite(payload.y)) {
    return inside(payload.x / capture.delivered_width, payload.y / capture.delivered_height);
  }
  const item = observation?.controls?.find(control => control.token === payload.element_id);
  const box = item?.screenshot_frame || item?.frame;
  if (box) {
    const area = item.screenshot_frame ? observation.image : observation.bounds;
    const w = box.w ?? box.width, h = box.h ?? box.height;
    if (w > 0 && h > 0 && area?.width > 0 && area.height > 0) {
      const tip = inside((box.x + w / 2 - area.x) / area.width, (box.y + h / 2 - area.y) / area.height);
      if (tip) return tip;
    }
  }
  // A window scroll has no click point. Mark its scroll edge, not a control.
  if (operation === 'scroll' || item?.role === 'AXPage') return { x: 0.96, y: 0.5, scroll: true };
  return null;
}

class TaskCursors {
  constructor(draw = null) {
    this.draw = draw;
    this.slots = new Map();
  }

  reserve(key) {
    let slot = this.slots.get(key);
    if (!slot) {
      const used = new Set([...this.slots.values()].map(s => s.number));
      let number = 1;
      while (used.has(number)) number++;
      if (number > 32) return;
      slot = { number, color: TINTS[(number - 1) % TINTS.length] };
      this.slots.set(key, slot);
    }
    return slot;
  }

  move(key, target, point) {
    if (!point || !inside(point.x, point.y)) return this.hide(key);
    const slot = this.reserve(key);
    if (!slot) return;
    clearTimeout(slot.timer);
    slot.target = target;
    slot.point = point;
    slot.timer = setTimeout(() => this.hide(key), 1600);
    slot.timer.unref();
    try {
      if (target) this.draw?.(slot.number, target.pid, target.windowId, point.x, point.y, parseInt(slot.color.slice(1), 16));
      else this.draw?.(slot.number);
    } catch { /* A missing or unavailable overlay must not replay a gesture. */ }
  }

  visible(pid, windowId) {
    const rows = [];
    for (const { number, color, target, point } of this.slots.values()) {
      if (point && target?.pid === pid && target.windowId === windowId) rows.push({ number, color, ...point });
    }
    return rows;
  }

  hide(key) {
    const slot = this.slots.get(key);
    if (!slot?.point) return;
    clearTimeout(slot.timer);
    slot.point = slot.target = null;
    try { this.draw?.(slot.number); } catch { /* Already closed. */ }
  }

  remove(key) {
    this.hide(key);
    this.slots.delete(key);
  }
}

module.exports = { TaskCursors, nativePoint };
