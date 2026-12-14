import { For, Index, Show, Suspense, createMemo, createSignal, lazy } from 'solid-js';
import { preserveRows } from '../utils/preserveRows';
import { sessionStore } from '../stores/session';
import {
  getPresentedImageUrl,
  groupCanvasResults,
  type CanvasContentBlock,
  type MessageContentBlock,
  type PageContentBlock,
  type ResearchCompareBlock as Comparison,
} from '../utils/contentBlocks';
import DataTableBlock from './DataTableBlock';
import { ZoomableImage } from './ImageLightbox';
import SmartResult from './SmartResult';
import JobSummaryBlock from './JobSummaryBlock';

const McpAppHost = lazy(() => import('./McpAppHost'));
const CanvasBlock = lazy(() => import('./CanvasBlock'));
const IntelligentPageBlock = lazy(() => import('./IntelligentPageBlock'));
const ResearchCompareBlock = lazy(() => import('./ResearchCompareBlock'));

type StructuredContentBlocksProps = {
  blocks?: MessageContentBlock[];
  class?: string;
  allowSessionActions?: boolean;
};

export default function StructuredContentBlocks(props: StructuredContentBlocksProps) {
  const canvases = createMemo(() => groupCanvasResults(props.blocks || []));
  // Replayed messages may contain fresh objects for the same immutable results.
  // Keep active readers and unsaved inputs, never across sessions or versions.
  const pages = createMemo<PageContentBlock[]>(previous => preserveRows(
    previous, (props.blocks || []).filter(b => b.type === 'intelligent_page'),
    b => JSON.stringify([b.session_id, b.page_id, b.revision_id]),
  ), []);
  const comparisons = createMemo<Comparison[]>(previous => preserveRows(
    previous, (props.blocks || []).filter(b => b.type === 'research_compare'),
    b => JSON.stringify([b.session_id, b.run_id, b.result_digest]),
  ), []);
  const smartCount = () => pages().length + comparisons().length + canvases().length;
  const [showAll, setShowAll] = createSignal(false);
  const selections = createMemo(() => (props.blocks || []).filter(b => b.type === 'result_selection'));
  const images = createMemo(() =>
    (Array.isArray(props.blocks) ? props.blocks : []).filter((block) => block.type === 'image')
  );
  const mcpApps = createMemo(() =>
    props.allowSessionActions === false ? [] : (Array.isArray(props.blocks) ? props.blocks : []).filter((block) => block.type === 'mcp_app')
  );
  const artifacts = createMemo(() =>
    (Array.isArray(props.blocks) ? props.blocks : []).filter((block) => block.type === 'artifact')
  );
  const jobSummaries = createMemo(() =>
    (Array.isArray(props.blocks) ? props.blocks : []).filter((block) => block.type === 'job_summary')
  );
  const dataTables = createMemo(() =>
    (Array.isArray(props.blocks) ? props.blocks : []).filter((block) => block.type === 'data_table')
  );
  const [failedAssets, setFailedAssets] = createSignal<Set<string>>(new Set());
  const markFailed = (assetId: string) => {
    setFailedAssets((current) => new Set([...current, assetId]));
  };

  return (
    <Show when={
      smartCount() > 0 || selections().length > 0 || images().length > 0
      || mcpApps().length > 0
      || artifacts().length > 0
      || jobSummaries().length > 0
      || dataTables().length > 0
    }>
      <div class={`space-y-3 ${props.class || ''}`.trim()}>
        <Show when={smartCount() > 0}>
          <div class="smart-results" role="group" aria-label="交互内容" data-expanded={showAll()}>
            <For each={pages()}>{block => <SmartResult kind="page" title={block.title}>
              <IntelligentPageBlock block={block} allowSessionActions={props.allowSessionActions} />
            </SmartResult>}</For>
            <For each={comparisons()}>{block => <SmartResult kind="comparison" title={block.title}>
              <ResearchCompareBlock block={block} allowSessionActions={props.allowSessionActions} />
            </SmartResult>}</For>
            <Index each={canvases()}>{group =>
              <Show when={JSON.stringify([group()[0]!.session_id, group()[0]!.title])} keyed>{_key =>
                <SmartResult kind="diagram" title={group()[0]!.title} count={group().length}>
                  <CanvasResults blocks={group()} allowSessionActions={props.allowSessionActions} />
                </SmartResult>}
              </Show>}
            </Index>
            <Show when={smartCount() > 3}>
              <button type="button" class="smart-results-more" aria-expanded={showAll()} onClick={() => setShowAll(v => !v)}>
                {showAll() ? '收起更多内容' : `另有 ${smartCount() - 3} 项，展开查看`}
              </button>
            </Show>
          </div>
        </Show>
        <For each={selections()}>{block => <div role="status" class="rounded-xl border border-green-700 p-3 text-sm">
          <div>{block.fallback}</div>
          <For each={block.items}>{item => <div class="mt-1 text-xs text-[#9faeb7]">
            <span>{item.label} · {item.item_id}</span>
            <For each={Object.entries(item.metrics || {}).slice(0, 8)}>{([key, value]) => <span class="ml-3">{key}: {String(value ?? '—')}</span>}</For>
          </div>}</For>
        </div>}</For>
        <For each={jobSummaries()}>
          {(block) => <JobSummaryBlock block={block} />}
        </For>
        <For each={dataTables()}>
          {(block) => <DataTableBlock block={block} />}
        </For>
        <For each={images()}>
          {(block) => (
            <figure class="overflow-hidden rounded-2xl border border-[#2a3136] bg-[#0f1418]">
              <Show
                when={!failedAssets().has(block.asset_id)}
                fallback={
                  <div class="px-4 py-3 text-sm text-[#ffb6b0]">
                    图片资源当前不可用：{block.caption || block.alt || block.path}
                  </div>
                }
              >
                <button
                  type="button"
                  class="block w-full cursor-zoom-in bg-[#0b1013] text-left"
                  title={`打开图片文件：${block.path}`}
                  onClick={() => sessionStore.requestFilePreview(block.path)}
                  disabled={props.allowSessionActions === false}
                >
                  <ZoomableImage
                    class="mx-auto block max-h-[72vh] max-w-full object-contain"
                    src={getPresentedImageUrl(block)}
                    alt={block.alt || block.caption || '图片'}
                    downloadName={block.path}
                    loading="lazy"
                    onError={() => markFailed(block.asset_id)}
                  />
                </button>
              </Show>
              <Show when={block.caption}>
                <figcaption class="border-t border-[#2a3136] px-4 py-2.5 text-xs leading-relaxed text-[#9faeb7]">
                  {block.caption}
                </figcaption>
              </Show>
            </figure>
          )}
        </For>
        <For each={mcpApps()}>
          {(block) => (
            <Suspense
              fallback={
                <div
                  data-testid="mcp-app-loading"
                  class="rounded-2xl border border-[#2a3136] bg-[#0f1418] px-4 py-4 text-sm text-[#9faeb7]"
                >
                  正在加载交互界面…
                </div>
              }
            >
              <McpAppHost block={block} />
            </Suspense>
          )}
        </For>
        <For each={artifacts()}>
          {(block) => (
            <a
              href={block.uri}
              download={block.title}
              data-testid="artifact-download"
              class="flex items-center justify-between gap-3 rounded-2xl border border-[#2a3136] bg-[#0f1418] px-4 py-3 text-left transition-colors hover:border-[#7bd0ff]/40 hover:bg-[#121a1f]"
            >
              <span class="min-w-0">
                <span class="block truncate text-sm font-semibold text-[#dce7ed]">{block.title}</span>
                <span class="block truncate text-xs text-[#83929b]">{block.media_type}</span>
              </span>
              <span class="shrink-0 text-xs font-semibold text-[#8ed5ff]">下载</span>
            </a>
          )}
        </For>
      </div>
    </Show>
  );
}

function CanvasResults(props: { blocks: CanvasContentBlock[]; allowSessionActions?: boolean }) {
  const [selected, setSelected] = createSignal('');
  const current = () => props.blocks.find(block=>block.canvas_id===selected()) || props.blocks[props.blocks.length-1];
  const identity = () => current() && JSON.stringify([current()!.session_id, current()!.canvas_id, current()!.revision_id]);
  return <Show when={identity()} keyed>{(_id)=><Suspense fallback={<div role="status">正在加载画布…</div>}>
    <CanvasBlock block={current()!} alternatives={props.blocks} onAlternative={setSelected} allowSessionActions={props.allowSessionActions} />
  </Suspense>}</Show>;
}
