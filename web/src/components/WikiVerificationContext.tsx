import { For, Show } from 'solid-js';
import type { VerifySuggestion } from '../api/paperWiki';

/** Read-only, server-selected text. No Markdown links from untrusted PDF text. */
export default function WikiVerificationContext(props: {sources?:VerifySuggestion['context']}) {
  const sources=()=>props.sources?.filter(s=>s.caption||s.notes||s.headers?.length||s.nearby) || [];
  return <Show when={sources().length}>
    <details class="wv-basis">
      <summary>核对所用原文</summary>
      <For each={sources()}>{s=><div>
        <Show when={s.page}><strong>第 {s.page} 页</strong></Show>
        <Show when={s.caption}><p>表题 · {s.caption}</p></Show>
        <Show when={s.headers?.length}><p>列名 · {s.headers?.join(' ｜ ')}</p></Show>
        <Show when={s.notes}><p>表注 · {s.notes}</p></Show>
        <Show when={s.nearby}><p>同页节选 · {s.nearby}</p></Show>
      </div>}</For>
    </details>
  </Show>;
}
