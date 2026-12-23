import { Show } from 'solid-js';

export default function RunningActions(props: {
  compact?: boolean; empty: boolean; goal?: boolean;
  busy: boolean; asking?: boolean; queueDisabled: boolean; cancelling: boolean;
  reason?: string; stopReason?: string; sideReason?: string;
  ask?: () => void; queue: () => void; cancel: () => void;
}) {
  return (
    <div class="flex flex-wrap items-center gap-2">
      <button
        type="submit"
        disabled={
          props.busy
          || props.empty || !!props.reason
        }
        class={`inline-flex items-center justify-center gap-2 rounded-full border border-[#38bdf8]/28 bg-[#38bdf8]/12 font-semibold text-[#8ed5ff] disabled:opacity-50 ${props.compact ? 'px-3 py-2 text-xs' : 'px-4 py-2.5 text-sm'}`}
        aria-description={props.reason} title={props.reason || (props.goal ? '指导保存到当前目标，在下一轮接收' : '先暂存到输入框上方，确认后追加')}
      >
        <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor" class={props.compact ? 'h-3.5 w-3.5' : 'h-4 w-4'}>
          <path d="M2.01 21 23 12 2.01 3 2 10l15 2-15 2z" />
        </svg>
        {props.goal ? '发送指导' : props.compact ? '暂存' : '暂存指导'}
      </button>
      <Show when={!props.goal}>
      <button
        type="button"
        onClick={() => {
          props.ask?.();
        }}
        disabled={props.asking || props.empty || !props.ask} aria-description={props.sideReason}
        class={`inline-flex items-center justify-center rounded-full border border-[#7b61ff]/28 bg-[#7b61ff]/12 font-semibold text-[#d8ceff] disabled:opacity-50 ${props.compact ? 'px-3 py-2 text-xs' : 'px-4 py-2.5 text-sm'}`}
        title={props.sideReason || "主任务继续运行，这条消息走旁路子会话"}
      >
        {props.asking ? '发送中…' : '单独提问'}
      </button>
      <button
        type="button"
        onClick={() => {
          props.queue();
        }}
        disabled={props.queueDisabled || props.empty} aria-description={props.reason}
        class={`inline-flex items-center justify-center gap-2 rounded-full border border-[#f1a02b]/28 bg-[#f1a02b]/12 font-semibold text-[#ffe1b3] disabled:opacity-50 ${props.compact ? 'px-3 py-2 text-xs' : 'px-4 py-2.5 text-sm'}`}
        title={props.reason || "明确作为下一轮消息执行"}
      >
        <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor" class={props.compact ? 'h-3.5 w-3.5' : 'h-4 w-4'}>
          <path d="M19 11H13V5h-2v6H5v2h6v6h2v-6h6z" />
        </svg>
        {props.compact ? '排队' : '排到下一轮'}
      </button>
      <button
        type="button"
        onClick={props.cancel}
        disabled={props.cancelling || !!props.stopReason} aria-description={props.stopReason}
        aria-busy={props.cancelling}
        class={`inline-flex items-center justify-center gap-2 rounded-full border border-[#ff9c96]/28 bg-[#ff9c96]/12 font-semibold text-[#ffd0cb] ${props.compact ? 'px-3 py-2 text-xs' : 'px-4 py-2.5 text-sm'}`}
        title={props.stopReason || (props.cancelling ? '正在向后端发送中止请求' : '中止当前回合及其执行中的工作')}
      >
        <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor" class={props.compact ? 'h-3.5 w-3.5' : 'h-4 w-4'}>
          <path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm5 11H7v-2h10v2z" />
        </svg>
        {props.cancelling ? '正在中止…' : props.compact ? '停止' : '停止当前回合'}
      </button>
      </Show>
    </div>
  );
}
