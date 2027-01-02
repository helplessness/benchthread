import { preserveRows } from '../utils/preserveRows';
import ResearchNotices, {type ResearchTab} from './ResearchNotices';
import type {Hint} from '../utils/researchDelivery';
import NoticeList from './NoticeList';
import { StudioGlyph } from './StudioGlyph';
import { Show, createEffect, createMemo, createSignal, onCleanup, onMount } from 'solid-js';
import {
  getSession,
  listAsyncCompletions,
  markAsyncCompletionRead,
  markAllAsyncCompletionsRead,
  type AsyncCompletionEvent,
} from '../api/client';
import { sessionStore } from '../stores/session';
import { completionHeading, completionStatus, formatAsyncCompletionNotice, hideTargetId } from '../utils/asyncResultSummary';
import { useClientPlatform } from '../clientPlatform';
import { composerIdentity } from '../stores/composer';

export default function AsyncCompletionNotifications(props: { onCount: (n: number) => void; onOpen: () => void; isOpen: boolean; research?:ResearchTab; workspaceId?:string }) {
  const [hint,setHint] = createSignal<Hint|null>();
  let lastResearch = 0;
  const refreshResearch = () => {lastResearch=0;};
  const { connectNotifications } = useClientPlatform();
  const [events, setEvents] = createSignal<AsyncCompletionEvent[]>([]);
  const [selectedId, setSelectedId] = createSignal('');
  const [opening, setOpening] = createSignal('');
  const [confirmAll, setConfirmAll] = createSignal(false);
  const [dismissed, setDismissed] = createSignal<Set<string>>(new Set());
  const [markingRead, setMarkingRead] = createSignal<Set<string>>(new Set());
  const [readErrors, setReadErrors] = createSignal<Record<string, string>>({});
  const [markingAllRead, setMarkingAllRead] = createSignal(false);
  const [bulkReadError, setBulkReadError] = createSignal('');
  const [preferencesVersion, setPreferencesVersion] = createSignal(0);
  let polling = false;
  let disposed = false;
  let notificationRevision = 0;
  let phoneChange = 0;
  const identity = composerIdentity();
  const isCurrent = () => !disposed && composerIdentity() === identity;
  const titles = createMemo(() => new Map(sessionStore.sessions().map(session => [session.session_id, session.title])));
  const notice = (event: AsyncCompletionEvent) => formatAsyncCompletionNotice(event, titles().get(event.session_id));
  const notifications = connectNotifications?.(identity, isCurrent, notice, event => void openSession(event));
  const timestampMs = (value: unknown, fallback: number) => {
    const parsed = Number(value || 0);
    if (!Number.isFinite(parsed) || parsed <= 0) return fallback;
    return parsed < 1_000_000_000_000 ? parsed * 1000 : parsed;
  };

  const sync = async () => {
    if (polling || markingAllRead()) return;
    polling = true;
    const revision = notificationRevision;
    try {
      const includeResearch = !!props.research && Date.now()-lastResearch >= (document.hidden ? 30000 : 15000);
      const workspace=props.workspaceId;
      const result = await listAsyncCompletions({unreadOnly:true,includeResearch,researchWorkspace:workspace});
      if (!isCurrent() || revision !== notificationRevision) return;
      if (result.phone_change && result.phone_change !== phoneChange) {
        phoneChange = result.phone_change;
        window.dispatchEvent(new Event('tcode:phone-change'));
      }
      if (includeResearch && workspace===props.workspaceId) {
        lastResearch=Date.now();
        const changed=hint()?.inbox_revision!==result.research?.inbox_revision;
        setHint(result.research || null);
        if(changed && workspace) window.dispatchEvent(new CustomEvent('tcode:research-progress',{
          detail:{identity,workspace},
        }));
      }
      const unread = Array.isArray(result.events) ? result.events : [];
      // Preserve focus and expanded technical details across background polls.
      setEvents(previous => preserveRows(previous,unread));
      const counts = new Map<string, number>();
      for (const event of unread) {
        const sessionId = String(event.session_id || '').trim();
        if (sessionId) counts.set(sessionId, (counts.get(sessionId) || 0) + 1);
      }
      sessionStore.setSessions((previous) => previous.map((session) => ({
        ...session,
        async_completion_unread_count: counts.get(session.session_id) || 0,
      })));
      await notifications?.sync(unread);
    } catch (error) {
      console.error('Failed to load async completion notifications:', error);
    } finally {
      polling = false;
    }
  };

  onMount(() => {
    void sync();
    const timer = window.setInterval(() => void sync(), 3000);
    const unsubscribe = notifications?.subscribe();
    const settingsChanged = () => setPreferencesVersion(value => value + 1);
    window.addEventListener('tcode:settings-changed', settingsChanged);
    onCleanup(() => { disposed = true; window.clearInterval(timer); unsubscribe?.(); window.removeEventListener('tcode:settings-changed', settingsChanged); });
  });

  const enabledEvents = createMemo(() => {
    preferencesVersion();
    if (localStorage.getItem('tcode.settings.inAppNotify') === '0') return [];
    return events();
  });
  const visibleEvents = createMemo(() => enabledEvents().filter(event => !dismissed().has(event.id)));
  const snoozed = () => enabledEvents().length - visibleEvents().length;
  createEffect(() => props.onCount(enabledEvents().length));
  createEffect(() => { enabledEvents(); setConfirmAll(false); });
  createEffect(() => { if (!props.isOpen) { setConfirmAll(false); setSelectedId(''); } });
  const dismiss = (id: string) => setDismissed(previous => new Set([...previous, id]));

  const markRead = async (event: AsyncCompletionEvent) => {
    if (!isCurrent() || markingAllRead() || markingRead().has(event.id)) return;
    setMarkingRead(previous => new Set([...previous, event.id]));
    setReadErrors(previous => ({ ...previous, [event.id]: '' }));
    try {
      await markAsyncCompletionRead(event.id);
      if (!isCurrent()) return;
      notificationRevision++;
      const remaining = events().filter(item => item.id !== event.id);
      setEvents(remaining);
      sessionStore.setSessions(previous => previous.map(session => session.session_id === event.session_id
        ? { ...session, async_completion_unread_count: remaining.filter(item => item.session_id === event.session_id).length }
        : session));
    } catch (error) {
      if (isCurrent()) setReadErrors(previous => ({ ...previous, [event.id]: error instanceof Error ? error.message : '标记已读失败，请重试' }));
    } finally {
      if (isCurrent()) setMarkingRead(previous => new Set([...previous].filter(id => id !== event.id)));
    }
  };

  const markAllRead = async () => {
    if (!isCurrent() || markingAllRead() || markingRead().size > 0) return;
    setMarkingAllRead(true);
    setBulkReadError('');
    notificationRevision++;
    try {
      await markAllAsyncCompletionsRead();
      if (!isCurrent()) return;
      setEvents([]);
      setReadErrors({});
      sessionStore.setSessions(previous => previous.map(session => ({ ...session, async_completion_unread_count: 0 })));
    } catch (error) {
      if (isCurrent()) setBulkReadError(error instanceof Error ? error.message : '全部标记已读失败，请重试');
    } finally {
      if (isCurrent()) setMarkingAllRead(false);
    }
  };

  const openSession = async (event: AsyncCompletionEvent) => {
    const sessionId = String(event.session_id || '').trim();
    if (!sessionId || opening() || markingRead().has(event.id) || markingAllRead() || !isCurrent()) return;
    setOpening(event.id);
    setReadErrors(previous => ({ ...previous, [event.id]: '' }));
    try {
      const detail = await getSession(sessionId, { bustCache: true });
      if (!isCurrent()) return;
      if (!detail) throw new Error('未能打开原会话，回执仍保留');
      await markAsyncCompletionRead(event.id);
      if (!isCurrent()) return;
      notificationRevision++;
      const existing = sessionStore.sessions().find((item) => item.session_id === sessionId);
      sessionStore.upsertSession({
        ...existing,
        session_id: sessionId,
        title: detail.title || existing?.title,
        messages: detail.messages || [],
        created_at: timestampMs(detail.created_at, existing?.created_at || Date.now()),
        updated_at: timestampMs(detail.updated_at, Date.now()),
        agent_name: detail.agent_name || existing?.agent_name,
        status: detail.status || existing?.status,
        workspace_id: detail.workspace_id || existing?.workspace_id,
        workdir: detail.workdir || existing?.workdir,
        workdir_name: detail.workdir_name || existing?.workdir_name,
        metadata: detail.metadata || existing?.metadata,
        async_completion_unread_count: events().filter(e => e.session_id === sessionId && e.id !== event.id).length,
      });
      props.onOpen();
      sessionStore.switchSession(sessionId);
      sessionStore.setMessages(detail.messages || []);
      setEvents((previous) => previous.filter((item) => item.id !== event.id));
    } catch (error) {
      if (!isCurrent()) return;
      setReadErrors(previous => ({ ...previous, [event.id]: error instanceof Error ? error.message : '打开原会话失败' }));
      sessionStore.setStatus(error instanceof Error ? error.message : '打开异步任务原会话失败');
    } finally {
      if (isCurrent()) setOpening('');
    }
  };

  let lastButton: HTMLButtonElement | undefined;
  let back!: HTMLButtonElement;
  let allButton: HTMLButtonElement | undefined;
  let cancelButton: HTMLButtonElement | undefined;
  const confirm = (show: boolean) => {
    setConfirmAll(show);
    (show ? cancelButton : allButton)?.focus({preventScroll:true});
  };
  function inspect(event: AsyncCompletionEvent, target: HTMLButtonElement) {
    lastButton = target;
    setConfirmAll(false);
    setSelectedId(event.id);
    back?.focus({ preventScroll: true });
  }
  const selected = createMemo(() => selectedId() ? visibleEvents().find(event => event.id === selectedId()) : undefined);
  const backToList = () => {
    setSelectedId('');
    if (lastButton?.isConnected) lastButton.focus({preventScroll:true});
    else document.querySelector<HTMLButtonElement>('.studio-notices[open] .notice-kind[aria-pressed=true]')?.focus();
  };
  createEffect(() => {
    if (selectedId() && !selected()) backToList();
  });

  return <>
    <Show when={props.research}>{tab=><ResearchNotices tab={tab()} workspace={props.workspaceId} hint={hint()}
      refresh={refreshResearch} close={props.onOpen}/>}</Show>
    <Show when={props.isOpen && enabledEvents().length > 0}>
    <div class="studio-completions" role="group" aria-label="异步任务回执" onKeyDown={e => {
      if (e.key !== 'Escape' || e.defaultPrevented || e.isComposing || !(selected() || confirmAll())) return;
      e.preventDefault(); e.stopPropagation();
      if (confirmAll()) confirm(false);
      else backToList();
    }}>
      <div class="notice-receipt-list" hidden={!!selected()}>
        <Show when={confirmAll()}>
          <div class="notice-confirm" role="group" aria-label="全部已读确认">
            <span>将当前租户下此账号所有工作区的回执标为已读？包括稍后处理的回执。</span>
            <button type="button" ref={cancelButton} disabled={markingAllRead()} onClick={() => confirm(false)}>取消</button>
            <button type="button" class="notice-primary" disabled={markingAllRead() || !!markingRead().size} onClick={() => void markAllRead()}>
              {markingAllRead() ? '标记中…' : '确认全部已读'}
            </button>
          </div>
        </Show>
        <Show when={bulkReadError()}><p role="alert" class="notice-error">{bulkReadError()}，可以重试。</p></Show>
        <Show when={snoozed() > 0}>
          <button type="button" class="notice-restore" onClick={() => setDismissed(new Set())}>恢复稍后处理的 {snoozed()} 条</button>
        </Show>
        <NoticeList items={visibleEvents()} label="账号未读" keyOf={e => e.id}
          searchText={e => {
            const title = titles().get(e.session_id);
            return [e.identifier, e.target_tool, e.target_server, title, completionHeading(e, title).rowTitle].join(' ');
          }}
          empty="暂无其他回执"
          tools={<button type="button" ref={allButton} class="notice-all" disabled={!!opening() || markingAllRead() || !!markingRead().size}
            aria-expanded={confirmAll()} onClick={() => confirm(true)}>全部已读</button>}>
          {event => {
            const label = createMemo(() => completionHeading(event, titles().get(event.session_id)));
            const status = completionStatus(event);
            return <button type="button" class="notice-receipt" data-status={event.status}
              data-hint={label().rowTitle + ' · ' + hideTargetId(event.identifier)} data-hint-overflow=""
              aria-label={'任务回执：' + hideTargetId(event.identifier) + '，' + status.statusLabel + '，' + label().rowTitle}
              onClick={e => inspect(event,e.currentTarget)}>
              <small>{status.statusLabel}</small>
              <span class="notice-title">{label().rowTitle}</span>
              <span class="receipt-identifier">{hideTargetId(event.identifier)}</span>
              <StudioGlyph name="next" size={14}/>
            </button>;
          }}
        </NoticeList>
      </div>
      <Show when={selected()} keyed>{event => {
        const label = createMemo(() => notice(event));
        return <article class="notice-detail">
          <header>
            <button type="button" ref={back} onClick={backToList}><StudioGlyph name="next" size={14}/>返回</button>
            <strong>{label().title}</strong>
          </header>
          <div class="notice-detail-body" tabIndex={0}>
            <strong>{label().rowTitle}</strong>
            <p>{label().summary.split('\n').filter(line => line !== label().rowTitle && line !== event.target_tool).join('\n')}</p>
            <dl>
              <dt>任务编号</dt><dd>{hideTargetId(event.identifier)}</dd>
              <Show when={event.target_tool}><dt>工具</dt><dd>{hideTargetId(event.target_tool!)}</dd></Show>
            </dl>
            <Show when={label().details}>
              <details><summary>技术详情</summary><pre>{label().details}</pre></details>
            </Show>
            <Show when={readErrors()[event.id]}><p role="alert" class="notice-error">{readErrors()[event.id]}，可以重试。</p></Show>
          </div>
          <footer>
            <button type="button" class="notice-primary" disabled={!!opening() || !event.session_id || markingRead().has(event.id)}
              onClick={() => void openSession(event)}>{opening() === event.id ? '打开中…' : '查看原会话'}</button>
            <button type="button" disabled={!!opening() || markingRead().has(event.id)} onClick={() => dismiss(event.id)}>稍后处理</button>
            <button type="button" disabled={!!opening() || markingAllRead() || markingRead().has(event.id)} onClick={() => void markRead(event)}>
              {markingRead().has(event.id) ? '标记中…' : '已读'}
            </button>
          </footer>
        </article>;
      }}</Show>
    </div>
  </Show></>;
}
