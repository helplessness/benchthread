'use strict';

// IPC contract: false is intentional suppression. A failed delivery must reject
// so the existing local and site cursors can retry the same completion.
function createTaskNotifications(Notification) {
  const delivered = new Set();
  const active = new Map();

  function show(value, open, requireShow = false) {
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
        finish(requireShow ? 'unknown' : 'failed');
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
          if (state === 'unknown') reject(Object.assign(new Error('系统未确认显示'), { code: 'NOT_CONFIRMED' }));
          else if (state === 'failed') reject(new Error('系统通知未送达'));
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
      finish(requireShow ? 'unknown' : 'shown');
      active.delete(id);
    });
    notice.once('failed', () => finish('failed'));
    try { notice.show(); } catch { finish('failed'); }
    return delivery;
  }

  async function research(value, open) {
    if (!value || !/^research:sha256:[a-f0-9]{64}$/.test(value.id) ||
        !['instant', 'digest'].includes(value.purpose)) return 'failed';
    if (!Notification.isSupported()) return 'unsupported';
    try {
      const digest = value.purpose === 'digest';
      const shown = await show({
        id: value.id, title: digest ? '科研简报' : '科研动态',
        body: digest ? '有新的研究进展，请回到 BenchThread 查看简报。' : '有一项重要变化，请回到 BenchThread 查看。',
      }, open, true);
      return shown ? 'displayed' : 'suppressed';
    } catch (error) {
      return error.code === 'NOT_CONFIRMED' ? 'unknown' : 'failed';
    }
  }
  return { show, research, dismiss: id => active.get(id)?.dismiss() };
}

function registerResearchNotifications(ipcMain, notifications, validate, onClick, suppressed = false, options = {}) {
  const permission = async request => {
    if (!options.readAccess) return 'system';
    try {
      const result = JSON.parse(await options.readAccess(request));
      return ['allowed', 'denied', 'quiet', 'not_determined'].includes(result?.state) ? result.state : 'unknown';
    } catch { return 'unknown'; }
  };
  ipcMain.handle('desktop:research-notification-access', async (event, request) => {
    validate(event);
    // An implicit read must never turn into a prompt. Background tests, hidden
    // windows and subframes cannot request system authorization.
    const explicit = request === true && !suppressed && !!options.canRequest?.();
    return permission(explicit);
  });
  ipcMain.handle('desktop:research-notice', async (event, value) => {
    validate(event);
    if (suppressed) return 'suppressed';
    const state = await permission(false);
    // A missing/failed macOS bridge must never fall through to an OS
    // permission prompt. Other platforms use their normal system controls.
    if (state !== 'allowed' && state !== 'system') return 'suppressed';
    validate(event);
    const sender = event.sender;
    return notifications.research(value, () => {
      if (sender.isDestroyed()) return;
      onClick(sender, value.id);
    });
  });
}

module.exports = { createTaskNotifications, registerResearchNotifications };
