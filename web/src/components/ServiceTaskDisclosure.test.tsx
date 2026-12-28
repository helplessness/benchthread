import { renderToString } from 'solid-js/web';
import { afterEach, describe, expect, it, vi } from 'vitest';
import ScheduledTasksWorkspace from './ScheduledTasksWorkspace';
import SettingsWorkspace from './SettingsWorkspace';
import PluginAsyncTargetsSettings from './PluginAsyncTargetsSettings';
import JobWorkspacePanel, { hasCompleteSiteReceipt, sameCompletedReceipt, selectJobTimeline, supportsBundleRecovery } from './JobWorkspacePanel';
import { awaitingStationReview, boardSummary, issueStateLabel } from './SymphonyWorkspace';

it('does not ask for a bundle ID on a standalone declared task without a run link', () => {
  const current = { input_file_contract: { literal_arguments: true } };
  expect(supportsBundleRecovery(current)).toBe(false);
  expect(supportsBundleRecovery({ ...current, protein_run: { workspace_id: 'origin' } })).toBe(true);
  expect(supportsBundleRecovery({})).toBe(true);
  expect(supportsBundleRecovery({ job_ref: { broker: 'tcode-site' } })).toBe(false);
});

afterEach(() => vi.unstubAllGlobals());

it('can defer only the technical projection on a complete site receipt', () => {
  const receipt = {
    job_ref: { broker: 'tcode-site', job_id: 'one' }, job_id: 'one', session_id: 's', workspace_id: 'w',
    lifecycle_status: 'completed', action_policy: { cancel: false }, result_revision: 7,
    completed_at: '2026-12-28T00:00:00Z', timeline: [{ kind: 'published' }],
  };
  expect(hasCompleteSiteReceipt(receipt)).toBe(true);
  expect(sameCompletedReceipt(receipt, { ...receipt, timeline: [...receipt.timeline], last_observed_at: 'later' })).toBe(true);
  for (const change of [
    { tenant_id: 't2' }, { user_id: 'u2' }, { workspace_id: 'w2' }, { workspace_generation: 2 },
    { session_id: 's2' }, { issue_identifier: 'issue' }, { result_revision: 8 }, { completed_at: 'different' },
    { job_id: 'two', job_ref: { ...receipt.job_ref, job_id: 'two' } },
  ]) expect(sameCompletedReceipt(receipt, { ...receipt, ...change })).toBe(false);
  for (const patch of [
    { job_ref: { broker: 'tcode-local', job_id: 'one' } }, { job_ref: { broker: 'other', job_id: 'one' } },
    { job_id: 'two' }, { session_id: '' }, { workspace_id: '' }, { completed_at: '' },
    { timeline: [] }, { timeline: undefined }, { result_revision: undefined }, { lifecycle_status: 'running' },
    { action_policy: { cancel: true } }, { cancellation: { state: 'pending' } },
    { site_execution: { attempt: 1, revision: 7, timeline: [] } },
  ]) {
    const other = { ...receipt, ...patch };
    expect(hasCompleteSiteReceipt(other)).toBe(false);
    expect(sameCompletedReceipt(receipt, other)).toBe(false);
    expect(sameCompletedReceipt(other, other)).toBe(false);
  }
});

describe('list-first services and tasks', () => {
  it('uses the site execution timeline without treating the administrative cursor as progress', () => {
    const workspace = { job_ref: { broker: 'tcode-site' }, cancellation: { state: 'pending' } };
    const sessionEvents = [{ kind: 'queued' }];
    const station = [{ kind: 'running' }, { kind: 'published', at: '2026-12-23T00:00:00Z' }];
    const events = selectJobTimeline(workspace, 'exec-a', sessionEvents, [], station);
    expect(events.map(row => row.title)).toEqual(['运行中', '已完成，结果已保存']);
    expect(events[1].at).toBe(station[1].at);
    const receipt = { ...workspace, timeline: station };
    expect(selectJobTimeline(receipt, 'exec-a', [], [])).toEqual(events);
    expect(selectJobTimeline(receipt, 'exec-a', sessionEvents, [], [])).toEqual([]);
    expect(selectJobTimeline({}, 'local', sessionEvents, [], station)).toBe(sessionEvents);
    expect(issueStateLabel('running', { workspace } as any)).toBe('取消待确认');
  });

  it('keeps the scheduled task list visible without the creation form', () => {
    const html = renderToString(() => <ScheduledTasksWorkspace currentUser={{ role: 'admin' } as any} />);
    expect(html).toContain('新建任务');
    expect(html).toContain('aria-label="定时任务列表"');
    expect(html).not.toContain('<form');
    expect(html).not.toContain('生成确认预览');
    expect(html).not.toContain('390px_minmax');
  });
  it('shows one MCP service list without separate personal or regular categories', () => {
    vi.stubGlobal('localStorage', { getItem: () => null });
    const html = renderToString(() => <SettingsWorkspace initialSection="mcp" />);
    expect(html).toContain('MCP 服务');
    expect(html).toContain('aria-label="MCP 服务列表"');
    expect(html).not.toMatch(/添加(?:个人|常规) MCP/);
    expect(html).not.toContain('placeholder="例如 literature-search"');
    expect(html).toContain('<summary>高级：连接诊断与代理路由</summary>');
    expect(html).toContain('<summary>高级：配置文件与重新加载</summary>');
  });
  it('keeps asynchronous deployment instructions in a closed disclosure', () => {
    const html = renderToString(() => <PluginAsyncTargetsSettings workspaceId="test" />);
    expect(html).toContain('<details><summary>高级：接入协议与部署说明</summary>');
    expect(html).not.toContain('type="url"');
  });
  it('uses the Web workspace section instead of the local initial section', () => {
    vi.stubGlobal('localStorage', { getItem: () => null });
    const html = renderToString(() => <SettingsWorkspace initialSection="mcp" section="models" />);
    expect(html).toContain('<h2>模型与执行</h2>');
    expect(html).not.toContain('MCP 服务列表');
  });
  it('uses the actual site target label without guessing the scientific operation from its name', () => {
    const html = renderToString(() => <JobWorkspacePanel
      workspace={{job_ref:{broker:'tcode-site', job_id:'exec-123'}, tool:'boltz', status:'completed', workdir:'/workspace'}}
      questionContext={{id:'exec-123', title:'离线核对'}} />);
    expect(html).toContain('离线核对');
    expect(html).not.toContain('蛋白结构预测');
  });
  it('places task result controls ahead of timestamps and technical policies', () => {
    const html = renderToString(() => <JobWorkspacePanel workspace={{ workdir: '/workspace/test', tool: 'test', status: 'completed', submitted_at:'2026-12-14T00:00:00Z' } as any} />);
    expect(html).toContain('查看结果文件');
    expect(html.indexOf('查看结果文件')).toBeLessThan(html.indexOf('提交时间'));
    expect(html).not.toContain('取消时间');
  });
  it('keeps offline, limited, searched and truly empty scopes distinct', () => {
    const sources = [{ value: 'site:a', name: 'A', problem: '离线' as const }, { value: 'site:b', name: 'B' }];
    const flags = { busy: false, failed: false, partial: false, search: '' };
    expect(boardSummary(0, 'site:a', sources, flags).counter).toBe('离线');
    const auth = [{ ...sources[0], problem: '需登录' as const }, sources[1]];
    expect(boardSummary(0, 'site:a', auth, flags)).toMatchObject({counter:'需登录', action:'登录'});
    expect(boardSummary(0, '', auth, flags).empty).not.toContain('自动更新');
    expect(boardSummary(1, 'site:b', auth, flags)).toMatchObject({counter:'1 项', action:''});
    expect(boardSummary(0, 'site:a', [{...auth[0],problem:'需核对'}], flags).action).toBe('核对服务器');
    expect(boardSummary(0, 'site:a', [{...auth[0],problem:'暂不可用'}], flags).empty).not.toContain('离线');
    expect(boardSummary(0, '', sources, flags).empty).toContain('恢复连接');
    expect(boardSummary(2, '', sources, flags).counter).toBe('可见 2 项');
    for (const scope of ['site:b', 'local', 'external']) {
      expect(boardSummary(0, scope, sources, flags).counter).toBe('0 项');
      expect(boardSummary(0, scope, sources, { ...flags, search: 'missing' }).empty).toContain('匹配');
      expect(boardSummary(0, scope, sources, { ...flags, busy: true }).counter).toBe('读取中');
    }
  });
  it('groups unknown station jobs as awaiting review without altering local or terminal tasks', () => {
    const workspace = { job_ref: { broker: 'tcode-site', job_id: 'j1' }, recovery: { state: 'retry_wait' } };
    const pending = { state: 'running', workspace } as any;
    expect(awaitingStationReview(pending)).toBe(true);
    expect(issueStateLabel('running', pending)).toBe('待核实');
    expect(awaitingStationReview({ ...pending, state: 'failed' })).toBe(false);
    expect(awaitingStationReview({ ...pending, workspace: { ...workspace, job_ref: undefined } })).toBe(false);
    expect(awaitingStationReview({ ...pending, workspace: { ...workspace, cancellation: { state: 'pending' } } })).toBe(false);
  });
  it('uses one pending status and the original deadline in both site details and cards', () => {
    const deadline = 1798285514986;
    const workspace = {
      lifecycle_status:'running', job_ref:{ broker:'tcode-site', job_id:'one' },
      cancellation:{ state:'pending' },
      handoff:{ execution_id:'one', execution_state:'running', check_state:'unknown', stop_origin:'deadline',
        time_limits:{ total_deadline_ms:deadline + 14000, queue_deadline_ms:deadline - 6000 }, run_deadline_ms:deadline },
    } as any;
    const render = () => renderToString(() => <JobWorkspacePanel workspace={workspace}/>);
    expect(issueStateLabel('running', { workspace } as any)).toBe('取消待确认');
    const html = render();
    expect(html).toContain('取消待确认');
    expect(html).toContain('已到期限');
    expect(html).not.toContain('运行中');
    expect(html).toContain(new Date(deadline).toLocaleString());
    delete workspace.cancellation;
    expect(render()).toContain('待核实');
    workspace.handoff.execution_id = 'other';
    expect(render()).not.toMatch(/执行期限|已到期限|待核实/);
    expect(issueStateLabel('running', { workspace } as any)).toBe('进行中');
    workspace.cancellation = { state: 'pending' };
    expect(render()).toContain('取消待确认');
    expect(render()).not.toContain('已到期限');
    workspace.handoff.execution_id = 'one';
    workspace.lifecycle_status = 'completed';
    expect(render()).not.toMatch(/执行期限|已到期限|待核实|取消待确认/);
    expect(issueStateLabel('completed', { workspace } as any)).toBe('已完成');
    workspace.lifecycle_status = 'running';
    workspace.job_ref.broker = 'other';
    expect(render()).toContain('运行中');
  });
  it('distinguishes a verified queue timeout from a failed or unconfirmed execution', () => {
    const workspace = { lifecycle_status: 'failed', job_ref: { broker: 'tcode-site', job_id: 'job' },
      reason_code: 'expired_before_send' } as const;
    expect(issueStateLabel('failed', { workspace } as any)).toBe('排队超时，未执行');
    expect(renderToString(() => <JobWorkspacePanel workspace={workspace}/>)).toContain('排队超时，未执行');
    expect(issueStateLabel('running', { workspace } as any)).not.toContain('未执行');
    expect(issueStateLabel('failed', { workspace: { ...workspace, job_ref: null } } as any)).toBe('失败');
  });
  it('shows the recovery hint only while awaiting retry', () => {
    for (const workspace of [{ recovery: { state: 'retry_wait', error: '访问被拒绝' } }, { transfer_state: 'retry_wait' }]) {
      expect(issueStateLabel('running', { workspace } as any)).toBe('状态待核对');
    }
    for (const state of ['retry_wait', 'observed']) {
      const html = renderToString(() => <JobWorkspacePanel workspace={{
        workdir: '/workspace/test', recovery: { state, error: '请勿重新提交' },
      }} />);
      expect(html.includes('请勿重新提交')).toBe(state === 'retry_wait');
    }
  });
  it('renders built-in task timeline from the tracker before runtime events exist', () => {
    const html = renderToString(() => <JobWorkspacePanel workspace={{
      workdir: '/workspace/test', job_ref: { job_id: 'tcode-job-fixture' }, lifecycle_status: 'running',
      timeline: [{ title: '任务已提交' }],
    }} />);
    expect(html).toContain('运行中');
    expect(html).toContain('任务时间线');
    expect(html).toContain('任务已提交');
  });
  it('adds tracker completion without dropping built-in runtime events or changing legacy priority', () => {
    const started = { kind: 'started', at: '2026-01-01T00:00:00Z' };
    const terminal = { kind: 'completed', at: '2026-01-01T00:00:01Z' };
    const collecting = { kind: 'collecting', at: '2026-01-01T00:00:02Z' };
    const workspace = { timeline: [{ kind: 'submitted' }, terminal] };
    const runtime = [started, collecting];
    expect(selectJobTimeline(workspace, 'tcode-job-fixture', runtime, [])).toEqual([started, terminal, collecting]);
    expect(selectJobTimeline(workspace, 'external', runtime, [])).toBe(runtime);
    expect(selectJobTimeline({ timeline: [{ kind: 'failed' }] }, 'tcode-job-fixture', runtime, [])).toEqual([...runtime, { kind: 'failed' }]);
    const completed = [{ kind: 'completed' }];
    expect(selectJobTimeline(workspace, 'tcode-job-fixture', completed, [])).toBe(completed);
  });
});
