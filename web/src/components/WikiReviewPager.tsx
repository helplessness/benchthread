import { For, Show } from 'solid-js';

export default function WikiReviewPager(props: {
  label: string; total: number; size: number; page: number; compact?: boolean; controls?: string;
  move: (page: number) => void; resize?: (size: number) => void;
}) {
  const pages = () => Math.max(1, Math.ceil(props.total / props.size));
  return <Show when={props.compact ? pages() > 1 : props.total > 5}>
    <nav aria-label={props.label + '分页'} class="flex flex-wrap items-center gap-2 py-2 text-xs text-[#bdc8d1]">
      <span aria-live="polite" title={props.label+'共 '+props.total+' 条'}>{props.compact?'':props.label+' '+props.total+' · '}{props.page + 1}/{pages()}</span>
      <button type="button" data-hint="" aria-label={props.label+'上一页'} aria-controls={props.controls} class="min-h-8 px-2 disabled:opacity-40" disabled={!props.page} onClick={() => props.move(props.page - 1)}>‹</button>
      <button type="button" data-hint="" aria-label={props.label+'下一页'} aria-controls={props.controls} class="min-h-8 px-2 disabled:opacity-40" disabled={props.page + 1 >= pages()} onClick={() => props.move(props.page + 1)}>›</button>
      <Show when={!props.compact && props.resize}>{resize=><select aria-label={props.label + '每页数量'} class="min-h-8 rounded bg-[#11171b]" value={props.size}
        onChange={e => {resize()(Number(e.currentTarget.value)); props.move(0);}}>
        <For each={[5, 10, 15, 20, 50]}>{size => <option value={size}>{size} 条/页</option>}</For>
      </select>}</Show>
    </nav>
  </Show>;
}
