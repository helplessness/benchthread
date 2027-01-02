import { composerIdentity } from '../stores/composer';

// Notifications only invalidate a view. Content and edit versions always
// come from the normal authorized queue endpoint.
const topic = 'tcode:queue-changed';

function openChannel() {
  try {
    if (typeof window !== 'undefined' && window.BroadcastChannel)
      return new window.BroadcastChannel(topic + ':' + composerIdentity());
  } catch {
    // The runtime poll is also available in storage-restricted contexts.
  }
}

export function notifyQueueChange(sessionId: string) {
  const channel = openChannel();
  try {
    channel?.postMessage(sessionId);
  } catch {
    // An unavailable tab must not turn an accepted write into a retry.
  } finally {
    channel?.close();
  }
}

export function reportPausedQueue(sessionId: string, count: unknown) {
  if (typeof window !== 'undefined' && Number.isSafeInteger(count) && Number(count) >= 0)
    window.dispatchEvent?.(new CustomEvent(topic, { detail: { sessionId, count } }));
}

export function watchQueueChanges(refresh: (sessionId: string, paused?: number) => void) {
  const identity = composerIdentity();
  const channel = openChannel();
  if (channel)
    channel.onmessage = ({ data }) => {
      if (typeof data === 'string' && identity === composerIdentity()) refresh(data);
    };
  const onStatus = (event: Event) => {
    const { sessionId, count } = (event as CustomEvent).detail;
    if (identity === composerIdentity()) refresh(sessionId, count);
  };
  window.addEventListener?.(topic, onStatus);
  return () => {
    window.removeEventListener?.(topic, onStatus);
    channel?.close();
  };
}
