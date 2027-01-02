import { workspaceStorage } from '../siteSession';
import type { Message } from '../stores/session';
import { composerIdentity } from '../stores/composer';

/** A child owns its transcript and sends. It is never the global active chat. */
export interface SideChatActions {
  readonly sessionId: string;
  readonly parentId: string;
  readonly messages: Message[];
  readonly running: boolean;
  isCurrent: () => boolean;
  submit: (text: string, editMessageId?: string) => Promise<void>;
  refresh: () => Promise<void>;
}

export const sideChatSelectionKey = (parentId: string) => `tcode-side-chat-v1:${JSON.stringify([composerIdentity(), parentId])}`;
export { sideDraftKey as sideChatDraftKey } from '../stores/composer';

export function readSideChatSelection(parentId: string): string | null {
  try { return workspaceStorage().getItem(sideChatSelectionKey(parentId)); } catch { return null; }
}
export function saveSideChatSelection(parentId: string, sideId: string): void {
  try { workspaceStorage().setItem(sideChatSelectionKey(parentId), sideId); } catch { /* Keep working when storage is unavailable. */ }
}

/** Reconcile live public text without putting side messages into the main store. */
export function applySideChatText(messages: Message[], event: Record<string, any>): Message[] {
  if (event.kind === 'model_output.superseded') return messages.filter(m => m.id !== event.message_id);
  if (event.kind !== 'model_output' || !event.message_id) return messages;
  const index = messages.findIndex(m => m.id === event.message_id);
  const previous = index >= 0 ? messages[index] : undefined;
  const content = typeof event.content === 'string' ? event.content : (previous?.content || '') + String(event.delta || '');
  const message: Message = {
    ...previous, id: event.message_id, role: 'assistant', content,
    presentation: typeof event.presentation === 'string' ? event.presentation : previous?.presentation,
  };
  return index < 0 ? [...messages, message] : messages.map((m, i) => i === index ? message : m);
}
