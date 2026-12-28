import { workspaceStorage, namedSite, capabilities } from '../../siteSession';
import { createSignal, createMemo, createEffect, on, onMount, onCleanup } from 'solid-js';
import { getChatGuidanceQueue, deleteChatGuidanceItem, type ChatGuidanceQueueItem } from '../../api/client';
import { sessionStore } from '../../stores/session';

const DISMISSED_GUIDANCE_KEY = 'tcode-dismissed-unapplied-guidance-v1';

function loadDismissedGuidance(): string[] {
  try {
    const stored = JSON.parse(workspaceStorage().getItem(DISMISSED_GUIDANCE_KEY) || '[]');
    return Array.isArray(stored) ? stored.filter(id => typeof id === 'string' && id) : [];
  } catch {
    return [];
  }
}

/** Own the active session's guidance queue and its polling lifetime. */
export function createGuidanceQueue() {
  const [activeTurn, setActiveTurn] = createSignal('');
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
  const activeGuidanceItems = createMemo(() =>
    guidanceQueue()
      .filter(item => (
        item.id
        && item.message
        && ['classifying', 'pending', 'claimed', 'deferred', 'applying'].includes(
          String(item.status || ''),
        )
      ))
  );
  const latestActiveGuidance = createMemo(() => {
    const items = activeGuidanceItems();
    return items.length > 0 ? items[items.length - 1] : null;
  });
  const guidanceStatusLabel = (status?: string, mode?: 'steer' | 'queue') => {
    const labels: Record<string, string> = {
      classifying: '理解指导中',
      pending: mode === 'queue' ? '已排队，当前轮结束后处理' : '已收到，等待当前任务接入',
      claimed: '正在接入',
      deferred: '等待当前交互',
      applying: '正在应用',
      applied: '已应用',
      superseded: '已被替代',
      cancelled: '已取消',
      failed: '应用失败',
    };
    return labels[String(status || '')] || (status ? String(status) : '已接收');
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
      setGuidanceQueue([]);
    }
    if (!sessionId || (namedSite && !capabilities()?.execution && !capabilities()?.chat_guidance)) {
      setGuidanceQueue([]);
      refreshing = false;
      return null;
    }
    const signal = namedSite ? (pendingRead = new AbortController()).signal : undefined;
    try {
      const queue = await (signal ? getChatGuidanceQueue(sessionId, signal) : getChatGuidanceQueue(sessionId));
      if (!signal?.aborted && sessionStore.currentSessionId() === queue.session_id && seq === refreshGeneration) {
        setActiveTurn(queue.active_turn_id || '');
        setGuidanceQueue(queue.items);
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

    setDeletingGuidanceIds(prev => new Set([...prev, guidanceId]));
    try {
      const queue = await deleteChatGuidanceItem(sessionId, guidanceId);
      if (sessionStore.currentSessionId() === queue.session_id) {
        setGuidanceQueue(queue.items);
        sessionStore.setIsRunning(
          Boolean(queue.running || queue.pending_guidance_count > 0 || queue.guidance_worker_active),
        );
        sessionStore.setStatus(
          queue.pending_guidance_count > 0
            ? `已删除排队问题，剩余 ${queue.pending_guidance_count} 条`
            : '已删除排队问题',
        );
      }
    } catch (e) {
      console.error('Failed to delete guidance item:', e);
      sessionStore.setStatus(e instanceof Error ? `删除排队问题失败: ${e.message}` : '删除排队问题失败');
      void refreshGuidanceQueue(false);
    } finally {
      setDeletingGuidanceIds(prev => {
        const next = new Set(prev);
        next.delete(guidanceId);
        return next;
      });
    }
  };
  createEffect(on(
    [sessionStore.currentSessionId, sessionStore.isRunning],
    ([id, running]) => {
      void refreshGuidanceQueue(true);
      if (!namedSite || !id || !running) return;
      // The first read often precedes server-side turn registration. Enable
      // controls promptly without polling rapidly throughout a long reply.
      const early = [450, 1250].map(delay => setTimeout(() => {
        if (!refreshing && !activeTurn() && !globalThis.document?.hidden) void refreshGuidanceQueue();
      }, delay));
      onCleanup(() => early.forEach(timer => clearTimeout(timer)));
    },
  ));
  onMount(() => {
    const timer = window.setInterval(() => {
      if (refreshing || !sessionStore.currentSessionId() || globalThis.document?.hidden) return;
      if (!sessionStore.isRunning() && !activeGuidanceItems().length) return;
      void refreshGuidanceQueue(false);
    }, 2500);
    onCleanup(() => {
      ++refreshGeneration;
      window.clearInterval(timer);
    });
  });

  return {
    activeGuidanceItems,
    latestActiveGuidance,
    latestUnappliedGuidance,
    dismissUnappliedGuidance,
    guidanceStatusLabel,
    guidanceCancellable,
    refreshGuidanceQueue,
    activeTurn,
    handleDeleteGuidance,
    deletingGuidanceIds,
  };
}
