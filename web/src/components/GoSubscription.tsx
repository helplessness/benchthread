import { Show } from 'solid-js';
import { GoRecovery, type PendingGoRequest } from './GoRecovery';

export type GoSelection = {
  source?: string;
  active: boolean; locked?: boolean; model?: string; vision?: boolean; embedding?: string; decision?: string;
  protection?: 'budget' | 'confirmation'; expires?: number;
  audit?: { verified: number; reported_charge: number; allowance?: number; retired: number; sending: number; resume_at?: number | null;
    pending: PendingGoRequest[] };
};

export function GoSummary(props: { value: GoSelection; disabled?: boolean; review?: (payload: Record<string, unknown>) => Promise<void> }) {
  const value = () => props.value;
  return <Show when={value().active} fallback={
    <p>{value().source === 'paused' ? '主机已暂停模型调用。' :
      value().source === 'codex-chatgpt' ? '当前使用 Codex 的 ChatGPT 订阅。' :
      value().source?.startsWith('client-') ? '当前使用主机已授权的客户端。' : '当前使用主机的本地模型。'}</p>
  }><div class="go-summary">
    <p><strong>仅使用 Go 订阅</strong> · {value().model} · {value().vision ? '支持图片' : '仅文本'}</p>
    <p>检索向量 {value().embedding || '未启用'}　快速判断 {value().decision || '跟随主模型'}</p>
    <p>{value().protection === 'budget' ? '每次请求前核对工作区零支出预算。'
      : (value().expires || 0) * 1000 <= Date.now() ? '使用余额的确认已过期，推理已暂停。请在主机上重新确认 Use balance 已关闭。'
      : `你已确认关闭 Use balance。请于 ${new Date((value().expires || 0) * 1000).toLocaleString()} 前再次确认。`}</p>
    <Show when={value().audit}>{a => <>
      <p>已核实 {a().verified} 次订阅请求。回执报告的余额扣费合计 ${a().reported_charge}。</p>
      <Show when={a().allowance != null}>
        <p>已核实请求消耗的套餐额度折合 ${a().allowance?.toFixed(6)}。最终扣费请在 OpenCode 控制台核对。</p>
      </Show>
      <Show when={a().sending}><p>{a().sending} 次请求尚未结束。</p></Show>
      <Show when={a().resume_at}>{t => <p role="alert">Go 已限流，最早可于 {new Date(t() * 1000).toLocaleString()} 继续。</p>}</Show>
      <Show when={a().retired}><p>{a().retired} 次断线请求没有回执，原会话已隔离，未计为已核实。</p></Show>
      <GoRecovery pending={a().pending} disabled={props.disabled} review={props.review}/>
    </>}</Show>
  </div></Show>;
}
