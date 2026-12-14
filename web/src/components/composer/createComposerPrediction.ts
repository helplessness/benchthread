import { createEffect, createSignal, onCleanup, onMount, untrack } from 'solid-js';
import { predictNextMessage } from '../../api/sessions';
import { composerDrafts } from '../../stores/composer';
import { preferenceKeys, readBooleanPreference } from '../../utils/userPreferences';

const storageKey = 'tcode-composer-prediction-turn';
type PendingPrediction = { messageId: string; controller: AbortController };

export function useComposerPredictionsEnabled() {
  const read = () => readBooleanPreference(preferenceKeys.composerPredictions, true);
  const [enabled, setEnabled] = createSignal(read());
  onMount(() => {
    const refresh = () => setEnabled(read());
    window.addEventListener('tcode:settings-changed', refresh);
    window.addEventListener('storage', refresh);
    onCleanup(() => {
      window.removeEventListener('tcode:settings-changed', refresh);
      window.removeEventListener('storage', refresh);
    });
  });
  return enabled;
}

function readTurns(): Map<string, string> {
  try {
    const value = JSON.parse(sessionStorage.getItem(storageKey) || 'null');
    if (typeof value?.scope === 'string' && typeof value?.requestId === 'string') {
      return new Map([[value.scope, value.requestId]]);
    }
    return new Map(Object.entries(value || {}).filter((entry): entry is [string, string] => typeof entry[1] === 'string'));
  } catch { /* The live callback still works without session storage. */ }
  return new Map();
}

export function createComposerPrediction(scope: () => string, enabled: () => boolean, visibleReplyId: () => string | undefined) {
  const turns = new Map<string, string>();
  const [pending, setPending] = createSignal(new Map<string, PendingPrediction>());
  let disposed = false;

  const updateTurn = (key: string, requestId?: string) => {
    if (requestId) turns.set(key, requestId);
    else turns.delete(key);
    try {
      const saved = readTurns();
      if (requestId) saved.set(key, requestId);
      else saved.delete(key);
      if (saved.size) sessionStorage.setItem(storageKey, JSON.stringify(Object.fromEntries(saved)));
      else sessionStorage.removeItem(storageKey);
    } catch { /* Storage is optional. */ }
  };
  const trackedTurn = (key: string) => readTurns().get(key) ?? turns.get(key);

  const forgetTurn = (requestId: string, key = scope()) => {
    if (trackedTurn(key) === requestId) updateTurn(key);
  };

  const removePending = (key: string) => {
    setPending(current => {
      const next = new Map(current);
      next.delete(key);
      return next;
    });
  };

  const cancelCurrent = (key = scope()) => {
    if (trackedTurn(key)) updateTurn(key);
    composerDrafts.update(key, { prediction: undefined });
    const request = pending().get(key);
    if (request) {
      request.controller.abort();
      removePending(key);
    }
  };

  const cancelRequests = () => {
    for (const { controller } of untrack(pending).values()) controller.abort();
    setPending(new Map());
  };
  createEffect(() => {
    if (enabled()) return;
    const keys = new Set([...turns.keys(), ...untrack(pending).keys()]);
    turns.clear();
    try { sessionStorage.removeItem(storageKey); } catch { /* Storage is optional. */ }
    for (const key of keys) composerDrafts.update(key, { prediction: undefined });
    cancelRequests();
  });
  onCleanup(() => { disposed = true; cancelRequests(); });

  const offer = (sessionId: string, messageId: string, requestId: string, key = scope()) => {
    if (disposed || !enabled() || trackedTurn(key) !== requestId) return;
    forgetTurn(requestId, key);

    const controller = new AbortController();
    setPending(current => new Map(current).set(key, { messageId, controller }));
    void predictNextMessage(sessionId, messageId, controller.signal).then(suggestion => {
      if (pending().get(key)?.controller === controller && enabled() && suggestion) {
        composerDrafts.update(key, { prediction: { messageId, text: suggestion } });
      }
    }).catch(() => {
      // A prediction is optional; it must not change the chat's status.
    }).finally(() => {
      if (pending().get(key)?.controller === controller) removePending(key);
    });
  };

  const beginTurn = (requestId: string, key = scope()) => {
    cancelCurrent(key);
    if (enabled()) updateTurn(key, requestId);
    return (sessionId: string, messageId: string) => offer(sessionId, messageId, requestId, key);
  };

  const text = () => {
    if (!enabled()) return '';
    const messageId = visibleReplyId();
    const prediction = composerDrafts.get(scope()).prediction;
    return messageId && prediction?.messageId === messageId ? prediction.text : '';
  };
  const isGenerating = () => {
    const messageId = visibleReplyId();
    return Boolean(enabled() && messageId && pending().get(scope())?.messageId === messageId);
  };
  const dismiss = () => composerDrafts.update(scope(), { prediction: undefined });

  return { text, isGenerating, dismiss, beginTurn, offer, forgetTurn, cancelCurrent };
}
