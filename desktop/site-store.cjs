const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const { privateFile, canonical, expect, SiteError } = require('./site-transport.cjs');
const token = value => typeof value === 'string' && /^[A-Za-z0-9_-]{43}$/.test(value);
const digest = value => crypto.createHash('sha256').update(value).digest('base64url');

const id = () => crypto.randomBytes(16).toString('hex');
const isId = value => typeof value === 'string' && /^[a-f0-9]{32}$/.test(value);
const label = (value, max = 80) => {
  expect(typeof value === 'string' && value.length <= max && !/[\p{C}]/u.test(value));
  return value.trim();
};
function principal(user) {
  const userId = label(user?.user_id, 128), tenant = label(user?.tenant_id, 128);
  expect(userId && tenant);
  return { userId, tenant, email: label(user.email, 254), role: label(user.role) };
}
function same(a, b) {
  return !!a && !!b && a.userId === b.userId && a.tenant === b.tenant;
}
function atomic(file, contents) {
  const tmp = file + '.' + id() + '.tmp';
  try {
    fs.writeFileSync(tmp, contents, { mode: 0o600, flag: 'wx', flush: true });
    fs.renameSync(tmp, file);
    const fd = fs.openSync(path.dirname(file), 'r');
    try { fs.fsyncSync(fd); } finally { fs.closeSync(fd); }
  } finally { fs.rmSync(tmp, { force: true }); }
}

// Like a private browser profile, persistence trusts the current OS user.
// Never store a password or use the model/keychain credential backend.
function sessionKey(root, profile) {
  const file = path.join(root, 'site-session.' + profile + '.key');
  function key(create) {
    expect(isId(profile));
    let bytes = privateFile(file, 32);
    if (!bytes && create) {
      bytes = crypto.randomBytes(32);
      fs.writeFileSync(file, bytes, { mode: 0o600, flag: 'wx', flush: true });
    }
    expect(bytes?.length === 32, '请重新登录本站');
    return bytes;
  }
  return {
    isEncryptionAvailable() {
      if (process.platform === 'win32') return false;
      const info = fs.lstatSync(root);
      return info.isDirectory() && info.uid === process.getuid() && !(info.mode & 0o022);
    },
    encryptString(value) {
      const iv = crypto.randomBytes(12);
      const enc = crypto.createCipheriv('aes-256-gcm', key(true), iv);
      const body = Buffer.concat([enc.update(value, 'utf8'), enc.final()]);
      return Buffer.concat([iv, enc.getAuthTag(), body]);
    },
    decryptString(raw) {
      const dec = crypto.createDecipheriv('aes-256-gcm', key(false), raw.subarray(0, 12));
      dec.setAuthTag(raw.subarray(12, 28));
      return Buffer.concat([dec.update(raw.subarray(28)), dec.final()]).toString('utf8');
    },
  };
}

function store(root, profile, secure = sessionKey(root, profile)) {
  expect(isId(profile), '尚未确认本机身份');
  const file = path.join(root, 'site-accounts.' + profile + '.json');
  function available() {
    try {
      return secure.isEncryptionAvailable() && secure.getSelectedStorageBackend?.() !== 'basic_text';
    } catch { return false; }
  }
  function binding(row) {
    return [profile, row.id, row.origin, row.instance, row.subject.userId, row.subject.tenant, row.device];
  }
  function seal(row, result) {
    expect(available(), '本机登录存储不可用');
    return secure.encryptString(JSON.stringify({
      binding: binding(row), refresh: result.refresh_token, generation: result.generation,
      ...(result.workspace_session === 'web' ? { access: result.access_token, expires: result.expires_at } : {}),
    })).toString('base64');
  }
  function open(row) {
    expect(available(), '本机登录存储不可用');
    const value = JSON.parse(secure.decryptString(Buffer.from(row.sealed, 'base64')));
    expect(JSON.stringify(value.binding) === JSON.stringify(binding(row)) && token(value.refresh) &&
      (!value.access || (token(value.access) && Number.isFinite(value.expires))) &&
      Number.isSafeInteger(value.generation) && value.generation > 0, '请重新登录本站');
    return value;
  }
  function save(rows) {
    const records = rows.map(({ id, origin, instance, name, alias, registration, subject, device,
      warning, sealed, review }) => ({
      id, origin, issuer: origin, instance, name, alias, registration, subject, device,
      warning, sealed, review,
    }));
    const bytes = Buffer.from(JSON.stringify({ version: 1, records }));
    expect(bytes.length < 512 * 1024, '站点列表过大');
    atomic(file, bytes);
  }
  function load() {
    try {
      const raw = privateFile(file);
      if (!raw) return [];
      const data = JSON.parse(raw);
      expect(data.version === 1 && Array.isArray(data.records) && data.records.length <= 64);
      const keys = new Set();
      return data.records.map(record => {
        const { id, instance, registration, device, sealed, subject, warning, review } = record;
        const origin = canonical(record.origin);
        expect(isId(id) && isId(instance) && record.issuer === origin && record.origin === origin &&
          ['invite', 'admin'].includes(registration) && (!device || isId(device)));
        for (const key of [id, instance, new URL(origin).hostname]) {
          expect(!keys.has(key));
          keys.add(key);
        }
        const user = subject ? principal({ user_id: subject.userId, tenant_id: subject.tenant,
          role: subject.role, email: subject.email }) : undefined;
        expect(!sealed || (user && device && typeof sealed === 'string' && !review));
        return { id, origin, instance, name: label(record.name), alias: label(record.alias), registration,
          subject: user, device, sealed, warning: !!warning, review: !!review };
      });
    } catch {
      throw new SiteError('无法核对本机站点列表，请检查凭据文件和权限。已保留原文件');
    }
  }
  return { load, save, seal, open, available };
}

module.exports = { atomic, token, digest, id, isId, label, principal, same, store, sessionKey };
