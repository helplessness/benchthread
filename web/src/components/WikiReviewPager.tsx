import { For, Show } from 'solid-js';

export default function WikiReviewPager(props: {
  label: string; total: number; size: number; page: number;
  move: (page: number) => void; resize: (size: number) => void;
}) {
  const pages = () => Math.max(1, Math.ceil(props.total / props.size));
  return <Show when={props.total > 5}>
    <nav aria-label={props.label + '分页'} class="flex flex-wrap items-center gap-2 py-2 text-xs text-[#bdc8d1]">
      <span aria-live="polite">{props.label} {props.total} · {props.page + 1}/{pages()}</span>
      <button aria-label={props.label+'上一页'} class="min-h-8 px-2 disabled:opacity-40" disabled={!props.page} onClick={() => props.move(props.page - 1)}>‹</button>
      <button aria-label={props.label+'下一页'} class="min-h-8 px-2 disabled:opacity-40" disabled={props.page + 1 >= pages()} onClick={() => props.move(props.page + 1)}>›</button>
      <select aria-label={props.label + '每页数量'} class="min-h-8 rounded bg-[#11171b]" value={props.size}
        onChange={e => {props.resize(Number(e.currentTarget.value)); props.move(0);}}>
        <For each={[5, 10, 15, 20, 50]}>{size => <option value={size}>{size} 条/页</option>}</For>
      </select>
    </nav>
  </Show>;
}
