const test = require('node:test');
const assert = require('node:assert/strict');
const { createRecoveryController } = require('../recovery.cjs');

test('healthy resume does not restart the backend', async () => {
  let restarts = 0;
  const controller = createRecoveryController({
    healthCheck: async () => true,
    restart: async () => { restarts += 1; },
  });
  assert.equal(await controller.recover('system-resume'), 'healthy');
  assert.equal(restarts, 0);
});

test('healthy renderer recovery awaits the renderer reload', async () => {
  let finishReload;
  const reloading = new Promise(resolve => { finishReload = resolve; });
  const controller = createRecoveryController({
    healthCheck: async () => true,
    restart: async () => assert.fail('a healthy renderer recovery must not restart the backend'),
    onHealthy: reason => {
      assert.equal(reason, 'renderer-exit');
      return reloading;
    },
  });
  let finished = false;
  const recovery = controller.recover('renderer-exit').then(result => { finished = true; return result; });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(finished, false);
  finishReload();
  assert.equal(await recovery, 'healthy');
});

test('failed renderer reload retries without restarting a healthy backend', async () => {
  let retries = 0;
  let reloads = 0;
  const controller = createRecoveryController({
    healthCheck: async () => true,
    restart: async () => assert.fail('renderer failure must not restart a healthy backend'),
    onHealthy: async reason => {
      assert.equal(reason, 'renderer-exit');
      if (++reloads === 1) throw new Error('load interrupted');
    },
    setTimer: () => { retries += 1; return 1; },
    clearTimer: () => {},
  });
  await assert.rejects(controller.recover('renderer-exit'), /load interrupted/);
  assert.equal(retries, 1);
  assert.equal(await controller.recover('system-resume'), 'healthy');
  assert.equal(reloads, 2);
});

test('renderer exit survives an in-flight system resume check', async () => {
  let resolveHealth;
  const health = new Promise(resolve => { resolveHealth = resolve; });
  const reasons = [];
  const controller = createRecoveryController({
    healthCheck: () => health,
    restart: async () => assert.fail('a healthy backend must stay running'),
    onHealthy: reason => reasons.push(reason),
    setTimer: () => assert.fail('the in-flight health check should consume the renderer signal'),
    clearTimer: () => {},
  });
  const resume = controller.recover('system-resume');
  controller.schedule('renderer-exit');
  resolveHealth(true);
  assert.equal(await resume, 'healthy');
  assert.deepEqual(reasons, ['renderer-exit']);
  controller.cancel();
});

test('unhealthy renderer recovery restarts once without a second reload', async () => {
  let restarts = 0;
  let reloads = 0;
  const controller = createRecoveryController({
    healthCheck: async () => false,
    restart: async () => { restarts += 1; },
    onHealthy: () => { reloads += 1; },
  });
  const [first, second] = await Promise.all([
    controller.recover('renderer-exit'),
    controller.recover('renderer-exit'),
  ]);
  assert.equal(first, 'restarted');
  assert.equal(second, 'restarted');
  assert.equal(restarts, 1);
  assert.equal(reloads, 0);
});
