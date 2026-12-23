import { createEffect, createMemo, createSignal, For, onCleanup, Show } from 'solid-js';
import { getTurnModelCalls, type TurnModelCall } from '../api/sessions';
import { sessionStore } from '../stores/session';
import { sessionWorkspaceId } from '../utils/sessionRuntimeNotices';

function time(ms: number | null) {
  if (ms == null) return '未知';
  return ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(2)} s`;
}

function status(call: TurnModelCall, running: boolean) {
  if (call.status === 'requested') return running ? '已请求' : '未记录结束状态';
  if (call.status === 'completed') return '已完成';
  if (call.error_type === 'CancelledError') return '已取消';
  return call.error_type ? `失败（${call.error_type}）` : '失败';
}

export function ModelCallList(props: { calls: TurnModelCall[]; running: boolean }) {
  return <Show when={props.calls.length} fallback={<p>{props.running
    ? '等待本轮调用记录…' : '本轮暂无可核对的调用记录，首次响应和重试次数未知。'}</p>}>
    <ol class="divide-y divide-current/10">
      <For each={props.calls}>{(call, index) => <li class="py-2">
        <div class="flex flex-wrap items-baseline gap-x-2">
          <strong>第 {index() + 1} 次</strong>
          <span class="min-w-0 [overflow-wrap:anywhere]">{call.reported_model || call.requested_model || call.provider || '未知模型'}
            {call.requested_model && !call.reported_model ? '（请求模型）' : ''}</span>
          <span classList={{ 'text-[var(--tcode-danger)]': call.status === 'failed' }}>{status(call, props.running)}</span>
        </div>
        <div class="mt-1 flex flex-wrap gap-x-4 tabular-nums">
          <span>首次响应 {time(call.first_response_ms)}</span>
          <span>调用耗时 {time(call.elapsed_ms)}</span>
          <span>客户端重试 {call.retry_count == null ? '未知' : `${call.retry_count} 次`}</span>
        </div>
      </li>}</For>
    </ol>
    <p class="mt-1 opacity-80">首次响应按客户端收到首个模型事件或完整响应计时。多次调用分别计时，重试仅统计客户端可确认的次数。</p>
  </Show>;
}

// Mounted only inside the open disclosure. Don't repeatedly read event logs for collapsed turns.
export type CallReader = (messageId: string, signal: AbortSignal) => Promise<TurnModelCall[]>;

export function ModelCallDetails(props: { messageId: string; running: boolean; read?: CallReader }) {
  const [calls, setCalls] = createSignal<TurnModelCall[]>();
  const [failed, setFailed] = createSignal(false);
  const [refresh, setRefresh] = createSignal(0);
  const workspaceId = createMemo(() => props.read ? '' : sessionWorkspaceId(sessionStore.currentSession()));
  createEffect(() => {
    refresh();
    const sid = props.read ? '' : sessionStore.currentSessionId();
    const wid = workspaceId();
    const mid = props.messageId;
    const live = props.running;
    setCalls(undefined);
    setFailed(false);
    if ((!props.read && (!sid || !wid)) || !mid) { setFailed(true); return; }
    const controller = new AbortController();
    let timer: number | undefined;
    const load = async () => {
      try {
        const result = await (props.read ? props.read(mid, controller.signal)
          : getTurnModelCalls(sid!, wid!, mid, controller.signal));
        if (controller.signal.aborted) return;
        setCalls(result);
        if (live) timer = window.setTimeout(load, 4000);
      } catch {
        if (!controller.signal.aborted) setFailed(true);
      }
    };
    void load();
    onCleanup(() => { controller.abort(); window.clearTimeout(timer); });
  });
  return <div class="process-scroll max-h-[min(25rem,60vh)] overflow-y-auto text-xs leading-5"
    role="region" aria-label="本轮模型调用" tabIndex={0}>
    <Show when={!failed()} fallback={<p>暂时无法读取调用记录。
      <button type="button" class="underline" onClick={() => setRefresh(n => n + 1)}>重新读取</button></p>}>
      <Show when={calls()} fallback={<span>正在读取调用记录…</span>}>
        {items => <ModelCallList calls={items()} running={props.running} />}
      </Show>
    </Show>
  </div>;
}
