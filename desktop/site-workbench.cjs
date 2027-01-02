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

function confirmation(value) {
  expect(typeof value === 'string' && /^[0-9a-f]{64}$/.test(value));
  return value;
}

function command(value) {
  if (!value) return undefined;
  expect(Object.getPrototypeOf(value) === Object.prototype);
  if (value.action === 'remove_chat') {
    expect(Object.keys(value).length === 5);
    return {action: value.action, ...project(value), session_id: id(value.session_id),
      confirmation_token: confirmation(value.confirmation_token)};
  }
  if (['storage', 'review_chats', 'clean_history'].includes(value.action)) {
    const clean = value.action === 'clean_history';
    expect(Object.keys(value).length === (clean ? 2 : 1));
    return { action: value.action, ...(clean ? { confirmation_token: confirmation(value.confirmation_token) } : {}) };
  }
  if (value.action === 'jobs') {
    expect(Object.keys(value).length === 3 && value.limit <= 100);
    return { action: 'jobs', after: integer(value.after), limit: integer(value.limit, 1) };
  }
  if (value.action === 'project') {
    expect(Object.keys(value).length === 2 && text(value.name, 100).trim().length);
    return { action: 'project', name: value.name };
  }
  if (value.action === 'organize') {
    const { action, operation } = value;
    const rename = operation === 'rename';
    expect(['rename', 'pin', 'unpin', 'order'].includes(operation) &&
      Object.keys(value).length === (rename ? 4 : 3) && Array.isArray(value.projects) &&
      value.projects.length > 0 && value.projects.length <= (operation === 'order' ? 1024 : 1));
    const projects = value.projects.map(p => {
      expect(p && Object.keys(p).length === 2);
      return project(p);
    });
    expect(new Set(projects.map(p => p.workspace_id)).size === projects.length);
    if (rename) expect(value.label && label(value.label, 200) === value.label && [...value.label].length <= 100);
    return { action, operation, projects, ...(rename ? { label: value.label } : {}) };
  }
  if (value.action === 'review_project' || value.action === 'change_project') {
    const { action, operation } = value;
    const commit = action === 'change_project';
    const purge = commit && operation === 'purge';
    expect(Object.keys(value).length === (purge ? 6 : commit ? 5 : 4));
    expect(['clear', 'trash', 'purge'].includes(operation) || (commit && operation === 'restore'));
    if (purge) expect(value.confirmed_name && label(value.confirmed_name, 200) === value.confirmed_name);
    return { action, operation, ...project(value), ...(purge ? { confirmed_name: value.confirmed_name } : {}),
      ...(commit ? { confirmation_token: confirmation(value.confirmation_token) } : {}) };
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
function jobsPage(result, cmd, instance) {
  expect(Array.isArray(result?.jobs) && result.jobs.length <= cmd.limit);
  const next = result.next === null ? null : integer(result.next, 1);
  expect(next === null || (result.jobs.length === cmd.limit && (!cmd.after || next < cmd.after)));
  const seen = new Set();
  const jobs = result.jobs.map(item => {
    const { execution_id, source, execution_state, check_state, publication_state, stopping,
      file_required, detached, allowed_actions, receipt } = item;
    expect(typeof execution_id === 'string' && /^exec-[a-f0-9]{32}$/.test(execution_id) && !seen.has(execution_id));
    seen.add(execution_id);
    expect(['desktop', 'site', 'integration'].includes(source) &&
      ['queued', 'dispatching', 'running', 'succeeded', 'failed', 'cancelled'].includes(execution_state) &&
      ['known', 'unknown'].includes(check_state) && ['none', 'pending', 'published'].includes(publication_state));
    expect([file_required, stopping, detached].every(v => typeof v === 'boolean'));
    expect(Array.isArray(allowed_actions) && allowed_actions.length <= 1 && allowed_actions.every(a => a === 'cancel'));
    expect(source !== 'desktop' || (typeof receipt === 'string' && /^sha256:[a-f0-9]{64}$/.test(receipt)));
    const session = item.session === null ? null : { ...project(item.session), session_id: id(item.session.session_id) };
    expect(!session || (source === 'site' && !detached));
    const when = n => { expect(integer(n) <= 8640000000000000); return n; };
    const delivery = item.delivery && { version: label(item.delivery.version, 160), count: integer(item.delivery.count, 1) };
    let handoff;
    const proof = item.handoff;
    if (proof != null) {
      expect(['queued', 'dispatching', 'running'].includes(execution_state) &&
        proof.instance_id === instance && proof.execution_id === execution_id &&
        proof.attempt === item.attempt && proof.revision === item.revision &&
        proof.acceptance === 'accepted' && typeof proof.request_key === 'string' &&
        /^sha256:[0-9a-f]{64}$/.test(proof.request_key));
      const { queue_deadline_ms, total_deadline_ms } = proof.time_limits || {};
      handoff = { instance_id: instance, execution_id, request_key: proof.request_key,
        attempt: item.attempt, revision: item.revision, acceptance: proof.acceptance,
        handoff_state: ['independent', 'needs_local', 'verifying'].includes(proof.handoff_state)
          ? proof.handoff_state : 'unknown',
        run_deadline_ms: proof.run_deadline_ms == null ? undefined : when(proof.run_deadline_ms),
        time_limits: { queue_deadline_ms: when(queue_deadline_ms), total_deadline_ms: when(total_deadline_ms) } };
    }
    if (delivery) expect(delivery.count <= 100000 && publication_state === 'published' && !!delivery.version);
    return { execution_id, source, execution_state, check_state, publication_state,
      file_required, stopping, detached, session, allowed_actions, target_label: label(item.target_label, 240),
      accepted_ms: when(item.accepted_ms), updated_ms: when(item.updated_ms),
      revision: integer(item.revision, 1), attempt: integer(item.attempt, 1),
      ...(execution_state === 'failed' && check_state === 'known' && ['expired_before_send', 'invalid_arguments'].includes(item.reason_code)
        ? { reason_code: item.reason_code } : {}),
      ...(handoff ? { handoff } : {}),
      ...(delivery ? { delivery } : {}),
      ...(source === 'desktop' ? { receipt } : {}) };
  });
  return { jobs, next };
}
function folder(item) {
  if (item.folder === undefined) return {};
  const { alias, pinned, rank } = item.folder || {};
  expect(typeof pinned === 'boolean');
  return { folder: { alias: label(alias, 200), pinned, rank: integer(rank, -1) } };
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
      return { ...ref, name: label(p.name, 200), ...folder(p), sessions };
    });
    if (data.deleted === undefined) return { projects };
    expect(Array.isArray(data.deleted));
    const deleted = data.deleted.map(item => {
      const ref = project(item);
      expect(!seen.has(ref.workspace_id));
      seen.add(ref.workspace_id);
      const entry = { ...ref, name: label(item.name, 200), ...folder(item) };
      if (item.status !== undefined) {
        expect(item.status === 'purging' || item.status === 'purge_failed');
        return { ...entry, status: item.status };
      }
      return { ...entry, confirmation_token: confirmation(item.confirmation_token) };
    });
    return { projects, deleted };
  }
  if (cmd.action === 'review_chats') {
    expect(Array.isArray(data.result?.chats));
    return { chats: data.result.chats.map(item => {
      expect(typeof item.archived === 'boolean' && typeof item.protected === 'boolean' && Number.isFinite(item.updated));
      return {...project(item), session_id:id(item.session_id), title:label(text(item.title, 480).replace(/\p{C}/gu, ' '), 480),
        updated:item.updated, archived:item.archived, protected:item.protected, size:integer(item.size),
        children:integer(item.children), confirmation_token:confirmation(item.confirmation_token)};
    }) };
  }
  if (cmd.action === 'remove_chat') {
    const {status, deleted, freed} = data.result;
    if (status === 'skipped') return {status};
    expect(['deleted', 'partial'].includes(status) && Array.isArray(deleted));
    expect(status !== 'deleted' || deleted.includes(cmd.session_id));
    return {status, deleted:deleted.map(id), freed:integer(freed)};
  }
  if (cmd.action === 'storage') {
    const r = data.result;
    expect(Array.isArray(r?.workspaces) && typeof r.partial === 'boolean');
    const workspaces = r.workspaces.map(item => {
      expect(['active', 'deleted', 'deleting', 'purging', 'purge_failed', 'purged'].includes(item.status));
      return { ...project(item), status: item.status, display_name: label(item.display_name, 200),
        list_alias: label(item.list_alias, 200), files: integer(item.files), history: integer(item.history) };
    });
    return { workspaces, partial: r.partial, warning_bytes: integer(r.warning_bytes), count: integer(r.count),
      retired_bytes: integer(r.retired_bytes), batch_bytes: integer(r.batch_bytes), confirmation_token: confirmation(r.confirmation_token) };
  }
  if (cmd.action === 'clean_history')
    return { cleaned: integer(data.result.cleaned), failed: integer(data.result.failed),
      ...(data.result.freed != null && { freed: integer(data.result.freed) }) };
  if (cmd.action === 'jobs') return jobsPage(data.result, cmd, row.instance);
  if (cmd.action === 'project') return { workspace_id: id(data.result.workspace_id) };
  if (cmd.action === 'organize') {
    expect(data.result?.status === 'saved');
    return { status: 'saved' };
  }
  if (cmd.action === 'review_project') {
    const { total, archived, nested, confirmation_token } = data.result;
    if (cmd.operation === 'purge') return { confirmation_token: confirmation(confirmation_token) };
    expect(integer(archived) <= integer(total));
    return { total, archived, nested: integer(nested), confirmation_token: confirmation(confirmation_token) };
  }
  if (cmd.action === 'change_project') {
    const reply = data.result;
    if (cmd.operation === 'clear')
      return { deleted_count: integer(reply.deleted_count), failed_count: integer(reply.failed_count) };
    expect(reply.status === ({ trash: 'deleted', restore: 'restored', purge: 'purging' })[cmd.operation]);
    return { status: reply.status };
  }
  const info = session(data.result);
  expect(info.workspace_id === cmd.workspace_id && info.generation === cmd.generation);
  return info;
}

function friendly(error, cmd) {
  if (cmd?.action === 'organize' && error?.status === 409)
    return new SiteError('工作区已变化，请刷新后重试。', 409);
  if (['review_project', 'change_project'].includes(cmd?.action)) {
    if (error?.status === 423) return new SiteError('工作区有运行中、已锁定或结果待核实的任务，请先核对。', 423);
    if (error?.status === 409) return new SiteError(cmd.operation === 'restore'
      ? '已删除列表有变化，请重新选择工作区。' : '工作区内容已变化，请核对最新会话后再确认。', 409);
  }
  const message = { 401: '登录已过期，请重新连接', 403: '此设备没有工作区权限，请重新授权',
    404: '本站工作区不可用，请刷新或在浏览器打开', 409: '内容已变化，请刷新后核对原稿',
    422: '请核对内容后再试', 429: '请求频繁，请稍后重试' }[error?.status] ||
    (error?.status >= 500 && error.status < 600 ? '本站暂时不可用，请稍后重试' : '');
  return message ? new SiteError(message, error.status) : error;
}
module.exports = { ROUTE, command, projectReply, friendly };
