import { For, Show, createSignal } from 'solid-js';
import {
  searchWikiSourceRows,
  stageWikiSourceFile,
  suggestWikiSourceClaim,
  uploadWikiSourceFile,
  type AnswerPage,
  type WikiSourceRow,
  type WikiSourceUpload,
} from '../api/paperWiki';

type Props = {
  workspaceId: string;
  page: AnswerPage | null;
  pages?: AnswerPage[];
  initialStatement?: string;
  onClose: () => void;
  onStaged: (result: { proposal_id: string; status: string; statement: string }) => void;
};

export default function WikiFileSourceDialog(props: Props) {
  const [targetPageId, setTargetPageId] = createSignal(props.page?.page_id || '');
  const [uploaded, setUploaded] = createSignal<WikiSourceUpload>();
  const [selected, setSelected] = createSignal<WikiSourceRow>();
  const [statement, setStatement] = createSignal(props.initialStatement || '');
  const [suggestion, setSuggestion] = createSignal('');
  const [section, setSection] = createSignal('');
  const [uploading, setUploading] = createSignal(false);
  const [searching, setSearching] = createSignal(false);
  const [suggesting, setSuggesting] = createSignal(false);
  const [busy, setBusy] = createSignal(false);
  const [error, setError] = createSignal('');
  const [query, setQuery] = createSignal('');
  const [searchRows, setSearchRows] = createSignal<WikiSourceRow[]>([]);
  const [searched, setSearched] = createSignal(false);

  const rows = () => searched() ? searchRows() : uploaded()?.preview.rows || [];
  const targetPage = () => (props.pages || []).find(item => item.page_id === targetPageId())
    || (props.page?.page_id === targetPageId() ? props.page : null);

  const suggestForRow = async (row: WikiSourceRow, source = uploaded()) => {
    if (!source || suggesting()) return;
    setSuggesting(true); setError('');
    try {
      const result = await suggestWikiSourceClaim(props.workspaceId, {
        page_id: targetPage()?.page_id,
        path: source.path,
        locator: row.locator,
        quote: row.text,
        title: source.title,
        headers: row.headers,
        existing: statement(),
      });
      if (row===selected() && source===uploaded()) setSuggestion(result.statement);
    } catch (e) {
      setError(e instanceof Error ? e.message : '生成结论失败，可以直接修改下方结论');
    } finally {
      setSuggesting(false);
    }
  };

  const chooseRow = (row: WikiSourceRow | undefined) => {
    setSelected(row);
    setSuggestion('');
  };

  const upload = async (file: File | undefined) => {
    if (!file || uploading()) return;
    setUploading(true); setError(''); chooseRow(undefined); setUploaded(undefined); setSearchRows([]); setSearched(false);
    try {
      const result = await uploadWikiSourceFile(props.workspaceId, file);
      setUploaded(result);
      if (result.preview.rows.length===1) chooseRow(result.preview.rows[0]);
    } catch (e) {
      setError(e instanceof Error ? e.message : '上传资料失败');
    } finally {
      setUploading(false);
    }
  };

  const search = async () => {
    const source = uploaded();
    const text = query().trim();
    if (!source || !text || searching()) return;
    setSearching(true); setError('');
    try {
      const result = await searchWikiSourceRows(props.workspaceId, source.sha256, text);
      setSearchRows(result.rows || []);
      setSearched(true);
      chooseRow(result.rows?.length===1?result.rows[0]:undefined);
    } catch (e) {
      setError(e instanceof Error ? e.message : '搜索资料失败');
    } finally {
      setSearching(false);
    }
  };

  const submit = async () => {
    const page = targetPage();
    const source = uploaded();
    const row = selected();
    if (!page) { setError('请先在 Wiki 中打开一个页面'); return; }
    if (!source || !row) { setError('请选择文件中的一个位置'); return; }
    if (!statement().trim()) { setError('请填写要写入的结论'); return; }
    setBusy(true); setError('');
    try {
      const result = await stageWikiSourceFile(props.workspaceId, {
        page_id: page.page_id,
        revision: page.revision,
        statement: statement().trim(),
        path: source.path,
        locator: row.locator,
        quote: row.text,
        title: source.title,
        section: section().trim(),
        review_only: true,
      });
      props.onStaged(result);
    } catch (e) {
      setError(e instanceof Error ? e.message : '提交资料失败');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div class="fixed inset-0 z-[210] flex items-center justify-center bg-black/70 p-3 md:p-6" onClick={event => { if (!busy() && event.target === event.currentTarget) props.onClose(); }}>
      <section role="dialog" aria-modal="true" aria-labelledby="wiki-file-source-title" class="tcode-scrollbar max-h-[92vh] w-full max-w-3xl overflow-y-auto rounded-2xl border border-[#3e484f] bg-[#11171b] p-5 shadow-2xl">
        <div class="flex items-start justify-between gap-4 border-b border-[#2a3136] pb-3">
          <div>
            <div class="text-[10px] uppercase tracking-[0.16em] text-[#8ed5ff]">资料文件</div>
            <h2 id="wiki-file-source-title" class="mt-1 text-lg font-semibold">从文件保存一条结论</h2>
            <label class="mt-2 block text-xs text-[#9faeb7]">目标页面
              <select class="mt-1 block w-full rounded-lg border border-[#303539] bg-[#0f1418] px-3 py-2 text-xs" value={targetPageId()} onChange={event => setTargetPageId(event.currentTarget.value)}>
                <option value="">选择一个 Wiki 页面</option>
                <For each={props.pages || []}>{item => <option value={item.page_id}>{item.title}</option>}</For>
              </select>
            </label>
            <Show when={!targetPage()}><p class="mt-1 text-xs text-[#ffc176]">请选择目标页面。</p></Show>
          </div>
          <button type="button" aria-label="关闭资料文件" class="min-h-9 min-w-9 rounded border border-[#303539] text-[#bdc8d1]" disabled={busy()} onClick={props.onClose}>×</button>
        </div>

        <label class="mt-4 block text-xs text-[#9faeb7]">
          选择文件
          <input class="mt-1 block w-full rounded-lg border border-[#303539] bg-[#0f1418] p-2 text-xs" type="file" accept=".txt,.md,.csv,.tsv,.xlsx" disabled={uploading() || busy()} onChange={event => void upload(event.currentTarget.files?.[0])} />
        </label>
        <Show when={uploading()}><p class="mt-2 text-xs text-[#8ed5ff]">正在读取文件…</p></Show>

        <Show when={uploaded()}>
          {source => <div class="mt-4">
            <div class="flex flex-wrap items-center justify-between gap-2 text-xs text-[#9faeb7]">
              <span>{source().title} · {source().preview.kind.toUpperCase()} · 已索引 {source().indexed_rows} 行</span>
              <span>{source().preview.truncated ? `预览前 ${source().preview.limit} 行，可搜索全部` : `共 ${source().preview.rows.length} 行`}</span>
            </div>
            <div class="mt-2 rounded-lg border border-[#2a3136] bg-[#0f1418] px-3 py-2 text-xs text-[#bdc8d1]">
              <Show when={selected()} fallback={<span class="text-[#ffc176]">请选择一个文件位置。</span>}>
                {row => <span>{row().locator} · {row().text}</span>}
              </Show>
            </div>
            <details open={source().preview.rows.length!==1} class="mt-2 text-xs text-[#9faeb7]">
              <summary class="cursor-pointer">选择或搜索原文行</summary>
              <div class="mt-2 flex gap-2">
                <input class="min-w-0 flex-1 rounded-lg border border-[#303539] bg-[#0f1418] px-3 py-2 text-xs" placeholder="在文件中搜索，例如 H334N" value={query()} onInput={event => { setQuery(event.currentTarget.value); setSearched(false); }} onKeyDown={event => { if (event.key === 'Enter') void search(); }} />
                <button type="button" class="min-h-9 rounded border border-[#303539] px-3 text-xs disabled:opacity-50" disabled={searching()} onClick={() => void search()}>{searching() ? '搜索中…' : '搜索'}</button>
              </div>
              <div class="tcode-scrollbar mt-2 max-h-40 space-y-1 overflow-y-auto rounded-lg border border-[#2a3136] bg-[#0f1418] p-2">
                <For each={rows()}>{row => (
                  <button type="button" disabled={searching()||busy()} class={`block w-full rounded-md border px-3 py-2 text-left text-xs disabled:opacity-60 ${selected()?.locator === row.locator ? 'border-[#38bdf8]/40 bg-[#38bdf8]/10 text-[#d8f1ff]' : 'border-transparent text-[#bdc8d1] hover:border-[#303539]'}`} onClick={() => chooseRow(row)}>
                    <span class="mr-2 text-[10px] text-[#6f7d87]">{row.locator}</span>
                    <span class="whitespace-pre-wrap break-words">{row.text}</span>
                  </button>
                )}</For>
                <Show when={!rows().length}><p class="p-3 text-xs text-[#6f7d87]">没有匹配的行。</p></Show>
              </div>
            </details>
          </div>}
        </Show>

        <div class="mt-4 flex items-center justify-between text-xs">
          <label for="wiki-file-claim">整理到 Wiki 的结论</label>
          <Show when={selected()}>{row=>
            <button class="min-h-9 px-2 text-[#8ed5ff]" disabled={suggesting()||busy()||!!suggestion()}
              onClick={()=>void suggestForRow(row())}>{suggesting()?'正在起草…':suggestion()?'已有草稿':'请 Agent 起草'}</button>
          }</Show>
        </div>
        <textarea id="wiki-file-claim" class="mt-1 h-24 w-full rounded-lg border border-[#303539] bg-[#0f1418] p-3 text-xs text-[#dee3e8]" value={statement()} onInput={event => setStatement(event.currentTarget.value)} placeholder="写下需要补充的结论"/>
        <Show when={suggestion()}><div class="text-xs">
          <p>{suggestion()}</p>
          <button class="min-h-9 px-2 text-[#8ed5ff]" onClick={()=>{setStatement(suggestion());setSuggestion('');}}>用此草稿替换</button>
          <button class="min-h-9 px-2" onClick={()=>setSuggestion('')}>舍弃</button>
        </div></Show>
        <label class="mt-3 block text-xs text-[#9faeb7]">
          放到哪个章节（可选）
          <input class="mt-1 block w-full rounded-lg border border-[#303539] bg-[#0f1418] px-3 py-2 text-xs" value={section()} onInput={event => setSection(event.currentTarget.value)} placeholder="例如 动力学" />
        </label>

        <Show when={error()}><p role="alert" class="mt-3 rounded border border-[#da3633]/30 bg-[#da3633]/8 px-3 py-2 text-xs text-[#ffb6b0]">{error()}</p></Show>
        <div class="mt-4 flex flex-wrap justify-end gap-2">
          <button type="button" class="min-h-10 rounded-lg border border-[#303539] px-4 text-xs" disabled={busy()} onClick={props.onClose}>取消</button>
          <button type="button" class="min-h-10 rounded-lg border border-[#38b46a]/35 bg-[#38b46a]/12 px-4 text-xs font-semibold text-[#9ee6bb] disabled:opacity-50" disabled={busy() || uploading() || suggesting() || searching() || !targetPage() || !selected() || !statement().trim()} onClick={() => void submit()}>{busy() ? '正在提交…' : '提交审核'}</button>
        </div>
        <p class="mt-3 text-[10px] text-[#6f7d87]">提交后进入审核，不会直接修改 Wiki。</p>
      </section>
    </div>
  );
}
