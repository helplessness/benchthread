// Only the installed client renders remote data. No foreign HTML, URLs, paths,
// clipboard, navigation or native commands are accepted on this channel.
const { expect, SiteError } = require('./site-transport.cjs');
const { label } = require('./site-store.cjs');

const ROUTE = '/api/v1/workbench';
const actions = {
  tools: [], library: [], project: ['name'], create: ['operation_id'], read: ['before', 'version', 'known'],
  guide: ['turn', 'mode', 'request_id', 'message'], guide_status: ['request_id'], stop: ['turn'],
  calls: ['message_id'], sides: [], side: ['side_id'],
  save: ['draft_id', 'revision', 'operation_id', 'text'],
  clear: ['draft_id', 'revision', 'operation_id'], decision: ['operation_id'], receipt: ['operation_id'],
  send: ['request_id', 'chat_version', 'saved_draft_revision', 'message', 'model', 'attachments'], submit: ['task'],
};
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
  const { action } = value;
  expect(typeof action === 'string' && Object.hasOwn(actions, action));
  const allowed = ['action', ...actions[action]];
  if (action !== 'project') {
    id(value.workspace_id);
    integer(value.generation, 1);
    allowed.push('workspace_id', 'generation');
    if (action !== 'create') {
      id(value.session_id);
      allowed.push('session_id');
    }
  }
  expect(Object.keys(value).every(k => allowed.includes(k)) &&
    Buffer.byteLength(JSON.stringify(value)) <= (action === 'submit' ? 262144 : 524288));
  return value;
}

function project(value) {
  return { workspace_id: id(value.workspace_id), generation: integer(value.generation, 1) };
}
function session(value) {
  expect(Number.isFinite(value.updated) && typeof value.running === 'boolean');
  return { ...project(value), session_id: id(value.session_id), updated: value.updated, running: value.running,
    ...(['active', 'attention', 'completed', 'idle'].includes(value.state) ? { state: value.state } : {}),
    title: label(text(value.title, 320).replace(/\p{C}/gu, ' '), 320) };
}
function receipt(value) {
  expect(['accepted', 'unknown', 'not_found'].includes(value.status));
  if (value.status === 'not_found') return { status: 'not_found' };
  const row = { request_id: id(value.request_id), status: value.status };
  if (value.status === 'accepted') Object.assign(row, { user_message_id: id(value.user_message_id),
    accepted_revision: integer(value.accepted_revision) });
  return row;
}

function message(m) {
  expect(['user', 'assistant'].includes(m.role));
  return { id: id(m.id), role: m.role, text: text(m.text, 160000), truncated: m.truncated === true,
    ...(Number.isFinite(m.created_at) && m.created_at > 0 && m.created_at < 1e11 ? { created_at: m.created_at } : {}) };
}

function call(source) {
  expect(['requested', 'completed', 'failed'].includes(source.status));
  const result = { status: source.status };
  for (const field of ['provider', 'requested_model', 'reported_model', 'error_type'])
    result[field] = source[field] ? label(source[field], 240) : null;
  for (const field of ['first_response_ms', 'elapsed_ms', 'retry_count', 'http_requests'])
    result[field] = Number.isFinite(source[field]) && source[field] >= 0 ? source[field] : null;
  return result;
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
    return { projects, files: data.capabilities?.files === true, compute: data.capabilities?.compute === true };
  }
  const value = data.result;
  if (cmd.action === 'project') return { workspace_id: id(value.workspace_id) };
  if (cmd.action === 'create' || cmd.action === 'read') {
    const info = session(value);
    expect(info.workspace_id === cmd.workspace_id && info.generation === cmd.generation);
    if (cmd.action === 'create') return info;
    expect(info.session_id === cmd.session_id && Array.isArray(value.messages) && value.messages.length <= 80 &&
      Array.isArray(value.models));
    const { draft } = value;
    if (value.unchanged) expect(!cmd.before && !!cmd.known && value.page === cmd.known && !value.messages.length);
    return { ...info, chat_version: id(value.chat_version), before: value.before ? integer(value.before, 1) : null,
      ...(value.page ? { page: id(value.page), unchanged: !!value.unchanged } : {}),
      draft: { draft_id: id(draft.draft_id), revision: integer(draft.revision), text: text(draft.text, 256000) },
      latest: value.latest ? receipt(value.latest) : null,
      ...(value.job ? { job: id(value.job) } : {}),
      model: label(value.model, 200), models: value.models.map(m => ({ id: label(m.id, 200), name: label(m.name, 200) })),
      controls: { turn: value.controls?.turn ? id(value.controls.turn) : '',
        guidance: !!value.controls?.turn && value.controls?.guidance === true },
      messages: value.messages.map(message) };
  }
  if (cmd.action === 'guide' || cmd.action === 'guide_status') {
    if (cmd.action === 'guide_status' && value.status === 'not_found') return { status: 'not_found' };
    expect(value.request_id === cmd.request_id && value.status === 'accepted' &&
      ['steer', 'queue'].includes(value.mode) &&
      ['classifying','pending','claimed','deferred','applying','applied','superseded','cancelled','failed'].includes(value.state));
    return { status: 'accepted', guidance_id: id(value.guidance_id), request_id: id(value.request_id),
      mode: value.mode, state: value.state };
  }
  if (cmd.action === 'stop') {
    expect(value.status === 'stopping' && value.turn === cmd.turn);
    return { status: 'stopping', turn: id(value.turn) };
  }
  if (cmd.action === 'calls') {
    expect(Array.isArray(value.calls) && value.calls.length <= 100);
    return { calls: value.calls.map(call) };
  }
  if (cmd.action === 'sides') {
    expect(Array.isArray(value.sides) && value.sides.length <= 80);
    return { sides: value.sides.map(s => ({ id: id(s.id),
      title: label(text(s.title, 200).replace(/\p{C}/gu, ' '), 200), running: s.running === true })) };
  }
  if (cmd.action === 'side') {
    expect(Array.isArray(value.messages) && value.messages.length <= 40);
    return { messages: value.messages.map(message) };
  }
  if (cmd.action === 'tools') {
    expect(Array.isArray(value.tools) && value.tools.length <= 128);
    return { tools: value.tools.map(name => label(name, 100)) };
  }
  if (cmd.action === 'library') {
    const result = {};
    for (const field of ['subjects', 'decisions', 'evidence', 'pages']) {
      expect(Array.isArray(value[field]) && value[field].length <= 12);
      result[field] = value[field].map(item => label(text(item, 320).replace(/\p{C}/gu, ' '), 320));
    }
    return result;
  }
  if (cmd.action === 'submit') {
    expect(Number.isInteger(value.status));
    if (value.status === 200 || value.status === 201) {
      expect(value.value?.request_id === cmd.task.request_id && value.value.instance_id === row.instance &&
        value.value.target_id === cmd.task.target_id && value.value.target_version === cmd.task.target_version &&
        value.value.origin_ref === cmd.task.origin_ref);
      return { status: value.status, value: value.value };
    }
    return { status: value.status, reason_code: label(value.reason_code, 64) };
  }
  if (cmd.action === 'send' || cmd.action === 'receipt') {
    const r = receipt(value);
    expect(r.status === 'not_found' ? cmd.action === 'receipt' : r.request_id === (cmd.operation_id || cmd.request_id));
    return r;
  }
  if (cmd.action === 'decision') {
    if (value.status === 'not_found') return { status: 'not_found' };
    expect(value.status === 'saved');
    return { status: 'saved', revision: integer(value.revision) };
  }
  expect(value.draft_id === cmd.draft_id && value.operation === cmd.operation_id &&
    value.revision === cmd.revision + 1 && value.current === value.revision, '草稿已有更新，请重新核对');
  return { revision: integer(value.revision) };
}

function friendly(error) {
  const message = { 401: '登录已过期，请重新连接', 403: '此设备没有工作区权限，请重新授权',
    404: '本站工作区不可用，请刷新或在浏览器打开', 409: '内容已变化，请刷新后核对原稿',
    422: '请核对内容后再试', 429: '请求频繁，请稍后重试' }[error?.status] ||
    (error?.status >= 500 && error.status < 600 ? '本站暂时不可用，请稍后重试' : '');
  return message ? new SiteError(message, error.status) : error;
}
module.exports = { ROUTE, command, projectReply, friendly };
