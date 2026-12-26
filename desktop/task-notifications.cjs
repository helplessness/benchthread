'use strict';

// IPC contract: false is intentional suppression. A failed delivery must reject
// so the existing local and site cursors can retry the same completion.
function createTaskNotifications(Notification) {
  const delivered = new Set();
  const active = new Map();

  function show(value, open) {
    if (!value || typeof value.id !== 'string' || value.id.length > 256 ||
        typeof value.title !== 'string' || typeof value.body !== 'string') throw new Error('无效通知');
    const { id } = value;
    if (delivered.has(id)) return false;
    if (active.has(id)) return active.get(id).delivery;
    // The renderer can still show an in-app reminder on platforms without
    // native notifications. Suppressing it would acknowledge an unseen item.
    if (!Notification.isSupported()) return Promise.reject(new Error('系统通知未送达'));

    const notice = new Notification({ title: value.title.slice(0, 100), body: value.body.slice(0, 300) });
    const close = () => { try { notice.close(); } catch { /* already disposed */ } };
    let cancelled = false;
    let finish;
    const delivery = new Promise((resolve, reject) => {
      // Do not block future reads forever if a platform never acknowledges show.
      const timer = setTimeout(() => {
        finish('failed');
        close();
      }, 12000);
      let settled = false;
      finish = state => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        if (state === 'shown') {
          delivered.add(id);
          if (delivered.size > 1000) {
            const oldest = delivered.values().next().value;
            delivered.delete(oldest);
            active.get(oldest)?.dismiss();
          }
          resolve(true);
        } else {
          cancelled = true;
          active.delete(id);
          if (state === 'failed') reject(new Error('系统通知未送达'));
          else resolve(false);
        }
      };
    });
    const entry = {
      delivery,
      dismiss() {
        cancelled = true;
        finish('dismissed');
        active.delete(id);
        close();
      },
    };
    active.set(id, entry);
    notice.once('show', () => finish('shown'));
    notice.once('click', () => {
      if (cancelled) return;
      finish('shown');
      open();
    });
    notice.once('close', () => {
      // A user dismissal must not cause another banner. Some platforms can
      // still send click from their notification centre after this event.
      if (active.get(id) !== entry) return;
      finish('shown');
      active.delete(id);
    });
    notice.once('failed', () => finish('failed'));
    try { notice.show(); } catch { finish('failed'); }
    return delivery;
  }

  return { show, dismiss: id => active.get(id)?.dismiss() };
}

module.exports = { createTaskNotifications };
