import { pageStorage } from '../siteSession';
import { createRoot, createSignal } from 'solid-js';

export type BrowserLiveSession = {
  key: string;
  parentSessionId: string;
  agentSessionId: string;
  browserSessionId: string;
  workspaceId: string;
  status: string;
  action: string;
  url: string;
  title: string;
  frameSeq: number;
  error: string;
  updatedAt: number;
  hidden: boolean;
  previousTurn?: boolean;
};

const normalizedText = (value: unknown) => String(value || '').trim();
const terminalBrowserStatuses = new Set(['closed', 'idle_timeout', 'stopped']);
const storageKey = 'tcode.browserLive.sessions.v1';
const frameStorageIntervalMs = 1_000;

export const isTerminalBrowserStatus = (status: unknown) => terminalBrowserStatuses.has(normalizedText(status).toLowerCase());

const loadSessions = (): BrowserLiveSession[] => {
  try {
    if (typeof sessionStorage === 'undefined') return [];
    const value = JSON.parse(pageStorage().getItem(storageKey) || '[]');
    return Array.isArray(value) ? value.slice(-12) : [];
  } catch {
    return [];
  }
};

const persistSessions = (sessions: BrowserLiveSession[]) => {
  try {
    if (typeof sessionStorage === 'undefined') return;
    const reconnectable = sessions.slice(-12).map((session) => ({
      ...session,
      url: '',
      title: '',
      error: '',
    }));
    pageStorage().setItem(storageKey, JSON.stringify(reconnectable));
  } catch {
    // A live viewer can continue even when browser storage is unavailable.
  }
};

export const browserLiveStore = createRoot(() => {
  const [sessions, setSessions] = createSignal<BrowserLiveSession[]>(loadSessions());
  let frameWrite: ReturnType<typeof setTimeout> | undefined;

  const writeNow = (snapshot: BrowserLiveSession[]) => {
    clearTimeout(frameWrite);
    frameWrite = undefined;
    persistSessions(snapshot);
  };
  if (typeof window !== 'undefined') {
    window.addEventListener('pagehide', () => {
      if (frameWrite !== undefined) writeNow(sessions());
    });
  }

  const upsert = (input: Partial<BrowserLiveSession> & {
    parentSessionId: string;
    browserSessionId: string;
  }, frameUpdate = false) => {
    const parentSessionId = normalizedText(input.parentSessionId);
    const browserSessionId = normalizedText(input.browserSessionId);
    if (!parentSessionId || !browserSessionId) return;
    const key = `${parentSessionId}:${browserSessionId}`;
    setSessions((current) => {
      const index = current.findIndex((item) => item.key === key);
      const previous = index >= 0 ? current[index] : undefined;
      const status = normalizedText(input.status || previous?.status || 'starting');
      const terminal = isTerminalBrowserStatus(status);
      const next: BrowserLiveSession = {
        key,
        parentSessionId,
        agentSessionId: normalizedText(input.agentSessionId || previous?.agentSessionId),
        browserSessionId,
        workspaceId: normalizedText(input.workspaceId || previous?.workspaceId),
        status,
        action: normalizedText(input.action ?? previous?.action),
        url: terminal ? '' : normalizedText(input.url ?? previous?.url),
        title: terminal ? '' : normalizedText(input.title ?? previous?.title),
        frameSeq: terminal ? 0 : Math.max(0, Number(input.frameSeq ?? previous?.frameSeq ?? 0) || 0),
        error: terminal ? '' : normalizedText(input.error ?? previous?.error),
        updatedAt: Date.now(),
        hidden: input.hidden ?? previous?.hidden ?? current.find((item) => item.parentSessionId === parentSessionId)?.hidden ?? false,
        previousTurn: frameUpdate ? previous?.previousTurn : false,
      };
      const updated = index < 0 ? [...current, next].slice(-12) : [...current];
      if (index >= 0) updated[index] = next;
      // Save reconnect state immediately. Frame details share one pending write.
      if (typeof window !== 'undefined' && frameUpdate && previous && previous.status === next.status
          && previous.workspaceId === next.workspaceId && previous.agentSessionId === next.agentSessionId
          && previous.hidden === next.hidden) {
        frameWrite ??= setTimeout(() => writeNow(sessions()), frameStorageIntervalMs);
      } else {
        writeNow(updated);
      }
      return updated;
    });
  };

  const upsertFromAgentEvent = (data: Record<string, any>, fallbackParentSessionId: string) => {
    upsert({
      parentSessionId: normalizedText(data.parent_session_id || fallbackParentSessionId),
      agentSessionId: normalizedText(data.session_id),
      browserSessionId: normalizedText(data.browser_session_id),
      workspaceId: normalizedText(data.workspace_id),
      status: normalizedText(data.status),
      action: normalizedText(data.action),
      url: normalizedText(data.url),
      title: normalizedText(data.title),
      frameSeq: Number(data.frame_seq || 0),
    });
  };

  const activeForParent = (parentSessionId: string, matches?: (item: BrowserLiveSession) => boolean) => {
    const normalized = normalizedText(parentSessionId);
    let latest: BrowserLiveSession | null = null;
    for (const item of sessions()) {
      if (item.parentSessionId === normalized && (!matches || matches(item)) && (!latest || item.updatedAt > latest.updatedAt)) {
        latest = item;
      }
    }
    return latest;
  };

  const setHidden = (key: string, hidden: boolean) => {
    setSessions((current) => {
      const selected = current.find((item) => item.key === key);
      if (!selected) return current;
      const updated = current.map((item) => (
        item.parentSessionId === selected.parentSessionId ? { ...item, hidden } : item
      ));
      writeNow(updated);
      return updated;
    });
  };

  return {
    sessions,
    beginObservationTurn(parentSessionId: string) {
      setSessions((current) => {
        const next = current.map((item) => item.parentSessionId === parentSessionId
          ? { ...item, previousTurn: true }
          : item);
        writeNow(next);
        return next;
      });
    },
    upsert,
    upsertFromAgentEvent,
    clear() { setSessions([]); writeNow([]); },
    activeForParent,
    setHidden,
  };
});
