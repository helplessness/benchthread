// Dedicated inherited socket, duplex bounded JSON lines. The backend receives
// public model metadata and inference events, never a device/refresh token.
function connect(pipe, getRelay) {
  const pending = new Map();
  let rest = '';
  pipe.setEncoding('utf8');
  pipe.on('error', () => pipe.destroy());
  pipe.on('close', () => {
    for (const active of pending.values()) active.abort();
    pending.clear();
  });
  function output(data) {
    if (pipe.destroyed) return;
    const line = JSON.stringify(data) + '\n';
    if (line.length + pipe.writableLength > 8 * 1024 * 1024) return pipe.destroy();
    pipe.write(line);
  }
  function receive(input) {
    const { id, action } = input;
    if (typeof id !== 'string' || !/^[a-f0-9]{32}$/.test(id)) return pipe.destroy();
    if (action === 'abort') {
      pending.get(id)?.abort();
      return;
    }
    if (pending.has(id) || pending.size >= 32) return pipe.destroy();
    const cancel = new AbortController();
    pending.set(id, cancel);
    Promise.resolve().then(() => getRelay().run(input, frame => output({ id, frame }), cancel.signal))
      .then(result => output({ id, result }))
      .catch(e => output({ id, error: ({
        401: 'credential_expired', 403: 'authorization_revoked', 404: 'not_found',
        409: 'context_stale', 413: 'too_large', 422: 'unsupported_input',
        429: 'rate_limited', 502: 'outcome_unknown', 507: 'quota_exceeded',
      })[e?.status] || 'unavailable' }))
      .finally(() => pending.delete(id));
  }
  pipe.on('data', data => {
    try {
      const lines = (rest + data).split('\n');
      rest = lines.pop();
      if (rest.length > 7 * 1024 * 1024) return pipe.destroy();
      for (const line of lines) {
        if (line.length > 7 * 1024 * 1024) return pipe.destroy();
        receive(JSON.parse(line));
      }
    } catch { pipe.destroy(); }
  });
}

module.exports = { connect };
