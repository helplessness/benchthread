import { createEffect, createMemo, createSignal, createUniqueId, For, onCleanup, onMount, Show } from 'solid-js';
import { accountLabel, allowanceNotice, displayTime, GO, meterSummary, quotaText, remaining } from './clientSources';
import { due, expired, grantClock, hasAllowance, modelRequest, pauseReason, readLive, setGrantClock,
  subscriptionUsage, type UsageAccount } from './subscriptionSnapshot';
import { Quotas, SourceMark, UsageHelp } from './SourceDetails';
import WikiReviewPager from '../components/WikiReviewPager';
import { createSubscriptionPages, subscriptionsPerPage } from './subscriptionPages';
import './SubscriptionUsage.css';

const marks = new Set([GO, 'codex-chatgpt', 'claude', 'gemini', 'antigravity', 'cursor']);

function UsageMark(props: { account: UsageAccount }) {
  const initials = () => Array.from(props.account.name.trim()).slice(0,2).join('').toUpperCase();
  return <Show when={marks.has(props.account.id)} fallback={<span class="source-mark" aria-hidden="true">{initials()}</span>}>
    <SourceMark id={props.account.id}/>
  </Show>;
}

function UsageGauge(props: {
  account: UsageAccount; current: boolean; issue?: string;
  open: boolean; dialog: string; show: (button: HTMLButtonElement) => void;
}) {
  const grant = () => props.account.grant;
  const stop = () => pauseReason(grant(), grantClock());
  const summary = createMemo(() => meterSummary(grant()));
  const title = () => [
    props.account.name + ' 订阅额度', props.current ? '使用中' : '上次记录', stop(), props.issue && '待核对',
    summary().map(item => item.label + '剩余 ' + quotaText(item.value)).join(' · ') || '未提供额度',
  ].filter(Boolean).join(' · ');
  // Keep each period on the same line as the numbers change.
  const bars = createMemo(() => Object.values(grant().meters).map(m => remaining(m.percent)));
  return <button type="button" class="bt-usage-toggle" data-source={props.account.id}
    aria-label={title()} data-hint={title()} aria-current={props.current ? 'true' : undefined}
    data-attention={!!stop() || !!props.issue || (summary()[0]?.value ?? 100) < 15}
    aria-haspopup="dialog" aria-expanded={props.open} aria-controls={props.dialog} popovertarget={props.dialog}
    onClick={event => { event.preventDefault(); props.show(event.currentTarget); }}>
    <UsageMark account={props.account}/>
    <span class="bt-usage-gauge" aria-hidden="true">
      <Show when={!stop() && !props.issue} fallback={<b>{summary()[0]?.value === 0 ? '0%' : '!'}</b>}>
        <Show when={bars().length} fallback={<span>—</span>}>
          <For each={bars().slice(0,4)}>{value =>
            <span class="bt-usage-track" data-low={value < 15}><i style={{width:value + '%'}}/></span>
          }</For>
        </Show>
      </Show>
    </span>
  </button>;
}

type Props = { onManage: () => void; ready: (show?: () => boolean) => void };

export default function SubscriptionUsage(props: Props) {
  const group = createUniqueId();
  const dialog = createUniqueId();
  const [selected, setSelected] = createSignal('');
  const [loading, setLoading] = createSignal(false);
  const [failure, setFailure] = createSignal('');
  const accounts = () => subscriptionUsage()?.accounts || [];
  const current = () => subscriptionUsage()?.grant?.id;
  const pages = createSubscriptionPages(() => accounts().map(a => a.id));
  const account = (id: string) => accounts().find(a => a.id === id);
  const inspecting = () => account(selected());
  const live = () => selected() === current();
  const issue = () => failure() || (live() && subscriptionUsage()?.issue);
  let row!: HTMLDivElement, panel!: HTMLDivElement;
  let anchor: HTMLButtonElement | undefined;
  let serial = 0;
  const position = () => {
    if (!panel?.matches(':popover-open') || !anchor) return;
    const edge = anchor.getBoundingClientRect();
    panel.style.bottom = window.innerHeight - edge.top + 7 + 'px';
    panel.style.maxHeight = Math.max(0, edge.top - 15) + 'px';
    panel.style.left = Math.max(8, Math.min(edge.left + edge.width / 2 - panel.offsetWidth / 2, window.innerWidth - panel.offsetWidth - 8)) + 'px';
  };
  const close = (restore = false) => {
    if (panel?.matches(':popover-open')) panel.hidePopover();
    if (restore) anchor?.focus({preventScroll:true});
    anchor = undefined;
    ++serial;
    setSelected('');
    setFailure('');
    setLoading(false);
  };
  const manage = () => { close(); props.onManage(); };
  const refresh = async (force: boolean) => {
    const id = selected();
    const revision = subscriptionUsage()?.revision;
    if (loading() || !id || !live()) return;
    const token = ++serial;
    setLoading(true); setFailure('');
    try {
      const state = (await modelRequest({action:'list'})).subscriptions;
      if (token !== serial || !state || state.revision !== revision || state.selected !== id) return;
      const saved = state.grants[id];
      if (saved && hasAllowance(id) && !expired(saved) && (force || due(saved))) await readLive(state);
    } catch {
      if (token === serial) setFailure('暂时无法核对额度，显示上次记录。');
    } finally {
      if (token === serial) setLoading(false);
    }
  };
  const show = (button?: HTMLButtonElement | null) => {
    const id = button?.dataset.source;
    const item = id && account(id);
    if (!button || !item || !button.getClientRects().length) return false;
    if (anchor === button && panel.matches(':popover-open')) {
      close(true);
      return true;
    }
    ++serial;
    setLoading(false);
    setFailure('');
    setGrantClock(Date.now());
    anchor = button;
    setSelected(item.id);
    if (!panel.matches(':popover-open')) panel.showPopover();
    position();
    panel.scrollTop = 0;
    panel.querySelector('button')?.focus({preventScroll:true});
    // Inspecting a different account must never switch sources or start its CLI.
    if (live() && !expired(item.grant) && (due(item.grant) || item.grant.protection === 'client')) void refresh(false);
    return true;
  };
  let previous = subscriptionUsage()?.revision;
  createEffect(() => {
    const revision = subscriptionUsage()?.revision;
    if (previous !== revision || (selected() && !pages.rows().includes(selected()))) {
      previous = revision;
      close();
      pages.move(0);
    }
  });
  createEffect(() => {
    if (!selected()) return;
    const resize = new ResizeObserver(position);
    resize.observe(row);
    const scroll = (event: Event) => {
      if (!panel.contains(event.target as Node)) close();
    };
    window.addEventListener('resize',position);
    document.addEventListener('scroll', scroll, true);
    onCleanup(() => {
      resize.disconnect();
      window.removeEventListener('resize',position);
      document.removeEventListener('scroll', scroll, true);
    });
  });
  onMount(() => {
    props.ready(() => {
      const id = current();
      if (!id || !account(id)) return false;
      const openCurrent = () => show(row?.querySelector<HTMLButtonElement>('[aria-current=true]'));
      if (!pages.page()) return openCurrent();
      close();
      pages.move(0);
      queueMicrotask(() => { if (row?.isConnected && current() === id) openCurrent(); });
      return true;
    });
    // A local list contains saved grants only. Client detection never implies consent.
    if (!subscriptionUsage()) void modelRequest({action:'list'}).catch(() => {});
    onCleanup(() => {
      props.ready();
      close();
    });
  });
  return <Show when={accounts().length > 0}>
    <div ref={row} class="bt-usage" role="group" aria-label="订阅额度"
      onFocusOut={e => { if (e.relatedTarget && !row.contains(e.relatedTarget as Node)) close(); }}
      onKeyDown={e => {
        if (e.key !== 'Escape' || (!selected() && !pages.page())) return;
        e.stopPropagation(); e.preventDefault();
        if (selected()) close(true);
        else { pages.move(0); row.querySelector<HTMLButtonElement>('.bt-usage-toggle')?.focus(); }
      }}>
      <div class="bt-usage-list" id={group} data-paged={pages.total() > subscriptionsPerPage}>
        <For each={pages.rows()}>{id =>
          <UsageGauge account={account(id)!} current={id === current()} issue={id === current() ? subscriptionUsage()?.issue : undefined}
            open={selected() === id} dialog={dialog} show={show}/>}
        </For>
      </div>
      <WikiReviewPager compact label="订阅额度" controls={group} page={pages.page()} size={subscriptionsPerPage}
        total={pages.total()} move={next => { close(); pages.move(next); }}/>
      <div ref={panel} class="bt-usage-dialog" id={dialog} popover="auto" role="dialog"
        aria-label={(inspecting()?.name || '') + ' 订阅额度'}
        onToggle={() => { if (!panel.matches(':popover-open') && selected()) close(); }}>
        <Show when={inspecting()}>{item => {
          const grant = () => item().grant;
          const stop = () => pauseReason(grant(), grantClock());
          const reported = () => Object.keys(grant().meters).length > 0;
          return <div class="bt-usage-body">
            <header>
              <UsageMark account={item()}/>
              <div><strong>{item().name}</strong><Show when={live()}><span>使用中</span></Show>
                <small>{grant().id === GO ? grant().label : accountLabel(grant())}</small></div>
              <button type="button" aria-label="关闭订阅额度" onClick={() => close(true)}>
                <svg width="16" height="16" viewBox="0 0 16 16" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><path d="m4 4 8 8m0-8-8 8"/></svg>
              </button>
            </header>
            <div class="bt-usage-title"><strong>订阅额度</strong>
              <Show when={grant().id === GO}><span>工作区内共享</span></Show>
            </div>
            <Quotas data={grant()}/>
            <Show when={grant().protection === 'client' || !reported()}>
              <UsageHelp id={grant().id} reported={reported()}/>
            </Show>
            <Show when={stop()}><p class="bt-usage-warning" role="status">
              {expired(grant(),grantClock()) ? '授权已到期，请重新核对。' : allowanceNotice(grant()) || stop()}
            </p></Show>
            <Show when={issue()}><p class="bt-usage-warning" role="alert">{issue()}</p></Show>
            <div class="bt-usage-asof">
              <span>{issue() || !live() ? '上次核对 ' : '核对于 '}{displayTime(grant().checked_at)}</span>
              <Show when={grant().expires}>{time => <span>授权到期 {displayTime(time())}</span>}</Show>
            </div>
            <footer>
              <button type="button" onClick={manage}>{expired(grant(),grantClock()) ? '重新授权' : '管理订阅与模型'}</button>
              <Show when={live() && !expired(grant(),grantClock()) && hasAllowance(grant().id)}>
                <button type="button" disabled={loading()} onClick={() => void refresh(true)}>
                  {loading() ? '刷新中…' : issue() ? '重新核对' : '刷新额度'}
                </button>
              </Show>
            </footer>
          </div>;
        }}</Show>
      </div>
    </div>
  </Show>;
}
