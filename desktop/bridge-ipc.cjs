// Local brokers require private socket directories and independent action authentication.
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');

function privateDirectory(dir) {
  const info = fs.lstatSync(dir);
  if (!info.isDirectory() || info.uid !== process.getuid() || (info.mode & 0o777) !== 0o700) {
    throw new Error('unsafe local bridge directory');
  }
  return [info.dev, info.ino].join('-');
}

function shortDirectory() {
  if (!process.getuid) throw new Error('local IPC unavailable');
  let parent = fs.realpathSync(os.tmpdir());
  if (Buffer.byteLength(parent) + 26 >= 104) parent = fs.realpathSync('/tmp');
  const st = fs.statSync(parent);
  if (![0, process.getuid()].includes(st.uid) || ((st.mode & 0o022) && !(st.mode & 0o1000))) {
    throw new Error('unsafe temporary directory');
  }
  const root = fs.mkdtempSync(path.join(parent, 'tc-'));
  return {root, identity: privateDirectory(root)};
}

function retireDirectory(lease) {
  if (!lease) return;
  try {
    if (privateDirectory(lease.root) === lease.identity) fs.rmdirSync(lease.root);
  } catch { /* Never recursively remove replaced or non-empty directories. */ }
}

function checkSocket(name) {
  const directory = privateDirectory(path.dirname(name));
  const info = fs.lstatSync(name);
  if (!info.isSocket() || info.nlink !== 1 || info.uid !== process.getuid()
      || (info.mode & 0o777) !== 0o600) throw new Error('unsafe local bridge socket');
  return [directory, info.dev, info.ino].join('-');
}

function stillOwned(name, expected) {
  try { return checkSocket(name) === expected; } catch { return false; }
}

// Node unlinks its original bind name on close, even if it was replaced.
// Bind in a one-use private subdirectory, publish without clobbering and
// retire that internal name immediately. Only the verified public inode is
// eligible for removal. No fallback to a public or unauthenticated address.
async function listen(server, name) {
  if (Buffer.byteLength(name) >= 104) throw new Error('local IPC path too long');
  const dir = path.dirname(name);
  const parent = privateDirectory(dir);
  const stage = fs.mkdtempSync(path.join(dir, 't'));
  const source = path.join(stage, 's');
  const lease = {root:stage, identity:privateDirectory(stage)};
  server.maxConnections = 32;
  let identity;
  try {
    if (Buffer.byteLength(source) >= 104) throw new Error('local IPC path too long');
    await new Promise((resolve, reject) => {
      server.once('error', reject);
      server.listen(source, resolve);
    });
    const info = fs.lstatSync(source);
    if (parent !== privateDirectory(dir) || privateDirectory(stage) !== lease.identity
        || !info.isSocket() || info.uid !== process.getuid() || info.nlink !== 1)
      throw new Error('invalid local bridge socket');
    fs.chmodSync(source, 0o600);
    identity = [parent, info.dev, info.ino].join('-');
    fs.linkSync(source, name); // EEXIST is terminal. Never unlink an unknown endpoint.
    fs.unlinkSync(source);
    if (!stillOwned(name, identity)) throw new Error('local IPC publication failed');
    return identity;
  } catch (error) {
    if (server.listening) server.close();
    retireSocket(name, identity);
    throw error;
  } finally {
    retireDirectory(lease);
  }
}

function retireSocket(name, identity) {
  if (identity && stillOwned(name, identity)) fs.unlinkSync(name);
}

module.exports = { privateDirectory, shortDirectory, retireDirectory, stillOwned, listen, retireSocket };
