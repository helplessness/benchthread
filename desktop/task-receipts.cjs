// The desktop origin can change port. Keep only opaque progress and preferences
// in this profile. The authoritative jobs and download grants stay at the source.
const { createHash, randomUUID } = require('node:crypto');
const fs = require('node:fs/promises');
const path = require('node:path');

const limit = 4 * 1024 * 1024;
const digest = value => typeof value === 'string' && /^[0-9a-f]{64}$/.test(value);
function normalize(key, value) {
  if (typeof key !== 'string' || typeof value !== 'string' || value.length > limit) throw Error('Invalid marker');
  if (/^tcode\.settings\.(?:notify|inAppNotify)$/.test(key) && /^(?:0|1)$/.test(value)) return value;
  const rows = JSON.parse(value);
  if (/^tcode-desktop-notifications-v1:[a-f0-9]{64}$/.test(key) &&
      Array.isArray(rows) && rows.length <= 1000 && rows.every(digest)) return JSON.stringify(rows);
  const slot = /^tcode\.tasks\.v1\.[a-f0-9]{64}\.(cursors|saved)$/.exec(key)?.[1];
  if (slot && rows && typeof rows === 'object' && !Array.isArray(rows)) {
    if (slot === 'cursors' && rows.version === 1 && Array.isArray(rows.rows) &&
        rows.rows.every(r => Array.isArray(r) && r.length === 3 && digest(r[0]) &&
          Number.isSafeInteger(r[1]) && r[1] >= 1 && typeof r[2] === 'boolean'))
      return JSON.stringify({ version: 1, rows: rows.rows });
    if (slot === 'saved' && Object.keys(rows).length <= 1000 && Object.entries(rows).every(([id, indices]) =>
      digest(id) && Array.isArray(indices) && indices.every(n => Number.isSafeInteger(n) && n >= 0 && n < 100000)))
      return JSON.stringify(rows);
  }
  throw Error('Invalid task progress');
}

function taskReceipts(directory, instance) {
  const name = createHash('sha256').update(instance).digest('hex');
  const file = path.join(directory, 'task-receipts-v1-' + name + '.json');
  const values = Object.create(null);
  let queue = (async () => {
    const stat = await fs.lstat(file);
    if (!stat.isFile() || stat.size > limit) return;
    const data = JSON.parse(await fs.readFile(file, 'utf8'));
    for (const [key, value] of Object.entries(data)) {
      try { values[key] = normalize(key, value); } catch { /* Ignore unrelated or corrupt entries. */ }
    }
  })().catch(() => {}); // First run or no usable cache.
  return {
    async read() { await queue; return { ...values }; },
    flush: () => queue,
    update(key, raw) {
      if (typeof key !== 'string' || key.length > 128) throw Error('Invalid task key');
      const value = raw === null ? undefined : normalize(key, raw);
      const change = queue.then(async () => {
        if (values[key] === value) return;
        const data = JSON.stringify({ ...values, [key]: value });
        if (Buffer.byteLength(data) > limit) throw Error('Task progress cache full');
        const temp = file + '.' + randomUUID();
        try {
          await fs.writeFile(temp, data, { flag: 'wx', mode: 0o600 });
          await fs.rename(temp, file);
        } finally { await fs.unlink(temp).catch(() => {}); }
        if (value === undefined) delete values[key];
        else values[key] = value;
      });
      queue = change.catch(() => {});
      return change;
    },
  };
}

module.exports = { taskReceipts };
