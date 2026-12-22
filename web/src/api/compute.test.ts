import { describe, expect, it } from 'vitest';
import {
  computeClient,
  handoff,
  handoffText,
  jobStatus,
  numbers,
  parameters,
  type Job,
  type Location,
  type Target,
} from './compute';
import { vi } from 'vitest';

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
const station: Location = {
  site: 'lab',
  instance: 's1',
  binding: 'bound',
  origin: 'https://s1.test',
  label: '实验室',
  account: 'a',
  tenant: 'lab',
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
  it('计算完成、发布和取回分开显示', () => {
    expect(jobStatus({ ...current, execution_state: 'succeeded', publication_state: 'pending' })).toBe(
      '已算完，待发布'
    );
    expect(jobStatus({ ...current, stop_origin: 'deadline' })).toBe('到期待核实');
  });
});

it('JSON 参数无文件且校验整数', async () => {
  expect(numbers('1,2，-3  4')).toEqual([1, 2, -3, 4]);
  for (const invalid of ['', 'x', '99999999999', '0.1', 'NaN', '3e2', '1 '.repeat(101)])
    expect(() => numbers(invalid)).toThrow();
  expect(
    await parameters(
      {
        files: [],
        tool: 'no-static-entry',
        output: { contract: 'json' },
        input_schema: {
          required: ['numbers'],
          properties: { numbers: { type: 'array', items: { type: 'integer' } } },
        },
      } as unknown as Target,
      '1,2'
    )
  ).toEqual({ parameters: { numbers: [1, 2] }, inputs: [] });
});
it('切站、回包错配和旧页不接受其他主体的回执', async () => {
  const request = vi.fn();
  vi.stubGlobal('fetch', request);
  try {
    const one = computeClient(station, true, 'local', 'private');
    const respond = (row: Job) => new Response(JSON.stringify({ status: 200, value: row }));
    request.mockResolvedValueOnce(respond({ ...current, instance_id: 's2' }));
    await expect(one.request('r1')).rejects.toThrow();
    request.mockResolvedValueOnce(respond({ ...current, request_id: 'r2' }));
    await expect(one.request('r1')).rejects.toThrow();
    request.mockResolvedValueOnce(respond({ ...current, accepted_ms: 1e20 }));
    await expect(one.request('r1')).rejects.toThrow();
    request.mockResolvedValueOnce(respond(current));
    const result = one.request('r1');
    one.close();
    await expect(result).rejects.toThrow();
    expect(
      request.mock.calls.every(
        ([url, opt]) =>
          url === '/api/desktop/compute' &&
          !opt.body.includes('private') &&
          JSON.parse(opt.body).action === 'request'
      )
    ).toBe(true);
  } finally {
    vi.unstubAllGlobals();
  }
});

it.each([{ request_id: 'foreign' }, { acceptance: 'pending' }, { instance_id: 's2' }])(
  '受理回执无法核实时只允许找回原请求 %s',
  async (bad) => {
    const request = vi
      .fn()
      .mockResolvedValue(new Response(JSON.stringify({ status: 201, value: { ...current, ...bad } })));
    vi.stubGlobal('fetch', request);
    try {
      const client = computeClient(station, true, 'local', 'private');
      await expect(client.submit({ request_id: current.request_id })).rejects.toMatchObject({ status: 202 });
      expect(request).toHaveBeenCalledTimes(1);
      client.close();
    } finally {
      vi.unstubAllGlobals();
    }
  }
);

it.each([false, true])('预检明确未受理才保留人工重试，桌面模式 %s', async (desktop) => {
  const request = vi.fn();
  vi.stubGlobal('fetch', request);
  try {
    const client = computeClient(station, desktop, 'local', 'private');
    for (const [rid, acceptance, expectRefused] of [
      ['r1', 'rejected', true],
      ['wrong', 'rejected', false],
      ['r1', 'pending', false],
      ['r1', undefined, false],
    ]) {
      const reason = 'temporarily_unavailable';
      const fields = desktop ? { status: 503, reason } : { reason_code: reason };
      request.mockResolvedValueOnce(
        new Response(JSON.stringify({ ...fields, request_id: rid, acceptance }), {
          status: desktop ? 200 : 503,
        })
      );
      await expect(client.submit({ request_id: 'r1' })).rejects.toMatchObject({
        status: 503,
        preflightRefused: expectRefused,
      });
    }
    expect(request).toHaveBeenCalledTimes(4);
    client.close();
  } finally {
    vi.unstubAllGlobals();
  }
});
