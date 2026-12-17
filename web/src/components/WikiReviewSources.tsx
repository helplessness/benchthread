import { createMemo, createSignal, For, Show } from 'solid-js';
import type { EvidenceAnchor, IdentityAdvice, IdentityIssue, WikiClaim, WikiPage, WikiProposal, WikiSourceConflict } from '../api/paperWiki';
import { anchorLabel } from '../utils/wikiSources';

const modes: Record<string, string> = {
  full: '全文提取', tables: '表格补抽', claim: '结论补抽', entity: '实体补抽',
  unassigned: '待归属补抽', failed: '失败重试', subset: '局部补抽', import: '导入结果',
  file: '文件摘录', web: '网页摘录', database: '数据库记录', document: '引文补充',
};

export const batchLabel = (mode?: string) => modes[mode || ''] || '修改建议';
export const reviewTime = (value?: string) => value ? new Date(value).toLocaleString('zh-CN', {
  month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false,
}) : '';

export function SourceBatches(props: {proposal: WikiProposal}) {
  const source = props.proposal.source_review;
  if (!source) return null;
  return <>
    <Show when={source.path}><p>{source.path}</p></Show>
    <Show when={source.batch_count > 1}>
      <p>已合并 {source.duplicates} 条重复建议，跳过 {source.published} 条已发布记录。</p>
      <ol class="wr-batches">
        <For each={source.batches}>{batch =>
          <li><time dateTime={batch.created_at}>{reviewTime(batch.created_at)}</time>
            <b>{batchLabel(batch.mode)}</b><code class="select-all">{batch.proposal_id}</code></li>}
        </For>
      </ol>
    </Show>
  </>;
}

export function ReviewIdentity(props: {
  issue: IdentityIssue; busy: boolean; advice?: IdentityAdvice; allowAgent: boolean;
  onAdvice: () => Promise<IdentityAdvice | undefined>;
  onChoose: (key:string) => void;
  onPreview: (id:string) => Promise<WikiPage | undefined>;
}) {
  const [advice, setAdvice] = createSignal<IdentityAdvice>();
  const [preview, setPreview] = createSignal<WikiPage>();
  const [target, setTarget] = createSignal('');
  const hint = () => advice() || props.advice;
  const option = () => props.issue.options.find(o=>o.canonical_key===(target() || hint()?.choice)) || props.issue.options[0];
  return <section class="wr-identity" aria-label="实体身份确认">
    <div class="wr-identity-intro">
      <strong>可能是同一条目</strong>
      <Show when={props.issue.options.length>1}>
        <select aria-label="比较同名条目" value={option().canonical_key}
          onChange={e=>{setTarget(e.currentTarget.value);setPreview(undefined);}}>
          <For each={props.issue.options}>{o=><option value={o.canonical_key}>{o.title} · {o.page_id?'已入库':'待审'} · {o.canonical_key.slice(-6)}</option>}</For>
        </select>
      </Show>
    </div>
    <p>{option().page_id ? '已有条目' : '同批条目'}：{option().title} · {option().exact_key ? '标识一致' :
      option().same_name ? '名称一致' : '别名重合：'+option().matches.join('、')}</p>
    <Show when={hint()}>{data=><p class="wr-assessment" role="status">
      <b>Agent 建议：{data().choice==='independent'?'独立创建':data().choice ?
        '合并到 '+(props.issue.options.find(o=>o.canonical_key===data().choice)?.title || '已有条目') : '需人工确认'}</b>
      {' · '}{data().reason}</p>}</Show>
    <div class="wr-choice-buttons">
      <Show when={option().page_id} fallback={<span>{option().summary}</span>}>
        <button disabled={props.busy} onClick={async()=>{
          const id = option().page_id!;
          if (preview()) {setPreview(undefined);return;}
          const page=await props.onPreview(id);
          if(option().page_id===id)setPreview(page);
        }}>{preview()?'收起已有条目':'查看已有条目'}</button>
      </Show>
      <button class="wk-action wr-merge" disabled={props.busy} onClick={()=>props.onChoose(option().canonical_key)}>
        {option().page_id?'合并到已有条目':'合并到同批条目'}
      </button>
      <Show when={!props.issue.options.some(o=>o.exact_key)}>
        <button disabled={props.busy} onClick={()=>props.onChoose('independent')}>作为独立实体创建</button>
      </Show>
      <Show when={props.allowAgent && !hint()}>
        <button disabled={props.busy} onClick={async()=>setAdvice(await props.onAdvice())}>Agent 判断</button>
      </Show>
    </div>
    <Show when={preview()}>{page=><div class="wr-identity-preview">
      <strong>{page().title}</strong> · 版本 {page().revision}
      <p>{page().summary || page().content}</p>
      <ul><For each={page().claims}>{c=><li>{c.statement}</li>}</For></ul>
    </div>}</Show>
  </section>;
}

function context(claim: WikiClaim) {
  const scope = claim.scope || {};
  const meta = scope.external_source as Record<string, unknown> | undefined;
  const record = scope.measurement as Record<string, unknown> | undefined;
  const cell = (scope.provenance as EvidenceAnchor[] | undefined)?.[0];
  return [meta?.range, meta?.quote !== claim.statement && meta?.quote, cell?.table_id && anchorLabel(cell),
    record?.participant, record?.error && '误差 '+record.error, scope.conditions || record?.notes,
    scope.attribution_pending && '待归属', scope.verification_issue,
  ].filter(x => x && typeof x === 'string').join(' · ');
}

export function ReviewConflicts(props: {
  conflicts: WikiSourceConflict[];
  hints?: Record<string,IdentityAdvice>;
  bindJump: (jump:(key:string,claimId?:string)=>void)=>void;
  busy: boolean;
  onSave: (choices: Record<string,string>) => void;
  onEvidence: (claim: WikiClaim) => void;
}) {
  const [step, setStep] = createSignal(0);
  const [choices, setChoices] = createSignal<Record<string,string>>({});
  const count = createMemo(() => Object.keys(choices()).length);
  const group = () => props.conflicts[step()];
  const recommended = createMemo(()=>props.conflicts.flatMap(g=>{
    const choice = props.hints?.[g.id]?.choice;
    return choice && !choices()[g.id] && (choice==='current'||g.alternatives.some(o=>o.id===choice)) ? [[g.id,choice]] : [];
  }));
  let panel!: HTMLDetailsElement;
  props.bindJump((key,claimId)=>{
    const index = props.conflicts.findIndex(g=>g.key===key && (!claimId || g.claim.claim_id===claimId));
    if(index<0)return;
    setStep(index);
    panel.open=true;
    panel.querySelector('summary')?.focus();
    panel.scrollIntoView({block:'nearest'});
  });
  const options = createMemo(() => [
    {id:'current', title:group().title, claim:group().claim, created_at:''},
    ...group().alternatives,
  ]);
  return <details class="wr-differences" ref={panel}>
    <summary><b>来源分歧 · {props.conflicts.length}</b>
      <span>{count() ? '已选 ' + count() + ' 个版本' : recommended().length?'Agent 建议 · '+recommended().length:'比较版本'}</span>
    </summary>
    <div class="wr-compare">
      <div class="wr-paging">
        <span>选择保留版本，不会直接入库。</span>
        <Show when={props.conflicts.length>1}><div>
          <button disabled={!step()} onClick={()=>setStep(step()-1)}>上一项</button>
          <span role="status">{step()+1} / {props.conflicts.length}</span>
          <button disabled={step()+1===props.conflicts.length} onClick={()=>setStep(step()+1)}>下一项</button>
        </div></Show>
      </div>
      <Show when={props.hints?.[group().id]}>{hint=>
        <p role="status" class="wr-assessment"><b>{hint().choice?'Agent 判断':'需确认'}</b> · {hint().reason}</p>}
      </Show>
      <fieldset><legend class="sr-only">选择待审版本</legend>
        <For each={options()}>{(o,i) =>
          <div class="wr-version" data-selected={choices()[group().id]===o.id}>
            <label>
              <input type="radio" name="review-version" checked={choices()[group().id]===o.id}
                onChange={()=>setChoices(prev=>({...prev, [group().id]:o.id}))}/>
              <span class="min-w-0"><strong>{i() ? '补充版本 ' + i() : '当前待审'}</strong>
                <Show when={o.title && options().some(item=>item.title!==o.title)}>
                  <span class="wr-target-name" title={o.title}>{o.title}</span>
                </Show>
                <time>{reviewTime(o.created_at)}</time>
                <Show when={props.hints?.[group().id]?.choice===o.id}><b class="wr-link-kind" data-relation="supports">Agent 建议</b></Show>
                <span class="wr-version-statement">{o.claim.statement}</span>
                <Show when={context(o.claim)}>{value=><small>{value()}</small>}</Show>
              </span>
            </label>
            <Show when={o.claim.evidence_ids?.length}>
              <button class="wk-action" onClick={()=>props.onEvidence(o.claim)}>查看来源</button>
            </Show>
          </div>
        }</For>
      </fieldset>
      <div class="wr-compare-actions">
        <Show when={recommended().length}>
          <button class="wk-action" disabled={props.busy} onClick={()=>{
            const suggestions = Object.fromEntries(recommended());
            setChoices(prev=>({...suggestions,...prev}));
          }}>选中 Agent 建议 · {recommended().length}</button>
        </Show>
        <Show when={props.conflicts.length>1 && count()<props.conflicts.length}>
        <button class="wk-action" disabled={props.busy} onClick={()=>setChoices(prev=>({
          ...Object.fromEntries(props.conflicts.map(g=>[g.id,'current'])), ...prev,
        }))}>其余保留当前版本</button>
        </Show>
        <button class="wk-primary" disabled={props.busy||!count()} onClick={()=>props.onSave(choices())}>
          {props.busy?'处理中…':'保存选择'}{count()?' · '+count():''}
        </button>
      </div>
    </div>
  </details>;
}
