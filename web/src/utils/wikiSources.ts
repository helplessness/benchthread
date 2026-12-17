import type { EvidenceAnchor, WikiClaim, WikiMeasurementScope } from '../api/paperWiki';
import { readableSourceLabel } from './evidenceDisplay';

const text = (value: unknown) => typeof value === 'string' ? value.trim() : '';

/** Plain text only. Leave the complete, formatted excerpt to the expanded row. */
export function sourceExcerpt(value: unknown) {
  return text(value).split(/\r?\n/).filter(line => !/^\s*\|?[\s:|-]*---[\s:|-]*$/.test(line))
    .map(line => line.replace(/^#{1,6}\s+/, '').replace(/^\s*\||\|\s*$/g, '')
      .replace(/\s*\|\s*/g,' · ').replace(/\*\*|__|`/g,'').trim())
    .filter(Boolean).slice(0, 3).join('　');
}

export function wikiLocator(raw: unknown) {
  return text(raw).replace(/,\s*chunk(?:\s+paper-\S+)?$/i, '')
    .replace(/(?:表格\s*|table\s+)?table_(\d+[a-z]?)_page_\d+\b/gi, '表 $1')
    .replace(/(?:图\s*|figure\s+)?figure_(\d+[a-z]?)_page_\d+\b/gi, '图 $1')
    .replace(/^pages?\s+(\d+)\s*[-–]\s*(\d+)\b/i, '第 $1–$2 页')
    .replace(/^page\s+(\d+)\b/i, '第 $1 页')
    .replace(/,\s*row\s+(\d+)\b/i, ' · 第 $1 行')
    .replace(/,\s*(?=(表|图) \d)/, ' · ');
}

export function sourceTitle(evidence: Record<string, any>, fallback = '来源证据') {
  const title = text(evidence.metadata?.paper_chunk?.title) || text(evidence.title);
  const locator = text(evidence.locator);
  const suffix = ' - ' + locator;
  const name = locator && title.endsWith(suffix) ? title.slice(0, -suffix.length) : title;
  return wikiLocator(readableSourceLabel(name, fallback));
}

export function measurementConditions(scope: WikiMeasurementScope) {
  const assay = scope.assay || {};
  const measurement = scope.measurement || {};
  const reaction = text(assay.reaction) || text(assay.reaction_type) || text(assay.direction);
  const participant = text(measurement.participant) || text(measurement.participant_name);
  const ph = assay.ph != null && assay.ph !== '' ? 'pH ' + assay.ph : '';
  const temp = assay.temperature != null && assay.temperature !== '' ? assay.temperature + ' °C' : '';
  const notes = text(measurement.notes);
  return [...new Set([reaction, participant, ph, temp, notes].filter(Boolean))].join(' · ');
}

export function measurementDetails(scope: WikiMeasurementScope) {
  const labels: Record<string, string> = {
    name: '名称', title: '名称', buffer: '缓冲液', method: '方法', substrate: '底物',
    description: '说明', notes: '备注', expression: '表达', organism: '物种', host: '宿主',
    direction: '方向', reaction_type: '反应类型', condition: '条件', source: '来源',
  };
  const alreadyShown = new Set(['reaction', 'ph', 'temperature']);
  if (!scope.assay?.reaction) alreadyShown.add(scope.assay?.reaction_type ? 'reaction_type' : 'direction');
  return [scope.assay, scope.construct].flatMap((part, index) =>
    Object.entries(part || {}).flatMap(([key, val]) => {
      if (/^(?:.*_)?(?:id|ids|key|hash)$/i.test(key) || (!index && alreadyShown.has(key))) return [];
      if (val == null || typeof val === 'object' || !String(val).trim()) return [];
      const label = labels[key] || key.replace(/_/g, ' ');
      return [{ label: index ? '构建 · ' + label : label, value: String(val) }];
    }));
}

function verifiedColumn(anchor: EvidenceAnchor | undefined, quote: string) {
  const column = anchor?.column_index;
  if (!anchor?.row || !column || !Number.isSafeInteger(column) || anchor.issue || anchor.precision !== 'cell') return;
  if (!quote.startsWith('|') || !quote.endsWith('|')) return;
  const normalize = (s: string) => s.normalize('NFKC').replace(/\s+/g, ' ').trim();
  const values = quote.slice(1, -1).split('|').map(normalize);
  if (values.length !== anchor.row.length || !values[column - 1] ||
      !anchor.row.every((value, i) => normalize(value) === values[i])) return;
  return column;
}

export function paperSource(evidence: Record<string, any>, claim?: WikiClaim) {
  const citation = evidence.citations?.find((c: any) => c?.doc_id);
  const chunk = evidence.metadata?.paper_chunk;
  const docId = text(citation?.doc_id || evidence.artifact_refs?.doc_id || chunk?.doc_id);
  const page = Number(evidence.wiki_anchor?.page ?? (citation?.page || citation?.page_number || chunk?.page || evidence.metadata?.paper_anchor?.page));
  const pageNumber = evidence.wiki_anchor?.precision !== 'span' && Number.isSafeInteger(page) && page > 0 ? page : undefined;
  // A multi-page source is a navigation hint, never an exact match. Do not
  // send the quote to the highlighter for a page we cannot disambiguate.
  const span = evidence.wiki_anchor?.page_span;
  const pageRange = !pageNumber && Array.isArray(span) && span.length >= 2 &&
    span.every((p, i) => Number.isSafeInteger(p) && p > 0 && (!i || p > span[i-1]))
    ? [span[0], span[span.length - 1]] as const : undefined;
  const scope = claim?.scope;
  let quote = '';
  if (scope && (!scope.source_doc_id || scope.source_doc_id === docId)) {
    const chunkId = text(citation?.chunk_id || chunk?.chunk_id);
    const sameChunk = chunkId && chunkId === scope.source_chunk_id;
    const onlySource = claim?.evidence_ids?.length === 1 && claim.evidence_ids[0] === evidence.evidence_id;
    if (sameChunk || (onlySource && !(chunkId && scope.source_chunk_id))) {
      quote = text(evidence.wiki_quote) || text(scope.source_quote);
      if (!quote && Array.isArray(scope.provenance)) {
        const matches = scope.provenance.filter(item => item?.page === pageNumber && text(item.quote));
        if (matches.length === 1) quote = text(matches[0].quote);
      }
    }
  }
  // Use the excerpt itself for a dedicated source, not a whole table or chapter.
  const excerpt = text(evidence.content);
  if (!quote && (evidence.metadata?.extraction_source || (excerpt.length <= 600 && !excerpt.includes('|')))) {
    quote = excerpt;
  }
  return { docId, pageNumber, pageRange, title: sourceTitle(evidence), quote, column: verifiedColumn(evidence.wiki_anchor, quote) };
}


export function anchorLabel(anchor?: EvidenceAnchor) {
  if (!anchor) return '';
  const page = anchor.page && anchor.precision !== 'span' ? '第 ' + anchor.page + ' 页'
    : anchor.page_span?.length ? '第 ' + anchor.page_span.join('–') + ' 页' : '';
  return [page, wikiLocator(anchor.table_id), anchor.row_index ? '第 ' + anchor.row_index + ' 行' : '',
    anchor.column_index ? '第 ' + anchor.column_index + ' 列' : '', anchor.header].filter(Boolean).join(' · ');
}

export const evidenceStates: Record<string, string> = {
  active: '有效', stale: '待复核', superseded: '已替代', retracted: '已撤回',
};

export const issueLabels: Record<string, string> = {
  unknown_evidence_id: '引用缺失', claim_evidence_changed: '原文已变化', claim_evidence_retracted: '证据已撤回',
  claim_evidence_stale: '证据待复核', claim_evidence_superseded: '证据已替代', missing_source_document: '缺少论文',
  claim_without_active_support: '没有有效支持', claim_without_supporting_evidence: '仅作背景',
  claim_without_evidence: '没有关联证据', model_knowledge: '模型常识', imported_locator: '导入的原文定位',
  evidence_pdf_control_code_leak: '证据文字异常', pdf_control_code_leak: '正文文字异常',
  table_alignment: '表格列未对齐', table_row: '无法唯一确定行', table_value: '数值或列待核对',
  attribution_pending: '测量待归属', quote_not_found: '引文与片段不匹配', page_ambiguous: '跨页位置待核对',
  source_chunk_unavailable: '原文片段不可用或已变化', quote_ambiguous: '摘录在原文多次出现',
  cross_paper_difference: '跨论文数值差异', opposing_evidence: '存在反向证据', contradiction: '存在反向证据',
  inactive: '证据失效', changed: '原文已变化', missing: '引用缺失', partial: '部分引用缺失',
  context_only: '仅作背景', invalid_mutation_entity: '实体名称待核对', orphan_dependency: '孤立的来源关联',
  empty_page: '空白页面', verification_issue: '数值或单位需复核', none: '没有关联来源',
  unverified_table_alignment: '表格行列待核对', evidence_unverified_table_alignment: '证据行列待核对',
  table_column_count_mismatch: '表格列数不一致', table_metric_label_mismatch: '指标与表头不一致',
};
