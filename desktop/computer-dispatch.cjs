// A grant authorizes one operation, never a lane. Keys come from the resolved
// target. Keyboard/pasteboard, foreground, menu and unbound work run alone.
const POINTER = new Set(['scroll', 'click_at', 'double_click']);
function inputRequest(operation, payload, owner) {
  const { app, window } = payload;
  const pid = Number(app?.pid);
  const windowId = Number(window?.window_id ?? window?.handle);
  const bound = Number.isSafeInteger(pid) && pid > 0 && app.process_start_identity
    && Number.isSafeInteger(windowId) && windowId > 0 && payload.delivery_mode === 'background';
  const pointer = bound && POINTER.has(operation) && !payload.element_id;
  return {
    pid: bound && (pointer || operation === 'click_element' || operation === 'scroll'
      || operation === 'double_click') ? pid : null,
    pointer: Boolean(pointer), task: String(payload.task_id || ''), owner: String(owner?.id || ''),
  };
}

// Only unindexed pointer work may overlap preflight on one process. Its
// gestures take turns in arrival order, including every down/move/up and the
// driver receipt. A task's budget, feedback and recovery stay single-writer.
function conflicts(a, b) {
  return a.pid === null || b.pid === null || a.task === b.task
    || (a.pid === b.pid && !(a.pointer && b.pointer));
}

class ComputerDispatch {
  constructor() {
    this.waiting = [];
    this.running = new Set();
  }

  acquire(request) {
    return new Promise(resolve => {
      this.waiting.push({ ...request, resolve });
      this.pump();
    });
  }

  cancel(matches, reason) {
    this.waiting = this.waiting.filter(item => {
      if (!matches(item)) return true;
      item.resolve({ cancelled: reason });
      return false;
    });
    for (const item of this.running) {
      if (!matches(item)) continue;
      item.cancelled = reason;
      item.wake();
    }
    this.pump();
  }

  pump() {
    const earlier = [];
    const active = [...this.running];
    for (const item of this.waiting) {
      // A queued exclusive request is a barrier. Independent processes can
      // pass a blocked app, but later work must not starve a conflicting job.
      if (active.length >= 4 || active.some(other => conflicts(item, other))
          || earlier.some(other => conflicts(item, other))) {
        earlier.push(item);
        continue;
      }
      item.turn = new Promise(wake => { item.wake = wake; });
      item.release = () => {
        if (!this.running.delete(item)) return;
        this.pump();
      };
      this.running.add(item);
      active.push(item);
      item.resolve(item);
    }
    this.waiting = earlier;
    const reserved = new Set();
    for (const item of this.running) {
      if (!reserved.has(item.pid)) item.wake();
      reserved.add(item.pid);
    }
  }
}

module.exports = { ComputerDispatch, inputRequest };
