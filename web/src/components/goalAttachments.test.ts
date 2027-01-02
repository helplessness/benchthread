import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';

describe('goal composer attachment wiring', () => {
  const source = readFileSync(new URL('./MessageInput.tsx', import.meta.url), 'utf8');
  const start = source.indexOf('// Capture sticky context', source.indexOf('const handleSubmit'));
  const branch = source.slice(start, source.indexOf('const submittedSessionId', start));

  it('sends the shared attachment payload without an attachment prohibition', () => {
    expect(branch).toContain('submitGoalMessage(finalMessage, {...sources, round_ref: submittedRound,');
    expect(branch).toContain('ticket ? { draftHeaders: ticket.headers } : {}');
    for (const field of ['research_context:', 'wiki_context:', 'file_refs: fileRefs']) expect(branch).toContain(field);
    expect(branch).not.toContain('attachedFiles().length');
    expect(branch).toContain('selectedSkills().length');
    expect(branch).toContain('filter(isImageAttachment).length > 2');
  });

  it('clears only the successful unchanged draft in its original session', () => {
    expect(branch).toContain("ticket = await reserve('goal', finalMessage, generateId())");
    expect(branch).toContain('const done = await submitGoalMessage(finalMessage');
    expect(branch).toContain("if (ticket) await local?.settle(ticket, done ? 'confirm' : 'unsent')");
    expect(branch).toContain('if (done) {');
    expect(branch).toContain('if (identity !== composerIdentity() || !sessionId) return;');
    expect(branch).toContain('if (!ticket && sessionId === sessionIdForInput()');
    expect(branch).toContain('if (isGuidance && sessionId === sessionIdForInput())');
    expect(branch).toContain('buildFinalMessage() === finalMessage) resetComposer()');
    const panel = readFileSync(new URL('./GoalModePanel.tsx', import.meta.url), 'utf8');
    expect(panel).toContain('const limit = active() ? 2000 : 4000');
    expect(panel).toContain('将内容附件切换为路径模式');
  });
  it('quotes a completed run without assuming a provider or authorizing submission', () => {
    const panel = readFileSync(new URL('./ResearchSessionPanel.tsx', import.meta.url), 'utf8');
    expect(panel).toContain("!item.frozen_at && !readOnly() && run.lifecycle_status === 'completed'");
    expect(panel).toContain('不要提交计算。');
    expect(panel).toContain('research_id:props.researchId, experiment_id:item.experiment_id, run_id:run.run_id');
    expect(panel).not.toContain('Boltz 计算轮次');
  });

  it('keeps time and round extensions independent and explicitly submitted', () => {
    const panel = readFileSync(new URL('./GoalModePanel.tsx', import.meta.url), 'utf8');
    expect(panel).toContain('extra_rounds: extraRounds(), extra_minutes: extraMinutes()');
    expect(panel).toContain('增加轮次');
    expect(panel).toContain('增加时间（分钟）');
    expect(panel).toContain('增加预算并继续');
    expect(panel).not.toContain('extra_rounds: 4, extra_minutes: 15');
  });
});
