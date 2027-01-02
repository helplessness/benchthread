import type { FeedbackPayload, FeedbackRef } from '../../api/findingReviews';
import type { AttachedFile } from '../../stores/composer';
import { generateId } from '../../utils/id';
import { formatSmartReference, splitSmartReferences } from './smartReference';

export const feedbackLabel = '结论退修 · ';
export const isFindingFeedback = (file: AttachedFile) =>
  file.source === 'smart' && file.name.startsWith(feedbackLabel);

export function feedbackPayload(
  ref: FeedbackRef,
  item: Pick<FeedbackPayload, 'source_version' | 'revision'>,
  comments: string[]
): FeedbackPayload {
  return {
    schema: 'finding-feedback.v1',
    session_id: ref.session_id,
    workspace_id: ref.workspace_id,
    research_id: ref.research_id,
    review_id: ref.review_id,
    source_version: item.source_version,
    revision: item.revision,
    comments: comments.map((comment, i) => ({ id: 'C' + (i + 1), comment: comment.trim() })),
  };
}

// The native editor reserves text, not attachments. Keep just the user's
// notes and their versioned address in the existing reference format.
function notes(content: string, workspace: string, session: string): FeedbackPayload | undefined {
  try {
    const data: FeedbackPayload = JSON.parse(content);
    if (data.schema !== 'finding-feedback.v1' || data.workspace_id !== workspace ||
        data.session_id !== session || !workspace || !session ||
        ![data.review_id, data.research_id, data.source_version].every(k => typeof k === 'string' && k) ||
        !Number.isSafeInteger(data.revision) || !Array.isArray(data.comments) ||
        !data.comments.length || data.comments.length > 20 ||
        data.comments.some((n, i) => n.id !== 'C' + (i + 1) || typeof n.comment !== 'string' || !n.comment.trim()))
      return;
    return feedbackPayload(data, data, data.comments.map(n => n.comment));
  } catch { return; }
}

export function desktopDraftText(text: string, file: AttachedFile | undefined, workspace: string, session: string) {
  if (!file || !isFindingFeedback(file) || !file.content || file.sessionId !== session) return text;
  const data = notes(file.content, workspace, session);
  if (!data) return text;
  return text + '\n\n' + formatSmartReference(feedbackLabel + data.comments.length + ' 条', JSON.stringify(data));
}

export function readDesktopDraft(raw: string, workspace: string, session: string): { text: string; file?: AttachedFile } {
  if (!raw.includes(feedbackLabel)) return { text: raw };
  const { text, refs } = splitSmartReferences(raw);
  if (refs.length !== 1 || !refs[0].title.startsWith(feedbackLabel)) return { text: raw };
  const data = notes(refs[0].text, workspace, session);
  if (!data || refs[0].title !== feedbackLabel + data.comments.length + ' 条') return { text: raw };
  return { text, file: {
    id: generateId(), source: 'smart', mode: 'content', sessionId: session,
    name: refs[0].title, content: JSON.stringify(data),
    selectionSummary: data.comments.map(n => '[' + n.id + '] ' + n.comment).join('\n'),
  } };
}
