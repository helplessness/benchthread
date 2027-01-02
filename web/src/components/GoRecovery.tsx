import { Show, createSignal } from 'solid-js';
import { confirmAction } from './FeedbackDialog';
import { useClientPlatform } from '../clientPlatform';
import ResourceList from './ResourceList';
import './GoSubscription.css';

export type PendingGoRequest = {
  id: string; created: number; kind: string; model: string; status: string;
  http_status: number | null; recovery: 'stream' | 'transport' | null;
};

export function GoRecovery(props: {
  pending: PendingGoRequest[];
  disabled?: boolean;
  review?: (payload: Record<string, unknown>) => Promise<void>;
}) {
  const [feedback, setFeedback] = createSignal('');
  const platform = useClientPlatform();
  const copy = async (item: PendingGoRequest) => {
    try {
      const details = JSON.stringify({
        request_id: item.id, created: item.created, kind: item.kind, model: item.model,
        status: item.status, http_status: item.http_status,
      });
      if (platform.copyText) {
        if (!(await platform.copyText(details)).success) throw new Error();
      } else await navigator.clipboard.writeText(details);
      setFeedback('已复制诊断信息。');
    } catch {
      setFeedback('复制失败，请检查剪贴板权限。');
    }
  };
  const retire = async (item: PendingGoRequest) => {
    if (!props.review || props.disabled || !item.recovery) return;
    const reason = item.recovery === 'stream' ? '聊天流中断' : '连接中断';
    if (!await confirmAction(
      `请先核对 OpenCode 控制台中 ${new Date(item.created * 1000).toLocaleString()} 的 ${item.model} 请求。确认${reason}且没有收到计费回执后，原会话将永久隔离。记录仍为未核实，可能已消耗额度，不会自动重发。`,
      { title: '隔离中断会话', confirmLabel: '已核对用量，确认隔离' })) return;
    await props.review({ action: 'subscription_go_retire', request_id: item.id,
      reviewed_usage: true, interrupted_stream: item.recovery === 'stream' });
  };
  return <Show when={props.pending.length}>
    <p class="model-settings-feedback" role="alert">
      {props.pending.length} 次请求待核对，Go 推理已暂停。请先核对 OpenCode 控制台中的用量。
      请逐项核对，隔离确认中断的会话。仍有异常时，订阅保持暂停。
    </p>
    <Show when={props.review}>
      <button type="button" disabled={props.disabled}
        onClick={() => void props.review?.({ action: 'subscription_refresh' })}>重新核对</button>
    </Show>
    <ResourceList label="待核对请求" each={props.pending}>{item => <div class="go-pending">
      <p>{new Date(item.created * 1000).toLocaleString()} · {item.model} · {
        item.recovery === 'stream' ? '聊天未收到回执' : item.recovery === 'transport' ? '连接未收到回执'
        : '计费或模型回执异常，无法隔离，请联系主机管理员核查'}</p>
      <button type="button" onClick={() => void copy(item)}>复制诊断信息</button>
      <Show when={props.review && item.recovery}>
        <button type="button" disabled={props.disabled} onClick={() => void retire(item)}>隔离中断会话</button>
      </Show>
    </div>}</ResourceList>
    <Show when={feedback()}><p role="status">{feedback()}</p></Show>
  </Show>;
}
