import { createMemo, For, Show, type JSX } from 'solid-js';
import type { WikiClaim, WikiReference } from '../api/paperWiki';
import type { WikiMatcher } from '../utils/wikiInline';

type Props = {
  background?: boolean;
  prose?: (text: string) => JSX.Element;
  statement?: (claim: WikiClaim) => JSX.Element;
  claims: WikiClaim[];
  references?: WikiReference[];
  match?: WikiMatcher;
  pageTitle?: string;
  pageAliases?: string[];
  onEvidence: (claim: WikiClaim) => void;
};

type FieldValue = {
  label: string;
  pageId?: string;
};

type ProfileRecord = {
  claim: WikiClaim;
  alsoReported: WikiClaim[];
};

const hiddenFields = new Set(['标题', '记录ID', '对象', '测定编号', '参考编号']);
// These read as sentences in the claim list. Keeping them out of the
// consolidated profile avoids repeating a table under every finding.
const narrativeFields = new Set([
  '效应', '条件', '数值', '单位', 'kcat', 'Km', 'kcat/Km', 'Ki',
  '浓度', '浓度单位', '相对活性',
]);

const normalize = (value: unknown) => String(value ?? '')
  .normalize('NFKC')
  .replace(/\s+/g, ' ')
  .trim()
  .toLocaleLowerCase();

const fieldEntries = (claim: WikiClaim) => Object.entries(claim.scope?.profile_fields || {})
  .filter(([key, value]) => value !== '未知' && !hiddenFields.has(key) && !narrativeFields.has(key))
  .filter(([, value]) => String(value ?? '').trim());

const words = (value: string) => normalize(value).replace(/\./g, ' ').split(/\s+/).filter(Boolean);

// "C. callunae" and "Corynebacterium callunae" describe the same field value.
const abbreviates = (short: string, long: string) => {
  const left = words(short), right = words(long);
  if (!left.length || left.length > right.length || left.join('') === right.join('')) return false;
  return left.every((word, index) => {
    const other = right[index];
    return Boolean(other) && (word.length === 1 ? other.startsWith(word) : other === word || other.startsWith(word));
  });
};

export default function WikiEntityProfile(props: Props) {
  const resolveValue = (value: unknown): FieldValue => {
    const label = String(value ?? '').trim();
    const parts = props.match?.(label);
    return { label, pageId: parts?.length === 1 ? parts[0].target?.page_id : undefined };
  };

  const isRedundant = (key: string, value: unknown) => {
    const text = normalize(value);
    if (!text) return true;
    if (text === normalize(props.pageTitle)) return true;
    if ((props.pageAliases || []).some(alias => normalize(alias) === text)) return true;
    return key === '名称' && text === normalize(props.pageTitle);
  };

  const groups = createMemo(() => {
    const sections = new Map<string, {
      records: ProfileRecord[];
      fields: Map<string, FieldValue[]>;
    }>();
    for (const claim of props.claims) {
      const section = props.background ? '基础知识' : claim.scope?.entity_section;
      if (typeof section !== 'string') continue;
      if (!claim.evidence_ids.length && claim.scope?.source_kind !== 'model_knowledge') continue;
      if (!sections.has(section)) sections.set(section, { records: [], fields: new Map() });
      const group = sections.get(section)!;
      const statement = normalize(claim.statement);
      const duplicate = statement
        ? group.records.find(record => normalize(record.claim.statement) === statement)
        : undefined;
      if (duplicate) duplicate.alsoReported.push(claim);
      else group.records.push({ claim, alsoReported: [] });
      for (const [key, value] of fieldEntries(claim)) {
        if (isRedundant(key, value)) continue;
        const resolved = resolveValue(value);
        const values = group.fields.get(key) || [];
        const identity = resolved.pageId ? `page:${resolved.pageId}` : normalize(resolved.label);
        const exact = values.findIndex(item =>
          (item.pageId ? `page:${item.pageId}` : normalize(item.label)) === identity);
        const shortened = values.findIndex(item => abbreviates(item.label, resolved.label));
        const shortenedByNew = values.some(item => abbreviates(resolved.label, item.label));
        if (exact >= 0 || shortenedByNew) {
          // Existing value is the same or the longer form.
        } else if (shortened >= 0) {
          values[shortened] = resolved;
        } else if (identity) {
          values.push(resolved);
        }
        group.fields.set(key, values);
      }
    }
    return Array.from(sections.entries()).map(([name, group]) => ({
      name,
      records: group.records,
      fields: Array.from(group.fields.entries()),
    }));
  });

  const cite = (claim: WikiClaim) => (props.references || [])
    .findIndex(reference => reference.doc_id === claim.scope?.source_doc_id) + 1;
  const sourceLabel = (claim: WikiClaim) => ({
    answer_references: claim.evidence_links?.some(link=>link.relation==='supports')
      ? '聊天整理' : '聊天整理 · 仅背景引用',
    user_confirmation: '用户确认', web: '网页来源', database: '数据库来源',
    file: '本地文件', model_knowledge: '基础知识',
  } as Record<string, string>)[String(claim.scope?.source_kind || '')] || '';

  return <For each={groups()}>{group => (
    <section class="wiki-article-section" aria-label={group.name} data-wiki-section={group.name}>
      <Show when={!props.background}><h3>{group.name}</h3></Show>
      <Show when={group.fields.length}>
        <dl class="wiki-profile-fields wiki-profile-summary" classList={{
          'wk-infobox': group.fields.length <= 7 && group.fields.every(([, values]) =>
            values.reduce((length, value) => length + value.label.length, 0) < 100),
        }}>
          <For each={group.fields}>{([key, values]) => <>
            <dt classList={{ 'wk-long-key': key.length > 12 }}>{key}</dt>
            <dd>
              <For each={values}>{item => (
                <div class="wiki-profile-value">{props.prose?.(item.label) ?? item.label}</div>
              )}</For>
            </dd>
          </>}</For>
        </dl>
      </Show>
      <For each={group.records}>{record => (
        <p class="wiki-profile-statement" data-statement={record.claim.statement}>
          {props.statement?.(record.claim) ?? props.prose?.(record.claim.statement) ?? record.claim.statement}{' '}
          <Show when={!props.background && sourceLabel(record.claim)}>
            <span class="wiki-source-kind">{sourceLabel(record.claim)}</span>{' '}
          </Show>
          <Show when={!props.background}><sup><For each={[record.claim, ...record.alsoReported]}>{source => (
            <Show when={source.scope?.source_kind !== 'model_knowledge'} fallback={<small class="wiki-source-kind">模型常识，未对照文献</small>}>
              <button type="button" aria-label="查看来源" class="wiki-inline-link" onClick={() => props.onEvidence(source)}>
                {cite(source) ? `[${cite(source)}]` : '来源'}
              </button>
            </Show>
          )}</For></sup></Show>
        </p>
      )}</For>
    </section>
  )}</For>;
}
