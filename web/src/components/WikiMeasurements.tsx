import { createResource, createSignal, For, Show } from 'solid-js';
import { openResearchWiki } from '../utils/wikiNavigation';
import { exportWikiMeasurements, listWikiMeasurements, type WikiClaim, type WikiMeasurementScope, type WikiReference } from '../api/paperWiki';
import { anchorLabel, issueLabels, measurementConditions, measurementDetails, wikiLocator } from '../utils/wikiSources';

type Props = {
  pageId: string;
  revision: number;
  workspaceId: string;
  sourceId: string;
  references?: WikiReference[];
  primary?: boolean;
  onEvidence: (claim: WikiClaim) => void;
};

const control = 'min-h-9 max-w-full rounded-lg border border-[#303539] bg-[#0f1418] px-2 text-xs';

const display = (value: unknown) => value == null || value === '' ? '' : String(value);

export default function WikiMeasurements(props: Props) {
  const [data] = createResource(
    () => ({ pageId: props.pageId, revision: props.revision, workspaceId: props.workspaceId, sourceId: props.sourceId }),
    ({ pageId, workspaceId, sourceId }) => listWikiMeasurements(pageId, workspaceId, sourceId),
  );
  const [exporting, setExporting] = createSignal(false);
  const [error, setError] = createSignal('');

  const rows = () => data.error ? [] : data()?.measurements || [];

  const save = async () => {
    if (!rows().length || exporting()) return;
    setExporting(true);
    setError('');
    try {
      await exportWikiMeasurements(props.pageId, props.workspaceId, props.sourceId, rows().map(row => row.claim_id));
    } catch (err) {
      setError(err instanceof Error ? err.message : '无法导出测量');
    } finally {
      setExporting(false);
    }
  };

  const entityLabel = (scope: WikiMeasurementScope) => display(scope.entity?.title) || display(scope.measurement?.entity) || display(scope.row_object);

  return <Show when={props.primary || data.error || rows().length}>
    <section id="wiki-article-measurements" class="wiki-article-section wiki-data-appendix" aria-label={props.primary ? '活性与动力学' : '实验数据'}>
      <Show when={props.primary}><h3>活性与动力学</h3></Show>
      <Show when={data.error}><p class="mt-3 text-sm text-[#ffb6b0]" role="alert">{data.error.message || '暂时无法读取结构化测量'}</p></Show>
      <Show when={props.primary && !data.error && !rows().length}>
        <p class="mt-3 text-sm" role="status">{data.loading ? '正在加载测量…' : '当前条目暂无已发布的测量。未获批准的数据仍可在「待审核」中查看。'}</p>
      </Show>
      <Show when={rows().length}>
        <div class="wk-export">
          <button type="button" class={`${control} disabled:opacity-50`} disabled={exporting()} onClick={() => void save()}>
            {exporting() ? '正在生成 Excel…' : '下载 Excel'}
          </button>
        </div>
        <Show when={error()}><p class="mb-2 text-xs text-[#ffb6b0]" role="alert">{error()}</p></Show>
        <details aria-label="实验数据附录" open={props.primary}>
          <summary>{props.primary ? '动力学与测量' : '实验数据附录'} <span>（{rows().length} 条）</span>
            <Show when={rows().some(row=>row.scope.attribution_pending || row.verification_issue)}>
              <small>含待核验记录</small>
            </Show>
          </summary>
          <div class="mt-3 overflow-x-auto border border-[#303539]">
            <table class="w-full text-left text-xs">
              <thead class="bg-[#171c20]"><tr>
                <th class="p-2">实体</th><th class="p-2">数值与单位</th><th class="p-2">条件</th><th class="p-2">来源</th>
              </tr></thead>
              <tbody>
                <For each={rows()}>{row => (
                  <tr class="border-t border-[#303539] align-top">
                    <td class="p-2">
                      <strong>{entityLabel(row.scope) || '未标明'}</strong>
                      <Show when={row.scope.attribution_pending || row.verification_issue}>
                        <Show when={!props.sourceId && row.origin==='configured_entity_extraction'}
                          fallback={<span class="wiki-source-kind">{row.scope.attribution_pending?'待归属':'需核实'}</span>}>
                          <button type="button" class="wiki-inline-link" title={row.verification_issue||'查看同篇候选'}
                            onClick={()=>openResearchWiki({workspace:props.workspaceId,verify:true,reviewClaim:row.claim_id,origin:'wiki'})}>
                            {row.scope.attribution_pending?'待归属':'需核实'} ›
                          </button>
                        </Show>
                      </Show>
                    </td>
                    <td class="p-2">
                      <For each={row.scope.metrics} fallback={row.statement || '未报告数值'}>{item => <div><strong>{item.metric}</strong> {display((row.scope.metrics.length === 1 && row.scope.measurement?.raw_value) || item.value)} {item.unit}</div>}</For>
                      <Show when={display(row.scope.measurement?.error).trim()}>
                        <div><strong>记录误差：</strong>{display(row.scope.measurement.error)} {display(row.scope.measurement.error_type)}</div>
                      </Show>
                    </td>
                    <td class="p-2">
                      <div>{measurementConditions(row.scope) || '—'}</div>
                      <Show when={measurementDetails(row.scope).length}>
                        <details>
                          <summary>测定与构建详情</summary>
                          <For each={measurementDetails(row.scope)}>
                            {field => <div><strong>{field.label}：</strong>{field.value}</div>}
                          </For>
                        </details>
                      </Show>
                    </td>
                    <td class="p-2">
                      <Show when={(props.references || []).findIndex(reference => reference.doc_id === row.scope.source_doc_id) + 1}>
                        {number => <div>参考文献 [{number()}]</div>}
                      </Show>
                      <button type="button" class="wiki-inline-link" onClick={() => props.onEvidence(row)}>查看原文证据</button>
                      <Show when={row.source_anchors?.some(a=>anchorLabel(a))} fallback={
                        <For each={row.scope.provenance} fallback={<Show when={row.scope.page}>第 {row.scope.page} 页</Show>}>{source => <div>第 {source.page} 页{source.locator ? ' · ' + wikiLocator(source.locator) : ''}</div>}</For>
                      }>
                        <For each={row.source_anchors}>{a=><div>{anchorLabel(a)}</div>}</For>
                      </Show>
                      <For each={row.evidence_warnings?.filter(w=>!['attribution_pending','verification_issue','context_only','imported_locator'].includes(w))}>{code=>
                        <div class="we-warning">{issueLabels[code] || '需核对'}</div>
                      }</For>
                    </td>
                  </tr>
                )}</For>
              </tbody>
            </table>
          </div>
        </details>
      </Show>
    </section>
  </Show>;
}
