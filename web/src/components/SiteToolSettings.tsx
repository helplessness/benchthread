import { For, Show } from 'solid-js';
import type { MCPConfigServer, SiteToolPolicy } from '../api/capabilities';

type PolicySource = Pick<MCPConfigServer, 'policy_version' | 'tool_policies'>;
const MiB = 1024 ** 2;
export type ToolEdits = Record<string, SiteToolPolicy>;

export function toolChanges(server: PolicySource | undefined, edits: ToolEdits) {
  const changed = Object.entries(edits).filter(([name, policy]) => {
    const was = server?.tool_policies?.[name];
    return !was || was.paused !== policy.paused || was.integrations !== policy.integrations
      || was.output_budget?.members !== policy.output_budget?.members || was.output_budget?.bytes !== policy.output_budget?.bytes;
  });
  if (!changed.length) return {};
  if (!server?.policy_version) throw new Error('请刷新工具列表后再编辑');
  for (const [name, policy] of changed) {
    const budget = policy.output_budget;
    if (budget && (!Number.isInteger(budget.members) || budget.members < 1 || budget.members > 1024
      || !Number.isInteger(budget.bytes) || budget.bytes < 1 || budget.bytes > 500 * MiB)) {
      throw new Error(name + ' 的文件数应为 1 至 1,024，总大小应大于 0 且不超过 500 MiB');
    }
  }
  return { policy_version: server.policy_version, tool_policies: Object.fromEntries(changed) };
}

export default function SiteToolSettings(props: {
  server: PolicySource;
  edits: ToolEdits;
  onEdit: (edits: ToolEdits) => void;
}) {
  return <For each={Object.keys(props.server.tool_policies ?? {})}>{name => {
    const saved = props.server.tool_policies![name];
    const current = () => Object.prototype.hasOwnProperty.call(props.edits, name) ? props.edits[name] : saved;
    const update = (values: Partial<SiteToolPolicy>) => {
      const { paused, integrations, output_budget } = current();
      props.onEdit({ ...props.edits, [name]: { paused, integrations, output_budget, ...values } });
    };
    const budget = () => current().output_budget;
    return <details class="site-tool-settings">
      <summary>{name} <small>{current().paused ? '已暂停接单' : '接收新任务'}{current().integrations ? ' · 可授权应用' : ''}</small></summary>
      <label class="settings-toggle">
        <span><b>接收新任务</b><small>暂停后，已提交的任务仍可运行和查看。</small></span>
        <input type="checkbox" checked={!current().paused} onChange={e => update({ paused: !e.currentTarget.checked })} /><i aria-hidden="true" />
      </label>
      <label class="settings-toggle">
        <span><b>允许成员授权第三方应用</b><small>关闭后，原有应用需重新授权。</small></span>
        <input type="checkbox" checked={current().integrations} onChange={e => update({ integrations: e.currentTarget.checked })} /><i aria-hidden="true" />
      </label>
      <Show when={saved.file_output}>
        <label class="settings-toggle">
          <span><b>自定义结果文件上限</b><small>按单次任务计算，关闭后使用站点默认值。</small></span>
          <input type="checkbox" checked={!!budget()} onChange={e => update({
            output_budget: e.currentTarget.checked ? (saved.output_budget ?? { members: 0, bytes: 0 }) : null,
          })} /><i aria-hidden="true" />
        </label>
        <Show when={budget()}>
          <div class="mcp-form-grid">
            <label>最多文件数<input type="number" min="1" max="1024" step="1" placeholder="1 – 1024"
              value={budget()!.members || ''} onInput={e => update({ output_budget: {
                ...budget()!, members: Number(e.currentTarget.value),
              } })} /></label>
            <label>总大小上限（MiB）<input type="number" min="0" max="500" step="any" placeholder="最多 500"
              value={budget()!.bytes / MiB || ''} onInput={e => update({ output_budget: {
                ...budget()!, bytes: Math.round(Number(e.currentTarget.value) * MiB),
              } })} /></label>
          </div>
        </Show>
      </Show>
    </details>;
  }}</For>;
}
