import { Show } from 'solid-js';
import type { ComposerDraft } from '../stores/composer';

export default function DraftSummary(props: { draft: ComposerDraft }) {
  const extras = () => [
    props.draft.files.length && `${props.draft.files.length} 个附件`,
    props.draft.structureRefs?.length && `${props.draft.structureRefs.length} 个位点`,
    props.draft.selectedSkills?.length && `${props.draft.selectedSkills.length} 个技能`,
    props.draft.roundRef && '已引用运行记录',
  ].filter(Boolean).join(' · ');
  return <section class="switch-draft">
    <h3>目标会话的草稿</h3>
    <p>{props.draft.text || (extras() ? '暂无文字' : '暂无草稿')}</p>
    <Show when={extras()}><small>{extras()}</small></Show>
    <Show when={props.draft.files.length}><small>{props.draft.files.map(item => item.name).join('、')}</small></Show>
  </section>;
}
