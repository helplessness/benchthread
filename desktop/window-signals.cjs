// Host-only signals. The native side owns one tiny luma grid per window.
// A signal can wake a read or invalidate a plan. It never authorizes input,
// supplies pixels to a model or attests that an action actually succeeded.
const now = () => performance.now();
const maxWindows = 8;
const quietMs = 90; // Slightly longer than one native frame at 12 fps.
const rectOK = r => Array.isArray(r) && r.length === 4 && r.every(v => Number.isFinite(v) && v >= 0 && v <= 1)
  && r[0] < r[2] && r[1] < r[3];
const contains = (outer,r) => outer && r && r[0] >= outer[0] && r[1] >= outer[1] && r[2] <= outer[2] && r[3] <= outer[3];
const overlaps = (a,b) => a[0] < b[2] && a[2] > b[0] && a[1] < b[3] && a[3] > b[1];

// Suppress only small regions that moved at least twice BEFORE the fence.
// Learned regions are per mark, not shared across owners or updated by input.
function movingRegions(history, at, hostMs) {
  const recent = history.filter(e => e.rect && at-e.at <= 1250 && (hostMs === undefined || hostMs-e.stamp <= 1250));
  return recent.filter(({rect:r},i) => (r[2]-r[0])*(r[3]-r[1]) <= 0.2 &&
    recent.some((e,j) => i !== j && contains(r,e.rect) &&
      (e.rect[2]-e.rect[0])*(e.rect[3]-e.rect[1]) >= 0.5*(r[2]-r[0])*(r[3]-r[1])))
    .map(e=>e.rect).slice(-8);
}

// Accumulate the effect per observation, rather than replaying the last N
// frames. An animation can outlive both the ring and the model response.
function noteMotion(mark, change) {
  if (!mark || change.seq <= mark.seq || (mark.hostMs !== undefined && !(change.stamp > mark.hostMs))) return;
  const r = change.rect;
  const protectedArea = r && mark.protect.some(p => overlaps(p,r));
  // The next exact control may not be known until the planner returns.
  // Preserve bounded geometry even for ignored motion to recheck at dispatch.
  if (r && !mark.damage.some(p => contains(p,r))) {
    if (mark.damage.length < 20) mark.damage.push(r);
    else mark.overflow = true;
  }
  if (!protectedArea && r && mark.moving.some(p => contains(p,r))) return;
  mark.last = change.at;
  mark.motion = true;
  if (protectedArea || (change.pixels >= 320 && !change.repeating)) mark.changed = true;
}

class WindowSignals {
  constructor(native) {
    this.native = native;
    this.feeds = new Map();
    this.timer = null;
  }

  bind({task, ref, app, windowId, valid, expiry, busy = []}) {
    if (!this.native || !Number.isSafeInteger(app.pid) || !Number.isSafeInteger(windowId)
        || !Number.isFinite(expiry) || expiry <= Date.now()
        || !/^mac:\d+:\d+$/.test(app.process_start_identity) || !valid()) return;
    const key = JSON.stringify([app.pid, app.process_start_identity, windowId]);
    let feed = this.feeds.get(key);
    if (feed) this.poll(feed);
    feed = this.feeds.get(key);
    if (!feed) {
      if (this.feeds.size >= maxWindows) return;
      let handle;
      try { handle = this.native(app.pid, windowId, Math.min(2000, expiry - Date.now())); }
      catch { return; }
      if (!Number.isSafeInteger(handle) || handle < 1) return;
      feed = { key, handle, owners: new Set(), waiters: new Set(), seq: 0, layout: 0,
        frames: 0, changes: 0, ax: 0, video: false, history: [], frameMs:0 };
      this.feeds.set(key, feed);
      if (!this.timer) {
        this.timer = setInterval(() => {
          for (const item of this.feeds.values()) this.poll(item);
        }, 50);
        this.timer.unref();
      }
    }
    const previous = [...feed.owners].find(o => o.task === task && o.ref === ref);
    const owner = {task, ref, feed, expiry, valid, busy:busy.filter(rectOK).slice(0,8)};
    feed.owners.add(owner);
    if (previous) this.remove(previous);
    if (!feed.started) {
      feed.started = true;
      this.poll(feed);
      if (!feed.handle) return;
    }
    owner.observation = this.mark(owner);
    return owner.observation;
  }

  mark(owner, target) {
    const {feed} = owner;
    const at = now();
    owner.pending = {owner, seq:feed.seq, ax:feed.ax, layout:feed.layout, at, last:at, hostMs:feed.hostMs,
      moving:movingRegions(feed.history,at,feed.hostMs), protect:rectOK(target) ? [...owner.busy,target] : owner.busy,
      damage:[]};
    return owner.pending;
  }

  poll(feed) {
    if (!feed.handle) return;
    let ttl = 0;
    for (const owner of feed.owners) {
      try {
        const remaining = owner.expiry - Date.now();
        if (remaining > 0 && owner.valid()) { ttl = Math.max(ttl, remaining); continue; }
      } catch { /* A failed identity check ends this subscription. */ }
      this.remove(owner);
    }
    if (!feed.handle) return;
    let row;
    try { row = JSON.parse(this.native(feed.handle, Math.min(2000, ttl))); } catch { /* disconnected */ }
    if (!row || !Number.isSafeInteger(row.frames) || !Number.isSafeInteger(row.changes)
        || row.frames < feed.frames || row.changes < feed.changes ||
        (feed.hostMs !== undefined && row.hostMs === undefined) ||
        (row.hostMs !== undefined && (!Number.isFinite(row.hostMs) || row.hostMs < (feed.hostMs || 0) ||
          !Number.isFinite(row.frameMs) || row.frameMs < feed.frameMs || row.frameMs > row.hostMs ||
          !Number.isFinite(row.changeMs) || row.changeMs < 0 || row.changeMs > row.frameMs))) {
      for (const owner of feed.owners) this.remove(owner);
      return;
    }
    const motion = row.changes > feed.changes;
    feed.frames = row.frames;
    feed.changes = row.changes;
    feed.video = row.video === true;
    feed.hostMs = row.hostMs;
    feed.frameMs = row.frameMs || 0;
    if (motion || row.ax || row.structural) {
      const at = now();
      feed.seq++;
      if (row.ax || row.structural) { feed.ax++; feed.axAt = at; }
      if (row.structural) { feed.layout++; feed.history.length = 0; }
      if (motion) {
        const rect = rectOK(row.rect) ? row.rect : null;
        const prev = feed.history.at(-1);
        const change = {seq:feed.seq, at, stamp:row.changeMs, rect, pixels:row.pixels,
          repeating:!!prev && at-prev.at < 500 && !!contains(prev.rect,rect)};
        for (const owner of feed.owners) {
          noteMotion(owner.observation,change);
          if (owner.pending !== owner.observation) noteMotion(owner.pending,change);
        }
        feed.history.push(change);
        if (feed.history.length > 20) feed.history.shift();
      }
    }
    for (const wake of feed.waiters) wake();
  }

  state(mark, fresh = true, target) {
    const {owner} = mark;
    const {feed} = owner;
    if (fresh) this.poll(feed);
    if (!feed.owners.has(owner) || (mark !== owner.observation && mark !== owner.pending)) return {value:'revoked'};
    const last = feed.ax !== mark.ax ? Math.max(feed.axAt,mark.last) : mark.last;
    if (feed.layout !== mark.layout) return {value:'layout',last};
    if (feed.ax !== mark.ax || mark.changed || (rectOK(target) &&
        (mark.overflow || mark.damage.some(r => overlaps(r,target))))) return {value:'changed',last};
    return {value:mark.motion ? 'motion' : 'idle',last};
  }

  status(mark, fresh = true, target) {
    return this.state(mark, fresh, target).value;
  }

  // Bound every wait, including silent surfaces and continuous animation.
  wait(mark, ms, mode, signal) {
    const {feed} = mark.owner;
    if (feed.waiters.size >= 12) return Promise.resolve('unavailable');
    return new Promise(resolve => {
      let timer, firstMotion, finished = false;
      const cancel = () => finish('revoked');
      const finish = value => {
        if (finished) return;
        finished = true;
        clearTimeout(timer);
        signal?.removeEventListener('abort', cancel);
        feed.waiters.delete(check);
        resolve(value);
      };
      const check = () => {
        const {value:state,last} = this.state(mark, false);
        if (state === 'revoked') return finish(state);
        if (mode === 'plan' && (state === 'changed' || state === 'layout')) return finish(state);
        if (mode !== 'plan' && state !== 'idle') {
          firstMotion ??= now();
          if (now() - last >= quietMs || (mode === 'condition' && now() - firstMotion >= 350)) finish(state);
        } else if (mode === 'settle' && feed.video && feed.frameMs > mark.hostMs &&
                   !mark.owner.busy.length && now() - mark.at >= quietMs) {
          // A fresh but unchanged frame permits a read only. It does not
          // satisfy a wait condition, invalidate a plan or verify delivery.
          finish('fresh');
        }
      };
      if (signal?.aborted) return cancel();
      signal?.addEventListener('abort', cancel, {once:true});
      timer = setTimeout(() => {
        this.poll(feed);
        const latest = this.status(mark, false);
        finish(latest === 'idle' ? 'timeout' : latest);
      }, Math.max(0, ms));
      feed.waiters.add(check);
      this.poll(feed);
      check();
    });
  }

  beforeInput(task, ref, target, onPolled) {
    for (const feed of this.feeds.values()) {
      const owner = [...feed.owners].find(o => o.task === task && o.ref === ref);
      if (!owner) continue;
      this.poll(feed);
      if (!feed.owners.has(owner)) return;
      const mark = this.mark(owner,target);
      // The same synchronous dispatch may check this specific observation
      // against the just-polled feed. A missing or replaced owner never hits.
      onPolled?.(owner.observation);
      return () => this.wait(mark, 280 - (now() - mark.at), 'settle');
    }
  }

  remove(owner) {
    const {feed} = owner;
    feed.owners.delete(owner);
    owner.valid = owner.observation = owner.pending = null;
    if (!feed.owners.size && feed.handle) {
      this.feeds.delete(feed.key);
      try { this.native(feed.handle); } catch { /* the native lease also expires */ }
      feed.handle = 0;
      if (!this.feeds.size) { clearInterval(this.timer); this.timer = null; }
    }
    for (const wake of feed.waiters) wake();
  }

  release(task, ref) {
    for (const feed of this.feeds.values()) {
      for (const owner of feed.owners) {
        if (task === undefined || (owner.task === task && (!ref || ref === owner.ref))) this.remove(owner);
      }
    }
  }
}

module.exports = { WindowSignals };
