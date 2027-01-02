import { Show } from 'solid-js';

const designer = (value: unknown) => value === 'opencode_go' ? 'OpenCode Go' : value === 'codex_chatgpt' ? 'Codex' : '本机模型';

type Metadata = Record<string, any>;
const schedulerLabels = new Map([
  ['supervisor', '监督式'], ['chain', '链式'], ['swarm', '群体'], ['auto_swarm_builder', '自动群体构建'],
]);
const statusLabels = new Map([
  ['completed', '已完成'], ['partial', '部分完成'], ['failed', '失败'], ['blocked', '受阻'],
  ['awaiting_input', '等待输入'], ['waiting_for_user', '等待输入'], ['cancelled', '已取消'], ['running', '运行中'],
]);

export function delegationStatusLabel(metadata?: Metadata) {
  const status = metadata?.result_status || metadata?.status;
  if (metadata?.background && status === 'running') return '已转入后台';
  return statusLabels.get(status);
}

export function delegationHeading(calls: Array<{ tool: { tool_name: string; metadata?: Metadata } }>) {
  // A background handle may be polled repeatedly. Count its latest receipt once.
  const tasks: Metadata[] = [];
  const background = new Map<string, Metadata>();
  for (const {tool} of calls) {
    const data = tool.metadata;
    if (!data || !schedulerLabels.has(data.scheduler_mode)) continue;
    if (tool.tool_name === 'task_wait' && Array.isArray(data.tasks)) {
      for (const item of data.tasks) {
        if (item?.task_id) background.set(item.task_id, {scheduler_mode: data.scheduler_mode, status: item.status});
      }
    } else if (tool.tool_name === 'task') {
      if (data.background && data.task_id) background.set(data.task_id, data);
      else tasks.push(data);
    }
  }
  tasks.push(...background.values());
  if (!tasks.length) return;
  const statuses = tasks.map(data => data.result_status || data.status);
  const failures = statuses.filter(value => value === 'failed' || value === 'blocked');
  const partial = statuses.filter(value => value === 'partial');
  const waiting = statuses.filter(value => value === 'awaiting_input' || value === 'waiting_for_user');
  const cancelled = statuses.filter(value => value === 'cancelled');
  const tone = { failed: failures.length > 0, attention: !failures.length && partial.length + waiting.length + cancelled.length > 0 };
  if (tasks.length > 1) {
    const parts = [`${tasks.length} 次委派`];
    if (failures.length) parts.push(`${failures.length} 次失败或受阻`);
    if (partial.length) parts.push(`${partial.length} 次部分完成`);
    if (waiting.length) parts.push(`${waiting.length} 次等待输入`);
    if (cancelled.length) parts.push(`${cancelled.length} 次取消`);
    return { label: parts.join(' · '), ...tone };
  }
  const data = tasks[0];
  const selected = schedulerLabels.get(data.scheduler_mode);
  const actual = schedulerLabels.get(data.effective_scheduler_mode);
  const label = actual && selected !== actual ? `${selected} → ${actual}` : selected;
  return { label: [label, delegationStatusLabel(data)].filter(Boolean).join(' · '), ...tone };
}

function count(value: unknown): number | null {
  return typeof value === 'number' && Number.isInteger(value) && value >= 0 ? value : null;
}

function members(value: unknown) {
  return Array.isArray(value) ? value.filter(name => typeof name === 'string' && name).join('、') : '';
}

export default function SwarmRunSummary(props: { metadata?: Metadata }) {
  const data = () => props.metadata || {};
  const selected = () => schedulerLabels.get(data().scheduler_mode);
  const actual = () => schedulerLabels.get(data().effective_scheduler_mode) || selected();
  const isSwarm = () => ['swarm', 'auto_swarm_builder'].includes(data().scheduler_mode);
  const total = () => count(data().participant_count);
  const fallback = () => typeof data().fallback_reason === 'string' ? data().fallback_reason : '';
  const phase = () => {
    const info = [];
    if (data().communication_rounds === 0) info.push('成员交流已关闭');
    if (data().communication_rounds_run > 0) info.push(`交流 ${data().communication_rounds_run} 轮`);
    if (data().peer_review_run) info.push('同伴复核');
    if (Number.isFinite(data().duration_seconds)) info.push(`${data().duration_seconds.toFixed(1)} 秒`);
    return info.join(' · ');
  };
  return <Show when={selected() && (total() !== null || fallback() || delegationStatusLabel(data()))}>
    <div class="border-t border-[var(--tcode-border)] px-4 py-2 text-xs leading-5 text-[var(--tcode-text-muted)]"
      aria-label={isSwarm() ? '蜂群执行摘要' : '子任务执行摘要'} data-scheduler-summary={data().effective_scheduler_mode || data().scheduler_mode}>
      <div class="flex flex-wrap items-baseline gap-x-3">
        <strong class="font-medium text-[var(--tcode-text)]">{selected()}{actual() !== selected() ? ` → ${actual()}` : ''}</strong>
        <Show when={data().team_designer === 'swarms_auto_swarm_builder' && data().team_executor === 'swarm'}>
          <span>Swarms 设计分工 · BenchThread 蜂群按权限执行</span>
        </Show>
        <Show when={['opencode_go', 'codex_chatgpt', 'local_model'].includes(String(data().team_designer)) && data().team_executor === 'swarm'}>
          <span>{designer(data().team_designer)} 设计分工 · BenchThread 蜂群按权限执行</span>
        </Show>
        <Show when={['opencode_go', 'codex_chatgpt', 'local_model'].includes(String(data().engine))}>
          <span>{designer(data().engine)} 设计分工 · 成员仅分析给定文字</span>
        </Show>
        <Show when={total() !== null}>
          <span>{isSwarm() ? '蜂群实际参与' : '实际参与'}：{total()} 个成员{isSwarm() && total() === 1 ? '（单成员执行，未发生多成员协作）' : ''}</span>
        </Show>
        <Show when={count(data().successful_count) !== null}><span>成功 {data().successful_count}</span></Show>
        <Show when={count(data().failed_count)}><span class="text-[var(--tcode-danger)]">失败 {data().failed_count}</span></Show>
        <Show when={phase()}><span>{phase()}</span></Show>
      </div>
      <Show when={members(data().failed_subagents)}>{names => <div class="break-words text-[var(--tcode-danger)]">失败成员：{names()}</div>}</Show>
      <Show when={members(data().partial_subagents)}>{names => <div>部分完成：{names()}</div>}</Show>
      <Show when={members(data().waiting_subagents)}>{names => <div>等待输入：{names()}</div>}</Show>
      <Show when={members(data().cancelled_subagents)}>{names => <div>已取消：{names()}</div>}</Show>
      <Show when={members(data().skipped_subagents)}>{names => <div>未启动：{names()}</div>}</Show>
      <Show when={data().delegated_claim_validation?.required && data().delegated_claim_validation?.valid === false}>
        <div role="status" class="text-[var(--tcode-danger)]">缺少有效的任务提交凭据，无法确认已提交。</div>
      </Show>
      <Show when={fallback()}><div role="status">{data().effective_scheduler_mode === 'swarm'
        ? '已回退为普通蜂群' : `已回退为${actual()}`}：{fallback()}</div></Show>
    </div>
  </Show>;
}
