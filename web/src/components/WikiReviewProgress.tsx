import { createSignal, onCleanup, onMount, Show } from 'solid-js';
import type { WikiJob } from '../api/paperWiki';
import { confirmAction } from './FeedbackDialog';

export function confirmAgentReview(scope: string, mode: 'assist'|'auto'|'process'|'identity'|'delegate' = 'assist') {
  if (mode === 'delegate') return confirmAction(
    scope + '。核实后逐条写入 Wiki，未核实的不入库。可停止，也可整批撤销。\n原文片段会交给当前模型，可能消耗模型额度。', {
      title:'让 Agent 审核并入库？', tone:'warning', confirmLabel:'开始审核并入库',
    });
  const auto = mode === 'auto', process = mode === 'process', identity = mode === 'identity';
  const title = auto ? '审核并自动入库？' : process ? '让 Agent 修订待审稿？' :
    identity ? '请 Agent 判断是否为同一条目？' : '开始 Agent 审核？';
  const effect = auto ? '授权类型中，全部结论均为低风险的新条目将直接写入 Wiki。' :
    process ? '可能修改待审稿，不会写入正式 Wiki。' :
    identity ? '只给出建议，不会合并条目。' : '只给出判断，不会自动入库。';
  return confirmAction(scope + '。' + effect + '\n会将相关内容交给当前模型，可能包含原文片段并消耗模型额度。', {
    title, tone:auto ? 'danger' : 'warning',
    confirmLabel:auto ? '审核并自动入库' : process ? '开始处理' : identity ? '开始判断' : '开始审核',
  });
}

function elapsed(now: number, start: string) {
  const seconds = Math.max(0, Math.floor((now - Date.parse(start)) / 1000)) || 0;
  return Math.floor(seconds / 60) + ':' + String(seconds % 60).padStart(2, '0');
}

export function reviewLabel(job: WikiJob) {
  const live = job.result?.live;
  if (job.status === 'completed') {
    if (job.payload.delegated) return job.message;
    if (job.payload.processing) return '已处理';
    return job.result?.partial ? (job.result.remaining ? '未审 ' + job.result.remaining + ' 条' : '部分已审核') : '已审核';
  }
  if (job.status === 'queued') return '排队中';
  if (job.status !== 'running') return job.result?.stopped ? '已停止' : '审核中断';
  if (!live) return job.payload.processing ? '处理中' : '审核中';
  if (live.phase==='publish') return '已入库 ' + (live.published ?? 0) + ' 条';
  return '剩余 ' + live.remaining + (job.payload.processing || live.phase==='resolve' ? ' 组' : ' 条');
}

/** Wall time is local; counts and stage only change on a server checkpoint. */
export default function WikiReviewProgress(props: {
  job: WikiJob; stale: boolean; stopping: boolean; onStop: () => void;
}) {
  const [now, setNow] = createSignal(Date.now());
  onMount(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    onCleanup(() => window.clearInterval(timer));
  });
  const live = () => props.job.result?.live;
  const processing = () => !!props.job.payload.processing || live()?.phase==='resolve';
  const publishing = () => live()?.phase==='publish';
  const locked = () => props.job.progress >= (props.job.payload.processing ? .9 : 1);
  const label = () => publishing() ? '写入 Wiki' : processing() ? '核对疑点' : props.job.payload.operation_index != null ? '当前条目' :
    props.job.payload.auto ? '审核并自动入库' : 'Agent 审核';
  const phase = () => {
    const batch = live();
    if (props.stale) return '进度同步中断，正在重连';
    if (props.stopping) return '正在停止…';
    if (props.job.status==='queued') return '排队中';
    if (batch?.phase==='publish') return batch.remaining ? '剩余 '+batch.remaining+' 条' : '整理记录';
    if (batch?.phase==='resolve') return (batch.retry?'连接中断，正在重试':now()-Date.parse(props.job.updated_at)>30000?'模型响应较慢':'核对疑点') +
      ' · 第 '+batch.batch+'/'+batch.batches+' 组';
    if (!batch || processing()) return props.job.message;
    const slow = now() - Date.parse(props.job.updated_at) > 30000;
    return (batch.retry ? '正在重试' : slow ? '模型响应较慢' : '等待模型') + ' · 第 ' + batch.batch + '/' + batch.batches +
      ' 批' + (batch.missing ? ' · ' + batch.missing + ' 条待重试' : '');
  };
  return <section class="wr-live" aria-label={label()}>
    <div class="wr-live-body">
      <div class="wr-live-title" role="status" aria-atomic="true">
        <strong>{live() ? (props.job.payload.auto ? '自动入库 · ' : props.job.payload.operation_index != null ? '本条目 · ' : '') + reviewLabel(props.job) : label()}</strong>
        <Show when={live()}>{data => <span>{publishing() ? '未采纳 '+(data().held ?? 0)+' 条'+
          (data().ignored?' · 已忽略 '+data().ignored+' 条':'')+
          (data().already_present?' · 已有收录 '+data().already_present+' 条':'') :
          (processing() ? '已处理 ' : '已审 ')+data().reviewed+'/'+data().total}</span>}</Show>
        <span class="wr-live-phase" data-delayed={props.stale}>{phase()}</span>
      </div>
    <Show when={live()} fallback={<progress aria-label={label()+'进度'} />}>
        {data => <progress aria-label={label()+'进度'} max={data().total || 1} value={data().reviewed} />}
      </Show>
    </div>
    <span class="wr-live-clock" aria-label="已用时间">{elapsed(now(),props.job.created_at)}</span>
    <Show when={!locked()}>
      <button type="button" disabled={props.stopping} onClick={props.onStop}
        data-hint={props.job.payload.delegated ? '停止后保留已入库的结论，剩余内容可继续处理' : '停止本次任务，保留已完成的结果'}
        aria-label={processing() ? '停止处理' : '停止审核'}>停止</button>
    </Show>
  </section>;
}
