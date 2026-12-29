import { describe, expect, it } from 'vitest';
import {
  handoff,
  handoffText,
  jobStatus,
  type Job,
} from './compute';

const now = 50_000;
const current: Job = {
  request_id: 'r1',
  execution_id: 'e1',
  request_digest: 'digest',
  instance_id: 's1',
  source: 'desktop',
  acceptance: 'accepted',
  accepted_ms: 1000,
  attempt: 1,
  revision: 7,
  target_id: 'sum',
  target_label: 'sum',
  execution_state: 'running',
  handoff_state: 'independent',
  check_state: 'known',
  publication_state: 'none',
  time_limits: { queue_deadline_ms: 30000, total_deadline_ms: 90000 },
  run_deadline_ms: 60000,
  allowed_actions: ['cancel'],
};
const text = (job: Job | undefined, local = {}) => handoffText(handoff(job, local, now));

describe('P4-A-12 站点接管与本机条件', () => {
  it('E71 分别核对传输中、待接管、仍需本机、已独立、后续待本机、未知', () => {
    expect(text(undefined, { upload: true })).toBe('文件尚未传完，请保持电脑运行');
    expect(text({ ...current, handoff_state: 'verifying' })).toBe('正在确认服务器接管');
    expect(text({ ...current, handoff_state: 'needs_local' })).toBe('此步骤仍需要本机');
    expect(text(current, { needsLocal: true })).toBe('此步骤仍需要本机');
    expect(text(current)).toBe('本次云端计算可以在关机后继续');
    expect(text(current, { later: true })).toBe('本次计算可继续，本机步骤待重开');
    expect(text(undefined)).toBe('暂时无法确认，请按原号核实');
    expect(text(current, { stale: true })).toBe(text(undefined));
    expect(text(current, { remoteModelOnly: true })).toBe('');
    expect(text(current, { later: false })).not.toContain('本机步骤');
  });
  it.each<Partial<Job>>([
    { request_id: '' },
    { instance_id: '' },
    { execution_id: '' },
    { acceptance: 'confirmation_pending' },
    { revision: 0 },
    { revision: NaN },
    { revision: 0.5 },
    { attempt: 2 },
    { execution_state: 'queued' },
    { handoff_state: 'unknown' },
    { handoff_state: 'unexpected' },
    { check_state: 'unknown' },
    { stop_origin: 'deadline' },
    { stop_origin: 'user' },
    { run_deadline_ms: now },
    { run_deadline_ms: undefined },
    { run_deadline_ms: NaN },
    { time_limits: {} },
    { time_limits: { total_deadline_ms: now } },
    { execution_state: 'missing' },
  ])('到期、缺失、旧轮次与未知值均撤下肯定提示 %j', (parts) => {
    expect(text({ ...current, ...parts })).toBe(text(undefined));
  });
  it.each(['succeeded', 'cancelled', 'failed'])('终态 %s 只展示结果', (execution_state) => {
    expect(text({ ...current, execution_state }, { stale: true, upload: true })).toBe('');
  });
  it('站点未确认交接时不显示已派发', () => {
    expect(jobStatus({ ...current, execution_state: 'dispatching', handoff_state: 'verifying' })).toBe(
      '正在交接'
    );
  });
  it('只在站点已确认排队到期时显示未执行', () => {
    const expired = { ...current, execution_state: 'failed', reason_code: 'expired_before_send' };
    expect(jobStatus(expired)).toBe('排队超时，未执行');
    expect(jobStatus({ ...expired, check_state: 'unknown' })).not.toContain('未执行');
    const invalid = { ...expired, reason_code: 'invalid_arguments' };
    expect(jobStatus(invalid)).toBe('参数未通过校验，未执行');
    expect(jobStatus({ ...invalid, check_state: 'unknown' })).toBe('待核实');
    expect(jobStatus({ ...invalid, reason_code: 'untrusted' })).toBe('执行失败');
  });
  it('计算完成、发布和取回分开显示', () => {
    expect(jobStatus({ ...current, execution_state: 'succeeded', publication_state: 'pending' })).toBe(
      '已算完，待发布'
    );
    expect(jobStatus({ ...current, stop_origin: 'deadline' })).toBe('到期待核实');
  });
});
