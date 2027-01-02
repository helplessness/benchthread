import { workspaceStorage, namedSite, capabilities } from '../../siteSession';
import { createSignal, createMemo, createEffect, on, onMount, onCleanup } from 'solid-js';
import { getChatGuidanceQueue, deleteChatGuidanceItem, type ChatGuidanceQueueItem } from '../../api/client';
import { sessionStore, type Message } from '../../stores/session';
import { watchQueueChanges } from '../../api/queueSync';

const DISMISSED_GUIDANCE_KEY = 'tcode-dismissed-unapplied-guidance-v1';

function loadDismissedGuidance(): string[] {
  try {
    const stored = JSON.parse(workspaceStorage().getItem(DISMISSED_GUIDANCE_KEY) || '[]');
    return Array.isArray(stored) ? stored.filter(id => typeof id === 'string' && id) : [];
  } catch {
    return [];
  }
}

// An accepted local queue item can have a temporary chat bubble before it
// becomes a real user turn. Never rewrite an applied or server-owned message.
export function reconcileQueuedMessages(messages: Message[], items: ChatGuidanceQueueItem[], deleted?: string) {
  if ((!items.length && !deleted) || !messages.some(m => m.metadata?.guidance?.optimistic_queue)) return messages;
  const byId = new Map(items.map(item => [item.id, item]));
  let changed = false;
  const next: Message[] = [];
  for (const message of messages) {
    const entry = message.metadata?.guidance;
    if (message.role === 'user' && entry?.optimistic_queue && entry.id && !entry.applied_safe_point) {
      const item = byId.get(entry.id);
      if (entry.id === deleted || item?.deferred_reason === 'user_paused' ||
          item?.status === 'cancelled' || item?.status === 'superseded') {
        changed = true;
        continue;
      }
      // Older servers return a truncated preview, never use that for editing.
      if (item?.editable && item.message && message.content !== item.message) {
        next.push({ ...message, content: item.message });
        changed = true;
        continue;
      }
    }
    next.push(message);
  }
  return changed ? next : messages;
}

/** Own the active session's guidance queue and its polling lifetime. */
export function createGuidanceQueue(
  phone: () => boolean = () => false,
  enabled = true,
  inspecting: () => boolean = () => false,
) {
  const [activeTurn, setActiveTurn] = createSignal('');
  const [replyId, setReplyId] = createSignal('');
  let pendingRead: AbortController | undefined;
  onCleanup(() => pendingRead?.abort());
  let refreshGeneration = 0;
  let refreshing = false;
  const [guidanceQueue, setGuidanceQueue] = createSignal<ChatGuidanceQueueItem[]>([]);
  const [deletingGuidanceIds, setDeletingGuidanceIds] = createSignal<Set<string>>(new Set());
  const [dismissedUnappliedIds, setDismissedUnappliedIds] = createSignal(new Set(loadDismissedGuidance()));
  const latestUnappliedGuidance = createMemo(() => guidanceQueue().slice().reverse().find(item =>
    item.status === 'failed' && item.failure_code === 'expired_turn_unapplied'
    && !dismissedUnappliedIds().has(item.id)
  ));
  const activeGuidanceItems = createMemo(() => {
    const queue = guidanceQueue();
    // Only relays appear in chat on delivery. Local messages are also shown
    // optimistically while still waiting for the current or next turn.
    const received = queue.some(item => item.source === 'side_chat') ?
      new Set(sessionStore.messages().map(message => message.metadata?.guidance?.id)) : undefined;
    return queue.filter(item => (
        item.id
        && item.message
        && (item.source !== 'side_chat' || !received?.has(item.id))
        && ['classifying', 'pending', 'claimed', 'deferred', 'applying'].includes(
          String(item.status || ''),
        )
      ));
  });
  // Keep a compact preview of each destination, even when the newest item
  // belongs to a different turn. An older server may omit the mode.
  const pendingGuidanceGroups = createMemo(() => {
    const items = activeGuidanceItems();
    return (['steer', 'queue', undefined] as const).flatMap(mode => {
      const group = items.filter(item => item.mode === mode);
      return group.length ? [{item: group[group.length - 1], count: group.length}] : [];
    });
  });
  const guidanceStatusLabel = (status?: string) => {
    const labels: Record<string, string> = {
      classifying: '理解中',
      claimed: '正在接入',
      deferred: '等待当前交互',
      applying: '正在应用',
    };
    return labels[status || ''];
  };
  const guidanceCancellable = (status?: string) =>
    !status || ['classifying', 'pending', 'deferred'].includes(status);
  const dismissUnappliedGuidance = (id: string) => {
    const next = new Set([...dismissedUnappliedIds(), ...loadDismissedGuidance(), id]);
    setDismissedUnappliedIds(next);
    try {
      workspaceStorage().setItem(DISMISSED_GUIDANCE_KEY, JSON.stringify([...next]));
    } catch {
      // Storage disabled: still dismiss for the lifetime of this composer.
    }
  };
  function acceptQueue(items: ChatGuidanceQueueItem[], deleted?: string) {
    setGuidanceQueue(items);
    if (namedSite) return;
    const current = sessionStore.messages();
    const next = reconcileQueuedMessages(current, items, deleted);
    if (next !== current) sessionStore.setMessages(next);
  }
  const refreshGuidanceQueue = async (showLoading = false) => {
    // A slow site can take longer than one polling interval. Polls cannot
    // supersede an unfinished read. Explicit actions still force a refresh.
    const seq = ++refreshGeneration;
    pendingRead?.abort();
    pendingRead = undefined;
    refreshing = true;
    const sessionId = sessionStore.currentSessionId();
    if (showLoading) {
      setActiveTurn('');
      setReplyId('');
      setGuidanceQueue([]);
    }
    if (!sessionId || (namedSite && !capabilities()?.execution && !capabilities()?.chat_guidance)) {
      setReplyId('');
      setGuidanceQueue([]);
      refreshing = false;
      return null;
    }
    const signal = namedSite ? (pendingRead = new AbortController()).signal : undefined;
    try {
      const queue = await (signal ? getChatGuidanceQueue(sessionId, signal) : getChatGuidanceQueue(sessionId));
      if (!signal?.aborted && sessionStore.currentSessionId() === queue.session_id && seq === refreshGeneration) {
        setActiveTurn(queue.active_turn_id || '');
        setReplyId(queue.reply_id || '');
        acceptQueue(queue.items);
      }
      return queue;
    } catch (e) {
      if (showLoading && !signal?.aborted) {
        console.error('Failed to load guidance queue:', e);
      }
      return null;
    } finally {
      if (seq === refreshGeneration) refreshing = false;
    }
  };
  const handleDeleteGuidance = async (guidanceId: string) => {
    const sessionId = sessionStore.currentSessionId();
    if (!sessionId || !guidanceId || deletingGuidanceIds().has(guidanceId)) return;
    const target = guidanceQueue().find(item => item.id === guidanceId);
    const mode = target?.mode;
    const action = mode === 'queue' ? '排队' : mode === 'steer' ? '追加' : '发送';

    setDeletingGuidanceIds(prev => new Set([...prev, guidanceId]));
    try {
      const queue = await (target?.editable
        ? deleteChatGuidanceItem(sessionId, guidanceId, target.version)
        : deleteChatGuidanceItem(sessionId, guidanceId));
      if (sessionStore.currentSessionId() === queue.session_id) {
        ++refreshGeneration;
        pendingRead?.abort();
        refreshing = false;
        acceptQueue(queue.items, guidanceId);
        sessionStore.setIsRunning(
          Boolean(queue.running || queue.pending_guidance_count > 0 || queue.guidance_worker_active),
        );
        sessionStore.setStatus(`已取消${action}${queue.pending_guidance_count > 0 ? `，剩余 ${queue.pending_guidance_count} 条` : ''}`);
      }
    } catch (e) {
      console.error('Failed to delete guidance item:', e);
      sessionStore.setStatus(`取消${action}失败${e instanceof Error ? '，' + e.message : ''}`);
      void refreshGuidanceQueue(false);
    } finally {
      setDeletingGuidanceIds(prev => {
        const next = new Set(prev);
        next.delete(guidanceId);
        return next;
      });
    }
  };
  if (enabled) createEffect(on(
    [sessionStore.currentSessionId, sessionStore.isRunning],
    ([id, running]) => {
      void refreshGuidanceQueue(true);
      if ((!namedSite && !phone()) || !id || !running) return;
      // The first read often precedes server-side turn registration. Enable
      // controls promptly without polling rapidly throughout a long reply.
      const early = [450, 1250].map(delay => setTimeout(() => {
        if (!refreshing && !(phone() ? replyId() : activeTurn()) && !globalThis.document?.hidden) void refreshGuidanceQueue();
      }, delay));
      onCleanup(() => early.forEach(timer => clearTimeout(timer)));
    },
  ));
  if (enabled) onMount(() => {
    if (!namedSite && !phone()) {
      onCleanup(watchQueueChanges((id, paused) => {
        if (!id || id !== sessionStore.currentSessionId()) return;
        if (paused !== undefined && (refreshing ||
          activeGuidanceItems().filter(item => item.deferred_reason === 'user_paused').length === paused)) return;
        void refreshGuidanceQueue();
      }));
    }
    let idleTicks = 0;
    const timer = window.setInterval(() => {
      if (refreshing || !sessionStore.currentSessionId() || globalThis.document?.hidden) return;
      // A paused queue can still be changed by another client. Use the slower
      // idle cadence until the editor is opened; settled queues need no polls.
      if (!sessionStore.isRunning() && !inspecting()) {
        const items = activeGuidanceItems();
        if (!items.length) return;
        if (items.every(item => item.deferred_reason === 'user_paused') && ++idleTicks < 6) return;
      }
      idleTicks = 0;
      void refreshGuidanceQueue(false);
    }, 2500);
    onCleanup(() => {
      ++refreshGeneration;
      window.clearInterval(timer);
    });
  });

  return {
    activeGuidanceItems,
    pendingGuidanceGroups,
    latestUnappliedGuidance,
    dismissUnappliedGuidance,
    guidanceStatusLabel,
    guidanceCancellable,
    refreshGuidanceQueue,
    activeTurn,
    replyId,
    handleDeleteGuidance,
    deletingGuidanceIds,
  };
}
