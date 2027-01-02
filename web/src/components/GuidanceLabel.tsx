import { Show } from 'solid-js';
import type { GuidanceMode } from '../api/chat';
import { StudioGlyph } from './StudioGlyph';
import './GuidanceLabel.css';

export default function GuidanceLabel(props: { mode?: GuidanceMode; status?: string }) {
  const queued = () => props.mode === 'queue';
  const receipt = () => {
    switch (props.status) {
      case 'applied': return queued() ? '已开始处理' : '已应用';
      case 'cancelled': return '已取消';
      case 'failed': return queued() ? '处理失败' : '未应用';
      case 'superseded': return '已被替代';
    }
  };
  return <span class="guidance-label" data-mode={props.mode}>
    <Show when={props.mode} fallback="待处理">
      <StudioGlyph name={queued() ? 'scheduled' : 'steer'} size={15}/>
      {queued() ? (receipt() ? '排队消息' : '下一轮排队') : '本轮追加'}
      <Show when={receipt()}>{label => <span class="guidance-receipt">{label()}</span>}</Show>
    </Show>
  </span>;
}
