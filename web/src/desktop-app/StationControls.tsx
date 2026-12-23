import { Show } from 'solid-js';
import RunningActions from '../components/composer/RunningActions';
import { request, target, uid, type Guide, type View, type Workbench } from './workbench';

type Decision = { request_id: string; status: string; state: string; mode: Guide['mode'] };
export function createStationControls(h: Workbench, busy: () => boolean, attachments: () => number) {
  const editor = () => h.editor()!;
  const item = () => editor()?.guide;
  const turn = () => h.view()?.detail.controls?.turn;
  const blocked = () => busy() || !!editor().stopping || !!editor().conflict;
  const reason = () => !turn() ? '等待本站确认当前回合' :
    !h.view()?.detail.controls?.guidance ? '本站未开放追加指导' :
      attachments() ? '追加只接收文字，请先移除附件' : item() ? '请先处理暂存的指导' : undefined;
  function stage(mode: Guide['mode'] = 'steer') {
    const v = h.view(), id = turn();
    if (!v || !h.isView(v) || !id || blocked() || reason() || !editor().text.trim()) return;
    const guide: Guide = { id: uid(), turn: id, text: editor().text, mode, status: 'staged' };
    h.replace(v, { guide, text: '', dirty: !!editor().base.text, hint: '' });
    if (mode === 'queue') void submit(v, guide);
  }
  function guard(v: View, id: string) {
    return h.editOf(v)?.guide?.id === id;
  }
  function settle(v: View, guide: Guide, result: Decision) {
    if (!guard(v, guide.id)) return;
    if (result.status !== 'accepted' || result.request_id !== guide.id) throw Error();
    const failed = ['failed', 'cancelled', 'superseded'].includes(result.state);
    h.replace(v, { guide: undefined, hint: failed ? '本次指导未生效' :
      result.mode === 'queue' ? '已排到下一轮' : result.state === 'applied' ? '已应用追加指导' : '本站已收到指导' });
  }
  async function check(v: View, guide: Guide) {
    if (!guard(v, guide.id) || !h.isView(v) || h.reconnecting()) return;
    try {
      settle(v, guide, await request<Decision>(v.site, { action: 'guide_status', ...target(v.detail), request_id: guide.id }));
    } catch (e) {
      if (!guard(v, guide.id)) return;
      h.replace(v, { guide: { ...guide, status: 'unknown' }, hint: '尚未确认是否收到，请核对原指导。' });
      if ([401,403].includes((e as { status?: number }).status || 0)) h.fail(v.site, e);
    }
  }
  async function submit(v: View, guide: Guide) {
    if (!guard(v, guide.id) || guide.status !== 'staged' || !h.isView(v) || blocked() ||
        !v.detail.controls?.guidance || guide.turn !== turn()) return;
    h.replace(v, { guide: { ...guide, status: 'sending' }, hint: '' });
    try {
      const ack = await request<Decision>(v.site, { action: 'guide', ...target(v.detail),
        mode: guide.mode, turn: guide.turn, message: guide.text, request_id: guide.id });
      settle(v, guide, ack);
    } catch (error) {
      if (!guard(v, guide.id)) return;
      const status = (error as { status?: number }).status;
      if (status === 401 || status === 403) { h.fail(v.site, error); return; }
      if (status && [404,409,413,422].includes(status)) {
        h.replace(v, { guide, hint: '本站未接受，请核对原文和回合。' });
      } else {
        const pending: Guide = { ...guide, status: 'unknown' };
        h.replace(v, { guide: pending });
        await check(v, pending);
      }
    }
    await h.read(v);
  }
  async function stop() {
    const v = h.view(), token = turn();
    if (!v || !h.isView(v) || busy() || !token || editor().stopping) return;
    h.replace(v, { stopping: token, hint: '' });
    try {
      await request(v.site, { action: 'stop', ...target(v.detail), turn: token });
      if (h.editOf(v)?.stopping === token) h.replace(v, { hint: '已请求停止当前回合' });
    } catch (e) {
      if (h.editOf(v)?.stopping === token) h.replace(v, { stopping: undefined, hint: '停止结果待核对，请查看回合状态。' });
      if ([401,403].includes((e as { status?: number }).status || 0)) h.fail(v.site, e);
    }
    await h.read(v);
  }

  const Actions = () => <RunningActions compact empty={!editor().text.trim()}
    cancelling={!!editor().stopping} reason={reason()} sideReason="本站未开放独立侧聊"
    busy={blocked() || !!reason()} queueDisabled={blocked() || !!reason()}
    stopReason={busy() || !turn() ? '正在核对回合' : undefined}
    cancel={() => void stop()} queue={() => stage('queue')}/>;
  const Staged = () => <Show when={item()}>{g => {
    const sent = () => g().status !== 'staged';
    const stale = () => !turn() || g().turn !== turn() || !h.view()?.detail.controls?.guidance;
    return <div data-guidance-staging class="wb-review wb-row" aria-label="待确认的追加指导">
      <small>{sent() ? g().status === 'sending' ? '发送中' : '待核实' : stale() ? '原回合已结束' : '暂存 · 未发送'}</small>
      <span class="wb-fill truncate" title={g().text}>{g().text}</span>
      <Show when={!sent() && !stale()}>
        <button type="button" class="wb-confirm" disabled={blocked()} onClick={() => void submit(h.view()!, g())}>
          {g().mode === 'queue' ? '排队' : '追加'}
        </button>
      </Show>
      <Show when={g().status === 'unknown'}>
        <button type="button" class="wb-link" disabled={busy()} onClick={() => void check(h.view()!, g())}>查原回执</button>
      </Show>
      <button type="button" class="wb-link" disabled={busy() || g().status === 'sending' || !!editor().text.trim()}
        onClick={() => h.replace(h.view()!, { text: g().text, dirty: true, guide: undefined, hint: '' })}>退回编辑</button>
      <button type="button" class="wb-link" disabled={g().status === 'sending'} onClick={() => h.replace(h.view()!, { guide: undefined })}>
        移除
      </button>
    </div>;
  }}</Show>;
  return { stage, Actions, Staged };
}
