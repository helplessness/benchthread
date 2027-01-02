import { parseAsyncJobCompletionAlert, hideTargetId } from '../utils/asyncResultSummary';
import type { PresentedChatTurn } from '../utils/chatPresentation';
import { collectProcessTools } from '../utils/chatPresentation';
import { researchActionReceipts } from '../utils/researchAction';
import { wikiActionReceipts } from '../utils/wikiAction';
import { publishedFileAliases } from '../utils/inlineFiles';

export type Target = { kind: string; id: string; title: string; detail?: string; source_version?:string };
export type Note = { target: Target; text: string };
export function turnUser(turn: PresentedChatTurn) {
  return String(turn.user?.metadata?.model_call_user_id || turn.user?.id || '');
}
export function receipts(turn: PresentedChatTurn): Target[] {
  const messages = [...turn.processMessages, ...(turn.result ? [turn.result] : [])];
  const tools = collectProcessTools(messages).map((entry) => entry.tool);
  const rows: Target[] = [];
  const known = new Set<string>();
  const add = (kind: string, id: string, title: string, detail?: string, version?:string) => {
    const key = JSON.stringify([kind, id, version]);
    if (!id || known.has(key)) return;
    known.add(key);
    rows.push({ kind, id, title, detail, ...(version && {source_version:version}) });
  };
  for (const file of publishedFileAliases(tools).values()) add('产物', file, file);
  for (const tool of tools) {
    const meta = tool.metadata;
    if (tool.state !== 'completed' || tool.error || !meta) continue;
    if (
      tool.tool_name === 'mcp_job-protocol-mcp_submit_job' &&
      meta.accepted_async === true &&
      typeof meta.execution_id === 'string' &&
      /^exec-[a-f0-9]{32}$/.test(meta.execution_id)
    )
      add('计算', meta.execution_id, '已受理', meta.execution_id);
    if (tool.tool_name === 'paper_wiki_get_page' && Array.isArray(meta.topic_sources))
      for (const source of meta.topic_sources)
        if (source?.doc_id && source.title)
          add('文献', String(source.doc_id), String(source.title), String(source.path || ''));
  }
  for (const action of researchActionReceipts(tools))
    add(
      '研究',
      action.action_id || action.candidate_id || action.pack_id || action.title,
      action.title,
      action.message
    );
  for (const proposal of wikiActionReceipts(tools))
    add('Wiki', proposal.proposal_id, proposal.title, proposal.message);
  for (const message of messages) {
    if (message.role === 'assistant' && message.presentation === 'async_completion') {
      const done = parseAsyncJobCompletionAlert(message.content);
      if (done) {
        add('计算', done.identifier, done.title, hideTargetId(done.summary || done.state).slice(0, 500));
        for (const file of done.returnedFiles) add('产物', done.identifier + '/' + file, file);
      }
    }
    const sources = message.research_grounding?.sources;
    if (Array.isArray(sources))
      for (const [n, s] of sources.entries())
        if (s && typeof s === 'object')
          add(
            '证据',
            s.chunk_id ? JSON.stringify([s.asset_id, s.chunk_id]) : [message.id, n].join('/'),
            String(s.asset_title || s.asset_id || '研究资料'),
            [s.logical_path || s.object_id || s.chunk_id, s.line_start && '第 ' + s.line_start + ' 行']
              .filter(Boolean)
              .join(' · '),
            typeof s.source_version === 'string' ? s.source_version : undefined
          );
    const findings = message.verification?.findings || [];
    for (const [n, f] of findings.entries()) add('待核对', message.id + '/' + n, f.title, f.reason);
    if (!findings.length)
      for (const [n, text] of (message.verification?.issues || []).entries())
        add('待核对', message.id + '/issue/' + n, text);
  }
  return rows;
}
export function reviewPayload(session: string, turn: PresentedChatTurn, notes: Note[]) {
  return JSON.stringify({
    session_id: session,
    user_message_id: turnUser(turn),
    answer_id: turn.result?.id,
    comments: notes.map(({ target, text }) => ({
      ...target,
      detail: target.detail?.slice(0, 800),
      comment: text.trim(),
    })),
  });
}
