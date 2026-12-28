const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const { taskReceipts } = require('../task-receipts.cjs');

const hash = n => n.repeat(64);
const key = 'tcode.tasks.v1.' + hash('a') + '.cursors';
const local = 'tcode-desktop-notifications-v1:' + hash('c');
const saved = 'tcode.tasks.v1.' + hash('d') + '.saved';
const rows = n => JSON.stringify({ version: 1, rows: [[hash('b'), n, true]] });
async function temp(t) {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), 'desktop-cache-'));
  t.after(() => fs.rm(directory, { recursive: true, force: true }));
  return directory;
}

test('a port change reopens markers without exporting task details or another profile', async t => {
  const directory = await temp(t);
  const a = taskReceipts(directory, 'instance1');
  assert.deepEqual(await a.read(), {});
  assert.deepEqual(await fs.readdir(directory), []);
  await Promise.all([a.update(key, rows(1)), a.update(key, rows(2)), a.update(local, JSON.stringify([hash('d')])),
    a.update(saved, JSON.stringify({[hash('e')]:[0,2]})), a.update('tcode.settings.notify','0')]);
  assert.deepEqual(await taskReceipts(directory, 'instance2').read(), {});
  const again = taskReceipts(directory, 'instance1');
  assert.deepEqual(await again.read(), { [key]: rows(2), [local]: JSON.stringify([hash('d')]),
    [saved]: JSON.stringify({[hash('e')]:[0,2]}), 'tcode.settings.notify':'0' });
  await again.update(key,null);
  assert.equal((await taskReceipts(directory, 'instance1').read())[key],undefined);
  const files = await fs.readdir(directory);
  assert.equal(files.length,1);
  if (process.platform !== 'win32') assert.equal((await fs.stat(path.join(directory,files[0]))).mode & 0o777,0o600);
});

test('malformed rows, sensitive names and paths cannot enter the portable record', async t => {
  const directory = await temp(t);
  const a = taskReceipts(directory, 'instance');
  for (const [k,v] of [['../path','{}'],['tcode.settings.notify','2'],[key, rows(0)],
    [key,rows(1).replace(hash('b'),'job-id')],[key,rows(2).replace('true','"token"')],
    [local,'["raw job id"]'],[saved,'{"name":[1]}'],[saved,JSON.stringify({[hash('a')]:[-1]})]]) {
    await assert.rejects(async () => a.update(k,v));
  }
  assert.deepEqual(await a.read(), {});
  assert.deepEqual(await fs.readdir(directory), []);
  await a.update(key,JSON.stringify({ ...JSON.parse(rows(3)), body:'secret' }));
  assert.deepEqual(await a.read(), {[key]: rows(3)});
  const file = path.join(directory,(await fs.readdir(directory))[0]);
  await fs.writeFile(file,'bad');
  assert.deepEqual(await taskReceipts(directory,'instance').read(), {});
});
