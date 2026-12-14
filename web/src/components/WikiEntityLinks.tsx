import { For, Show, createEffect, createSignal } from 'solid-js';
import { searchWikiPages, type WikiLinkChoice, type WikiLinkMention, type WikiLinkOptions, type WikiLinkTarget } from '../api/paperWiki';

type Props = {
  workspaceId: string;
  initialMention?: string;
  initialMatches?: WikiLinkMention[];
  load: (mention: string) => Promise<WikiLinkOptions>;
  choices: WikiLinkChoice[];
  onChange: (choices: WikiLinkChoice[]) => void;
};

export default function WikiEntityLinks(props: Props) {
  const [mention, setMention] = createSignal(props.initialMention || '');
  const [matches, setMatches] = createSignal<WikiLinkOptions['mentions']>(props.initialMatches || []);
  createEffect(() => {
    if (props.initialMatches) setMatches(props.initialMatches);
  });
  const [targetQuery, setTargetQuery] = createSignal('');
  const [targets, setTargets] = createSignal<WikiLinkTarget[]>([]);
  const [message, setMessage] = createSignal('');
  const [busy, setBusy] = createSignal(false);

  const run = async (action: () => Promise<void>) => {
    setBusy(true);
    setMessage('');
    try {
      await action();
    } catch (error) {
      setMessage(error instanceof Error ? error.message : '暂时无法读取链接候选');
    } finally {
      setBusy(false);
    }
  };
  const findMentions = (text: string) => run(async () => {
    const result = await props.load(text.trim());
    setMatches(result.mentions);
    if (!result.mentions.length) setMessage('没有找到可链接的位置。可输入正文中的准确文字再查找。');
  });
  const choose = (item: WikiLinkOptions['mentions'][number], pageId: string) => {
    const rest = props.choices.filter(choice => choice.start !== item.start);
    props.onChange(pageId ? [...rest, { start: item.start, label: item.label, page_id: pageId }] : rest);
  };
  const uniqueSuggestions = () => (props.initialMatches || []).filter(
    item => item.targets.length === 1 && !props.choices.some(choice => choice.start === item.start),
  );
  const adoptUnique = () => props.onChange([
    ...props.choices,
    ...uniqueSuggestions().map(item => ({
      start: item.start, label: item.label, page_id: item.targets[0].page_id,
    })),
  ]);

  return <section class="my-3 space-y-3 rounded-lg border border-[#303539] p-3 text-xs">
    <form class="flex flex-wrap items-end gap-2" onSubmit={event => { event.preventDefault(); void findMentions(mention()); }}>
      <label class="min-w-0 flex-1">正文中的文字
        <input class="mt-1 block w-full rounded border bg-transparent px-2 py-2" value={mention()} onInput={event => setMention(event.currentTarget.value)} maxlength={500} />
      </label>
      <button class="min-h-9 rounded border px-3" disabled={busy() || !mention().trim()}>查找位置</button>
      <button type="button" class="min-h-9 rounded border px-3" disabled={busy()} onClick={() => void findMentions('')}>扫描正文</button>
    </form>
    <Show when={uniqueSuggestions().length}>
      <div class="flex flex-wrap items-center justify-between gap-2 rounded border border-[#38bdf8]/20 bg-[#38bdf8]/5 px-2 py-1.5">
        <span>导入时发现 {uniqueSuggestions().length} 条唯一候选；采用后仍需批准 Proposal 才会写入。</span>
        <button type="button" class="min-h-8 rounded border px-2" disabled={busy()} onClick={adoptUnique}>采用唯一候选</button>
      </div>
    </Show>
    <Show when={matches().length}>
      <form class="flex flex-wrap items-end gap-2" onSubmit={event => {
        event.preventDefault();
        void run(async () => {
          const result = await searchWikiPages(targetQuery().trim(), props.workspaceId);
          setTargets(result.hits);
          if (!result.hits.length) setMessage('没有找到目标条目。');
        });
      }}>
        <label class="min-w-0 flex-1">搜索其他目标条目
          <input class="mt-1 block w-full rounded border bg-transparent px-2 py-2" value={targetQuery()} onInput={event => setTargetQuery(event.currentTarget.value)} />
        </label>
        <button class="min-h-9 rounded border px-3" disabled={busy() || !targetQuery().trim()}>搜索条目</button>
      </form>
      <For each={matches()}>{item => {
        const options = () => [...new Map([...item.targets, ...targets()].map(target => [target.page_id, target])).values()];
        return <label class="block border-t border-[#303539] pt-2">
          <span class="block break-words leading-relaxed">{item.excerpt}</span>
          <select class="mt-2 w-full rounded border bg-[#11171b] px-2 py-2 text-[#dee3e8]" aria-label={`「${item.label}」的目标条目`} value={props.choices.find(choice => choice.start === item.start)?.page_id || ''} onChange={event => choose(item, event.currentTarget.value)}>
            <option value="">保留普通文字</option>
            <For each={options()}>{target => <option value={target.page_id}>{target.title} · {target.page_type} · {target.page_id.startsWith('@') ? '本次提议新建' : target.page_id}</option>}</For>
          </select>
        </label>;
      }}</For>
    </Show>
    <div class="flex flex-wrap items-center justify-between gap-2">
      <span role="status">{busy() ? '正在查找…' : message()}</span>
      <Show when={props.choices.length}>
        <button type="button" class="underline" onClick={() => props.onChange([])}>清除已选 {props.choices.length} 条链接</button>
      </Show>
    </div>
  </section>;
}
