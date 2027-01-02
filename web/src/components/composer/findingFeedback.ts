import { getFollowUp, type FeedbackPayload } from '../../api/findingReviews';
import type { AttachedFile } from '../../stores/composer';
import { isFindingFeedback } from './findingDraft';

export { feedbackLabel, feedbackPayload, isFindingFeedback } from './findingDraft';
export const feedbackHint =
  '请等本轮结束后，在原课题的普通原生会话中单独发送退修批注，移除其他附件、引用和技能。';
export const feedbackPrompt =
  '请逐条核对批注，只起草修订建议，写清依据和缺少的材料。不要调用工具或改写正式结论。';

// Drafts contain a pointer and the user's notes. The excerpt is resolved on
// the server for the admitted turn only, never copied into local storage.
export async function checkFeedback(
  files: AttachedFile[],
  session: string,
  workspace: string,
  project: string
) {
  const selection = files.filter(isFindingFeedback);
  if (selection.length !== 1) throw Error('请一次发送一组结论退修批注，其他草稿可保留。');
  const data: FeedbackPayload = JSON.parse(selection[0].content || '{}');
  if (
    data.schema !== 'finding-feedback.v1' ||
    session !== data.session_id ||
    workspace !== data.workspace_id ||
    !project ||
    project !== data.research_id
  )
    throw Error('退修来源已不可访问，请移除此引用或回到原会话。');
  const item = await getFollowUp(data);
  if (
    !item.source ||
    item.closed ||
    item.total ||
    item.revision !== data.revision ||
    item.source_version !== data.source_version
  )
    throw Error(item.notice || '退修已提交或版本发生变化，请移除此引用并重新核对。');
}
