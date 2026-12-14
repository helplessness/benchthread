import { For, Show, type JSX } from 'solid-js';
import type { WikiPage, WikiReference } from '../api/paperWiki';
import type { WikiPdfTarget } from './WikiPdfDrawer';

type Props = {
  prose?: (text: string) => JSX.Element;
  page: WikiPage;
  onOpenPage: (id: string, trigger: HTMLElement) => void;
  onOpenPdf: (target: WikiPdfTarget) => void;
};

const doiUrl = (doi?: string | null) => doi && /^10\.\d{4,9}\/\S+$/i.test(doi)
  ? `https://doi.org/${encodeURI(doi)}` : '';

function ReferenceLinks(props: { source: WikiReference; onOpenPdf: Props['onOpenPdf']; pageNumber?: number }) {
  return (
    <span class="wiki-source-links">
      <Show when={doiUrl(props.source.doi)}>{url => <a href={url()} target="_blank" rel="noopener noreferrer">DOI</a>}</Show>
      <Show when={props.source.pmid && /^\d+$/.test(props.source.pmid)}>
        <a href={`https://pubmed.ncbi.nlm.nih.gov/${props.source.pmid}/`} target="_blank" rel="noopener noreferrer">PubMed</a>
      </Show>
      <Show when={props.source.pdf_available}>
        <button type="button" class="wiki-inline-link" onClick={() => props.onOpenPdf({
          docId: props.source.doc_id, title: props.source.title, pageNumber: props.pageNumber,
        })}>
          原文 PDF
        </button>
      </Show>
    </span>
  );
}

export function WikiPaperDetails(props: Props) {
  const primary = () => props.page.article?.references[0];
  const metadata = () => props.page.claims?.find(claim => claim.scope?.entity_section === '文献信息')?.scope?.profile_fields as Record<string, unknown> | undefined;
  const fields = () => {
    const ref = primary();
    return [
      ['作者', ref?.authors?.join('、') || metadata()?.['第一作者'] || metadata()?.['作者']],
      ['期刊', ref?.journal || metadata()?.['期刊']],
      ['年份', ref?.year || metadata()?.['年份']],
      ['卷、页', [ref?.volume, ref?.printed_pages].filter(Boolean).join(' · ')],
      ['DOI', ref?.doi || metadata()?.DOI],
      ['PMID', ref?.pmid || metadata()?.PMID],
      ['类型', metadata()?.['文献类型']],
    ].filter((row): row is [string, string | number] => typeof row[1] === 'number' || typeof row[1] === 'string' && !!row[1]);
  };
  return <>
    <Show when={fields().length || primary()?.pdf_available}>
      <aside class="wiki-bibliography" aria-label="书目信息">
        <h3>书目信息</h3>
        <dl><For each={fields()}>{([name, value]) => <><dt>{name}</dt><dd>{value}</dd></>}</For></dl>
        <Show when={primary()}>{source => <ReferenceLinks source={source()} onOpenPdf={props.onOpenPdf} />}</Show>
      </aside>
    </Show>
    <Show when={primary()?.abstract}>
      <details id="wiki-original-abstract" class="wiki-article-section">
        <summary>原文摘要</summary>
        <p lang="en">{props.prose?.(primary()!.abstract!) ?? primary()!.abstract}</p>
        <ReferenceLinks source={primary()!} onOpenPdf={props.onOpenPdf} pageNumber={primary()?.abstract_page} />
      </details>
    </Show>
    <Show when={props.page.article?.entities.length}>
      <section id="wiki-paper-entities" class="wiki-article-section">
        <h3>文中涉及的实体</h3>
        <ul class="wiki-entity-index">
          <For each={props.page.article?.entities}>{entity => (
            <li><button type="button" role="link" data-wiki-page={entity.page_id} onClick={event => props.onOpenPage(entity.page_id, event.currentTarget)}>{entity.title}</button></li>
          )}</For>
        </ul>
      </section>
    </Show>
    <Show when={props.page.article?.tables?.length}>
      <section id="wiki-article-tables" class="wiki-article-section">
        <h3>论文表格</h3>
        <For each={props.page.article?.tables}>{table => <details class="my-3">
          <summary>{table.label}{table.page ? ` · PDF 第 ${table.page} 页` : ''}{table.ambiguous ? ' · 需核对行列' : ''}</summary>
          <p class="my-2 text-sm">这是 PDF 的版式抽取预览，不等于已审核测量。{table.truncated ? '仅显示部分行列，请查看原表。' : ''}</p>
          <button type="button" class="wiki-inline-link min-h-9" onClick={() => props.onOpenPdf({ docId: table.doc_id, title: table.title, pageNumber: table.page })}>对照原文 PDF</button>
          <div class="overflow-x-auto" tabindex="0" role="region" aria-label={`${table.label} 抽取预览`}>
            <table class="w-full text-left text-xs">
              <thead><tr><For each={table.rows[0]}>{cell => <th scope="col" class="border p-2">{cell}</th>}</For></tr></thead>
              <tbody><For each={table.rows.slice(1)}>{row => <tr><For each={row}>{cell => <td class="border p-2">{cell}</td>}</For></tr>}</For></tbody>
            </table>
          </div>
        </details>}</For>
      </section>
    </Show>
  </>;
}

export function WikiArticleReferences(props: Props) {
  return <Show when={props.page.article?.references.length}>
    <section id="wiki-article-references" class="wiki-article-section wiki-reference-list">
      <h3>参考文献</h3>
      <ol>
        <For each={props.page.article?.references}>{source => (
          <li>
            <Show when={source.authors?.length}><span>{source.authors?.join('、')}。 </span></Show>
            <Show when={source.year}><span>{source.year}。 </span></Show>
            <Show when={source.page_id && source.page_id !== props.page.page_id} fallback={<cite>{source.title || source.doc_id}</cite>}>
              <button type="button" role="link" data-wiki-page={source.page_id!} onClick={event => props.onOpenPage(source.page_id!, event.currentTarget)}>{source.title || source.doc_id}</button>
            </Show>
            <Show when={source.journal}><span> · {source.journal}</span></Show>
            <Show when={source.printed_pages}><span> · {source.printed_pages}</span></Show>
            <ReferenceLinks source={source} onOpenPdf={props.onOpenPdf} />
          </li>
        )}</For>
      </ol>
    </section>
  </Show>;
}
