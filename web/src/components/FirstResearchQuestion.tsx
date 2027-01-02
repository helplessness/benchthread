import { Show, createSignal, onCleanup } from 'solid-js';
import { explain, researchWriter } from '../api/researchControl';
import './ResearchControls.css';

export default function FirstResearchQuestion(props: { workspaceId: string; onStarted: (researchId: string) => void }) {
  const [text, setText] = createSignal('');
  const [pending, setPending] = createSignal(false);
  const [error, setError] = createSignal('');
  const save = researchWriter(props.workspaceId);
  let disposed = false;
  onCleanup(() => { disposed = true; });

  async function submit(event: SubmitEvent) {
    event.preventDefault();
    const question = text().trim();
    if (!question || pending()) return;
    setPending(true);
    setError('');
    try {
      const result = await save<{research_id: string}>('/first-question', { text: question }, 0);
      if (!disposed) props.onStarted(result.research_id);
    } catch (cause) {
      if (!disposed) setError(explain(cause));
    } finally {
      if (!disposed) setPending(false);
    }
  }

  return <form class="rd rd-first-question" aria-label="从一个问题开始" onSubmit={submit}>
    <label>想弄清什么？
      <input type="text" value={text()} maxLength={160} required disabled={pending()}
        placeholder="用一句话写下你的问题" onInput={event => setText(event.currentTarget.value)} />
    </label>
    <div class="rd-actions">
      <button class="rd-primary" type="submit" disabled={pending() || !text().trim()}>
        {pending() ? '正在保存…' : '创建课题并跟踪'}
      </button>
      <small>问题会成为课题名称。默认手动复查，不启动实验或后台分析。</small>
    </div>
    <Show when={error()}><p role="alert" class="rd-error">{error()}</p></Show>
  </form>;
}
