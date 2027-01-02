import { renderToString } from 'solid-js/web';
import { describe, expect, it } from 'vitest';
import SwarmRunSummary, { delegationHeading, delegationStatusLabel } from './SwarmRunSummary';
import { sanitizeToolCall } from '../stores/session';

describe('actual swarm execution summary', () => {
  it.each([
    ['partial', '部分完成'], ['failed', '失败'], ['awaiting_input', '等待输入'], ['cancelled', '已取消'],
  ])('labels %s even if the wrapper tool completed', (status, label) => {
    expect(delegationStatusLabel({ result_status: status, status: 'completed' })).toBe(label);
  });

  it('counts the latest background receipt once and keeps failures visible', () => {
    const start = {tool: {tool_name: 'task', metadata: {
      scheduler_mode: 'supervisor', background: true, task_id: 'one', status: 'running',
    }}};
    const wait = (status: string) => ({tool: {tool_name: 'task_wait', metadata: {
      scheduler_mode: 'supervisor', tasks: [{task_id: 'one', status}],
    }}});
    expect(delegationHeading([start])?.label).toBe('监督式 · 已转入后台');
    expect(delegationHeading([start, wait('running'), wait('failed')]))
      .toEqual({label: '监督式 · 失败', failed: true, attention: false});
  });

  it('reports failed, unstarted and successful members separately', () => {
    const html = renderToString(() => <SwarmRunSummary metadata={{
      scheduler_mode: 'chain', participant_count: 2, successful_count: 1, failed_count: 1,
      failed_subagents: ['reviewer'], skipped_subagents: ['writer'], status: 'partial',
    }} />).replace(/<!--[\s\S]*?-->/g, '');
    expect(html).toContain('链式');
    expect(html).toContain('成功 1');
    expect(html).toContain('失败成员：reviewer');
    expect(html).toContain('未启动：writer');
    expect(html).not.toContain('蜂群');
  });

  it('shows actual collaboration stages without assuming all planned rounds ran', () => {
    const html = renderToString(() => <SwarmRunSummary metadata={{
      scheduler_mode: 'swarm', participant_count: 2, communication_rounds: 3,
      communication_rounds_run: 1, peer_review_run: true, duration_seconds: 4.2,
    }} />);
    expect(html).toContain('交流 1 轮 · 同伴复核 · 4.2 秒');
    expect(html).not.toContain('交流 3 轮');
  });
  it('shows a rejected submission without inventing member successes', () => {
    const html = renderToString(() => <SwarmRunSummary metadata={{
      scheduler_mode: 'auto_swarm_builder', result_status: 'failed', participant_count: 2,
      delegated_claim_validation: {required: true, valid: false},
    }} />).replace(/<!--[\s\S]*?-->/g, '');
    expect(html).toContain('蜂群实际参与：2 个成员');
    expect(html).toContain('无法确认已提交');
    expect(html).not.toContain('成功 2');
  });

  it('renders the successful auto-builder count without a fallback warning', () => {
    const html = renderToString(() => <SwarmRunSummary metadata={{
      scheduler_mode: 'auto_swarm_builder', engine: 'swarms_auto_swarm_builder', participant_count: 2,
    }} />).replace(/<!--[\s\S]*?-->/g, '');
    expect(html).toContain('蜂群实际参与：2 个成员');
    expect(html).not.toContain('已回退');
  });
  it.each([0, 1, 2])('renders the persisted actual count (%s)', count => {
    const tool = sanitizeToolCall({ tool_name: 'task', state: 'completed', metadata: {
      scheduler_mode: 'swarm', participant_count: count,
    } });
    const html = renderToString(() => <SwarmRunSummary metadata={tool?.metadata} />).replace(/<!--[\s\S]*?-->/g, '');
    expect(html).toContain(`蜂群实际参与：${count} 个成员`);
    expect(html.includes('单成员执行')).toBe(count === 1);
  });

  it('distinguishes a successful protected design from ordinary fallback after reload', () => {
    const tool = sanitizeToolCall({ tool_name: 'task', state: 'completed', metadata: {
      scheduler_mode: 'auto_swarm_builder', engine: 'external_swarm_runtime',
      team_designer: 'swarms_auto_swarm_builder', team_executor: 'swarm',
      participant_count: 2, successful_count: 2, status: 'completed',
    } });
    const html = renderToString(() => <SwarmRunSummary metadata={tool?.metadata} />).replace(/<!--[\s\S]*?-->/g, '');
    expect(html).toContain('Swarms 设计分工 · BenchThread 蜂群按权限执行');
    expect(html).toContain('蜂群实际参与：2 个成员');
    expect(html).not.toContain('已回退');
    expect(html).not.toContain('→');
  });

  it('keeps fallback visible with the actual count', () => {
    const html = renderToString(() => <SwarmRunSummary metadata={{
      scheduler_mode: 'auto_swarm_builder', effective_scheduler_mode: 'swarm',
      participant_count: 1, fallback_reason: '工具权限约束',
    }} />);
    expect(html).toContain('已回退为普通蜂群');
    expect(html).toContain('工具权限约束');
  });

  it('does not invent a member count when the runtime has not reported one', () => {
    const html = renderToString(() => <SwarmRunSummary metadata={{ scheduler_mode: 'swarm' }} />);
    expect(html).not.toContain('蜂群实际参与');
  });
});
