import './SourceDetails.css';
import { For, Match, Show, Switch } from 'solid-js';
import { CODEX, GO, displayTime, meterLabel, quotaText, remaining, type Identity, type SourceGrant } from './clientSources';

export function SourceMark(props: { id: string }) {
  return <span class="source-mark" data-id={props.id} aria-hidden="true">
    <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor"
      stroke-linecap="round" stroke-linejoin="round" stroke-width="1.7">
      <Switch fallback={<><path d="M4 7v10a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2Z"/><path d="m8 9 3 3-3 3m5 0h3"/></>}>
        <Match when={props.id === GO}>
          <path fill="currentColor" stroke="none" fill-rule="evenodd" d="M4 3h16v18H4V3Zm4 4v10h8V7H8Z"/>
          <path stroke="none" fill="currentColor" opacity=".5" d="M8 10h8v7H8z"/>
        </Match>
        <Match when={props.id === CODEX}>
          <path d="M4.4 15.5a5.5 5.5 0 0 1 2-9.9A6.3 6.3 0 0 1 18 7a5.8 5.8 0 0 1 .5 10.7A7.1 7.1 0 0 1 6.4 18Z"/>
          <path d="m8.2 9.5 2.6 2.5-2.6 2.5m5.4 0h2.5"/>
        </Match>
        <Match when={props.id === 'claude'}>
          <path d="m12 3 0 18M3 12h18M5.6 5.6l12.8 12.8M5.6 18.4 18.4 5.6M8.5 3.7l7 16.6m-11.8-5 16.6-6.6m-16.5.1 16.4 6.4m-11.5 5 6.6-16.5"/>
        </Match>
        <Match when={props.id === 'gemini' || props.id === 'antigravity'}>
          <path fill="currentColor" stroke="none" d="M12 1C10 9 9 10 1 12c8 2 9 3 11 11 2-8 3-9 11-11C15 10 14 9 12 1Z"/>
        </Match>
        <Match when={props.id === 'cursor'}>
          <path d="m12 2 9 5v10l-9 5-9-5V7Zm0 0v10l9 5M3 17l9-5M3 7l9 5 9-5"/>
        </Match>
        <Match when={props.id === 'local-lmstudio'}>
          <path d="m3 10 9-6 9 6-9 6-9-6Zm0 5 9 6 9-6m-9-9v7"/>
        </Match>
        <Match when={props.id === 'local-ollama' || props.id === 'local-llamacpp'}>
          <path d="M7 9C5 8 5 2 6 2s3 3 4 5h4c1-2 3-5 4-5s1 6-1 7c5 7 0 12-5 12S2 16 7 9Z"/>
          <path d="M9 12v.3m6-.3v.3M10 16l2-1 2 1m-2-1v2"/>
        </Match>
        <Match when={props.id === 'settings'}>
          <path d="M4 7h8m4 0h4M4 17h4m4 0h8"/><circle cx="14" cy="7" r="2.2"/><circle cx="10" cy="17" r="2.2"/>
        </Match>
      </Switch>
    </svg>
  </span>;
}

export function Quotas(props: { data: Identity }) {
  return <Show when={Object.keys(props.data.meters).length}>
    <div class="source-quotas" aria-label="订阅剩余额度">
      <For each={Object.entries(props.data.meters)}>{([key, meter]) => {
        const percent = remaining(meter.percent);
        return <div class="source-quota" data-low={percent < 15}>
          <div><span>{meterLabel(key, meter)}</span><strong>剩余 {quotaText(percent)}</strong></div>
          <div class="source-track" role="meter" aria-label={meterLabel(key, meter) + '剩余'}
            aria-valuemin={0} aria-valuemax={100} aria-valuenow={percent} aria-valuetext={quotaText(percent)}><i style={{width: percent + '%'}}/></div>
          <small>{displayTime(meter.resetsAt)} 重置</small>
          <Show when={meter.checked_at}>{ts=><small>{displayTime(ts())} 报告</small>}</Show>
        </div>;
      }}</For>
    </div>
  </Show>;
}

export function UsageHelp(props: {id:string; reported?:boolean}) {
  return <div class="client-usage-help">
    <Switch fallback={<span>未提供可核实的套餐额度。请在对应客户端查看用量。</span>}>
      <Match when={props.id === 'claude'}>
        <span>{props.reported ? '仅显示 Claude Code 最近报告的窗口。' : 'Claude Code 尚未报告额度窗口。'}</span>
        <a href="https://claude.ai/settings/usage" target="_blank" rel="noopener noreferrer">查看 Claude 用量 ↗</a>
      </Match>
      <Match when={props.id === 'cursor'}>
        <span>Cursor 未返回套餐余额。</span>
        <a href="https://cursor.com/dashboard/usage" target="_blank" rel="noopener noreferrer">查看 Cursor 用量 ↗</a>
      </Match>
      <Match when={props.id === 'gemini'}>Gemini 未返回套餐余量。可在已登录的 Gemini CLI 输入 <code>/stats model</code>。</Match>
    </Switch>
  </div>;
}

export function Capabilities(props: { vision: boolean; tools: boolean; translated?: boolean; window?: number | null; embedding?: string; decision?: string }) {
  return <div class="source-features">
    <span>{props.translated ? '平台审批 · 结构化工具请求' : props.tools ? '平台工具与审批' : '工具调用需实测'}</span>
    <span>{props.vision ? '支持图片' : '仅文本'}</span>
    <Show when={props.window}>{size => <span>上下文 {size().toLocaleString('zh-CN')} 令牌</span>}</Show>
    <Show when={props.embedding}><span>向量 · {props.embedding}</span></Show>
    <Show when={props.decision}><span>快速判断 · {props.decision}</span></Show>
  </div>;
}


const purpose: Record<string, string> = {chat:'对话与工具', embedding:'向量检索', decision:'快速判断'};
const money = new Intl.NumberFormat('en-US', {maximumFractionDigits: 10, style:'currency', currency:'USD'});
const amount = (n: number) => n === 0 ? '$0' : n > 0 && n < 1e-10 ? '< $0.0000000001' : money.format(n);

export function GoReceipts(props: {audit: NonNullable<SourceGrant['audit']>}) {
  const data = () => props.audit;
  return <details class="source-receipts">
    <summary>已核实 {data().verified} 次请求 · 余额扣费 {amount(data().reported_charge)}</summary>
    <div class="receipt-note">本机当前账号累计记录，与上方订阅重置周期不同。
      <Show when={data().allowance != null}>套餐用量折合 {amount(data().allowance!)}。</Show>
      最终账单以 OpenCode 控制台为准。</div>
    <Show when={data().models?.length}>
      <table aria-label="Go 模型用量明细">
        <thead><tr><th>模型</th><th>请求</th><th>Token</th><th>套餐用量折合</th></tr></thead>
        <tbody><For each={data().models}>{m =>
          <tr><th scope="row">{m.model}<small>{purpose[m.kind] || '其他'}</small></th>
            <td>{m.verified.toLocaleString()}</td><td>{m.tokens?.toLocaleString() ?? '—'}</td><td>{amount(m.allowance)}</td></tr>
        }</For></tbody>
      </table>
    </Show>
    <div class="receipt-note">进行中 {data().sending} 次，已隔离 {data().retired} 次。表中仅含已核实的回执。</div>
  </details>;
}
