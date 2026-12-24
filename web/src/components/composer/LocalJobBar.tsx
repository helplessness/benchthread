import { createEffect, createMemo, createSignal, For, on, onCleanup, Show } from 'solid-js';
import { computeSites, handoff, handoffText, jobStatus, type Location } from '../../api/compute';
import {
  connections,
  deadline,
  live,
  readLink,
  unlink,
  type Card,
  type Link,
} from '../../api/localCompute';
import { sendMessage } from '../../api/client';
import { QueueDialog } from '../PanelToolbar';
import SiteFiles from '../SiteFiles';
import '../LocalCompute.css';

type Props = {
  workspace: string;
  session: string;
  disabled: boolean;
  model: string;
  siteModel: boolean;
};

// Keep only the pointer in local storage. A card, including its action proof, lives for
// one active connection and one source conversation. Visiting it never downloads files.
export default function LocalJobBar(p: Props) {
  const [links, list] = createSignal<Link[]>([]);
  const [current, select] = createSignal('');
  const [card, show] = createSignal<Card>();
  const [location, station] = createSignal<Location>();
  const [changed, invalidate] = createSignal(0);
  const [busy, working] = createSignal(false);
  const [confirm, ask] = createSignal<'remove' | 'next'>();
  const [warning, warn] = createSignal('');
  const [checked, tick] = createSignal(0);
  const [now, clock] = createSignal(Date.now());
  const context = () => ({ workspace_id: p.workspace, session_id: p.session });
  const refresh = () => invalidate((n) => n + 1);
  const chosen = () => links().find((l) => l.reference === current());
  const stale = () => !checked() || now() < checked() || now() - checked() > 9000;
  const hint = () => handoffText(handoff(card()?.job, { stale: stale(), later: card()?.later }, now()));
  const canContinue = () => !p.disabled && !p.siteModel && !!p.model && !!card()?.proof;
  let control: AbortController;
  const scope = createMemo(() => JSON.stringify(context()));
  createEffect(on(scope, () => select('')));
  createEffect(
    on([scope, current, changed], () => {
      const source = context();
      const controller = (control = new AbortController());
      const { signal } = controller;
      list([]);
      station();
      show();
      ask();
      warn('');
      tick(0);
      working(false);
      const visible = () => refresh();
      window.addEventListener('tcode:site-connections', refresh);
      document.addEventListener('visibilitychange', visible);
      let timer: number | undefined;
      let watch: number | undefined;
      onCleanup(() => {
        window.removeEventListener('tcode:site-connections', refresh);
        document.removeEventListener('visibilitychange', visible);
        controller.abort();
        window.clearTimeout(timer);
        window.clearInterval(watch);
      });
      if (document.hidden) return;
      async function load() {
        const rows = await connections(source, signal);
        if (signal.aborted || !rows.links.length) return;
        if (!rows.links.some((row) => row.reference === current())) {
          select(rows.links[0].reference);
          return;
        }
        list(rows.links);
        const link = chosen();
        if (!link?.target) return;
        const sites = await computeSites(true, signal);
        if (signal.aborted) return;
        const site = sites.find((s) => s.site === link.target?.site && s.binding === link.target.binding);
        if (!site) return;
        station(site);
        async function check() {
          const next = await readLink(source, link!, signal, card()?.job);
          if (signal.aborted) return;
          if (next.job.instance_id !== site!.instance) throw Error();
          if (next.proof !== card()?.proof) ask();
          const time = Date.now();
          clock(time);
          tick(time);
          show(next);
          if (live(next.job)) timer = window.setTimeout(() => void check().catch(failed), 2500);
          else window.clearInterval(watch);
        }
        await check();
        if (!signal.aborted && card() && live(card()!.job))
          watch = window.setInterval(() => clock(Date.now()), 1000);
      }
      function failed() {
        if (!signal.aborted) {
          tick(0);
          show();
          ask();
          warn(handoffText('unknown'));
        }
      }
      void load().catch(failed);
    })
  );
  const [result, setResult] = createSignal(false);
  createEffect(on([scope, current, () => location()?.binding], () => setResult(false)));
  async function act() {
    const link = chosen(),
      row = card(),
      kind = confirm(),
      { signal } = control;
    if (!link?.target || !row || !kind || busy() || signal.aborted) return;
    if (kind === 'next' && !canContinue()) return;
    working(true);
    ask();
    warn('');
    try {
      if (kind === 'remove') {
        await unlink(context(), link, signal);
      } else {
        await sendMessage('继续此任务。', {
          model: p.model,
          runtime_id: 'tcode-native',
          async_continuation_id: link.reference,
          site_task_proof: row.proof,
          request_id: crypto.randomUUID(),
        });
      }
      if (!signal.aborted) refresh();
    } catch {
      if (!signal.aborted) warn('操作待核实，请刷新原任务。');
    } finally {
      if (!signal.aborted) working(false);
    }
  }
  return (
    <Show when={links().length}>
      <section class="local-compute" aria-label="本会话的站点任务">
        <div class="lc-line">
          <Show when={links().length > 1}>
            <select
              aria-label="切换关联任务"
              value={current()}
              disabled={busy()}
              onChange={(e) => select(e.currentTarget.value)}
            >
              <For each={links()}>
                {(v, i) => <option value={v.reference}>任务 {links().length - i()}</option>}
              </For>
            </select>
          </Show>
          <strong>
            <bdi>{location()?.label || '已关联任务'}</bdi>
          </strong>
          <span class="lc-caption" role="status">
            {warning() ||
              (!chosen()?.target
                ? '请用原站点账号查看'
                : !card()
                  ? '正在核对任务…'
                  : hint() || jobStatus(card()!.job))}
            <Show when={!warning() && card()?.continuation === 'continued'}> · 已继续</Show>
            <Show when={!warning() && card()?.continuation === 'review'}> · 已领取，待核实</Show>
          </span>
          <Show when={card() && live(card()!.job) && deadline(card()!.job)}>{time =>
            <small>期限 {new Date(time()).toLocaleString()}</small>}
          </Show>
          <Show when={!warning() && location() && card()?.job.artifact?.ref}>
            <button type="button" disabled={busy()} onClick={() => setResult(true)}>查看结果文件</button>
            <Show when={result()}>
              <QueueDialog label="任务结果" detail onClose={() => setResult(false)}>
                <SiteFiles desktop sites={[location()!]} workspace={p.workspace} result={card()!.job.artifact!.ref}
                  fromJob leave={() => setResult(false)}/>
              </QueueDialog>
            </Show>
          </Show>
          <Show when={warning()}>
            <button type="button" disabled={busy()} onClick={refresh}>
              刷新
            </button>
          </Show>
          <Show when={card() && !confirm()}>
            <Show when={card()?.continuation === 'ready'}>
              <Show when={!p.siteModel} fallback={<small>切换到本机模型后可继续</small>}>
                <button
                  type="button"
                  class="lc-primary"
                  disabled={busy() || !canContinue()}
                  onClick={() => ask('next')}
                >
                  继续此任务
                </button>
              </Show>
            </Show>
            <button type="button" class="lc-muted" disabled={busy()} onClick={() => ask('remove')}>
              解除关联
            </button>
          </Show>
        </div>
        <Show when={confirm()}>
          <div class="lc-line lc-end">
            <small>
              {confirm() === 'remove'
                ? '仅移除本机会话入口，保留站点任务和已存文件。'
                : '使用本机所选模型核对原要求与文件件数，不读取结果正文，不重算。'}
            </small>
            <button type="button" onClick={() => ask()}>
              取消
            </button>
            <button
              type="button"
              class="lc-primary"
              disabled={busy() || (confirm() === 'next' && !canContinue())}
              onClick={() => void act()}
            >
              {confirm() === 'remove' ? '仅解除关联' : '确认继续'}
            </button>
          </div>
        </Show>
      </section>
    </Show>
  );
}
