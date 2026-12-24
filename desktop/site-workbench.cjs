// Only the installed client renders remote data. No foreign HTML, URLs, paths,
// clipboard, navigation or native commands are accepted on this channel.
const { expect, SiteError } = require('./site-transport.cjs');
const { label } = require('./site-store.cjs');

const ROUTE = '/api/v1/workbench';
const id = value => {
  expect(typeof value === 'string' && /^[\p{L}\p{N}_:.-]{1,160}$/u.test(value));
  return value;
};
const integer = (value, min = 0) => {
  expect(Number.isSafeInteger(value) && value >= min);
  return value;
};
const text = (value, max) => {
  expect(typeof value === 'string' && value.length <= max);
  return value;
};

function command(value) {
  if (!value) return undefined;
  expect(Object.getPrototypeOf(value) === Object.prototype);
  if (value.action === 'project') {
    expect(Object.keys(value).length === 2 && text(value.name, 100).trim().length);
    return { action: 'project', name: value.name };
  }
  expect(value.action === 'create' && Object.keys(value).length === 4);
  expect(typeof value.operation_id === 'string' && /^[a-zA-Z0-9._:-]{1,128}$/.test(value.operation_id));
  return { action: 'create', ...project(value), operation_id: value.operation_id };
}

function project(value) {
  return { workspace_id: id(value.workspace_id), generation: integer(value.generation, 1) };
}
function session(value) {
  expect(Number.isFinite(value.updated) && typeof value.running === 'boolean');
  return { ...project(value), session_id: id(value.session_id), updated: value.updated, running: value.running,
    ...(['active', 'attention', 'completed', 'idle'].includes(value.state) ? { state: value.state } : {}),
    ...(['completed', 'submitted', 'partial', 'blocked', 'failed', 'interrupted', 'cancelled'].includes(value.outcome)
      ? { outcome: value.outcome } : {}),
    title: label(text(value.title, 480).replace(/\p{C}/gu, ' '), 480) };
}
function projectReply(data, cmd, row) {
  expect(data?.instance_id === row.instance && data.device_id === row.device &&
    data.tenant_id === row.subject.tenant && data.user_id === row.subject.userId, '本站身份已变化，请重新连接');
  if (!cmd) {
    expect(Array.isArray(data.projects));
    const seen = new Set();
    const projects = data.projects.map(p => {
      const ref = project(p);
      expect(!seen.has(ref.workspace_id) && Array.isArray(p.sessions));
      seen.add(ref.workspace_id);
      const sessions = p.sessions.map(item => {
        const s = session(item);
        expect(s.workspace_id === ref.workspace_id && s.generation === ref.generation);
        return s;
      });
      return { ...ref, name: label(p.name, 200), sessions };
    });
    return { projects };
  }
  if (cmd.action === 'project') return { workspace_id: id(data.result.workspace_id) };
  const info = session(data.result);
  expect(info.workspace_id === cmd.workspace_id && info.generation === cmd.generation);
  return info;
}

function friendly(error) {
  const message = { 401: '登录已过期，请重新连接', 403: '此设备没有工作区权限，请重新授权',
    404: '本站工作区不可用，请刷新或在浏览器打开', 409: '内容已变化，请刷新后核对原稿',
    422: '请核对内容后再试', 429: '请求频繁，请稍后重试' }[error?.status] ||
    (error?.status >= 500 && error.status < 600 ? '本站暂时不可用，请稍后重试' : '');
  return message ? new SiteError(message, error.status) : error;
}
module.exports = { ROUTE, command, projectReply, friendly };
