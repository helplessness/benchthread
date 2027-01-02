import {For, Show, createMemo, createSignal} from 'solid-js';
import {needs, textValue, type Recheck, type ResearchQuestion} from '../api/researchDecision';
import {groupColumns, sharedLabel, tableGroups, type Mapping, type Table} from '../utils/researchTable';
import {ResearchTable, TableColumn} from './ResearchTable';
import {createCheckFields} from './ResearchCheckFields';

export type QuestionSource = {id:string;label:string;question?:string};
const topics = {
  source_changed:'有新依据时', independent_batch:'取得独立读数时',prediction_failed:'出现反例时',
  field_available:'补齐某项信息时',paired_count:'比较 A 和 B 的结果时',discriminate:'需要区分不同解释时',manual:'由我手动复查',
};
const columnLabels = {group:'分组',n:'样本数',a:'A 答对数',b:'B 答对数'};

export default function ResearchQuestionForm(props:{original?:ResearchQuestion; busy:boolean;
  sources:QuestionSource[]; objective?:string; submit:(draft:object)=>void; cancel:()=>void}) {
  const q = props.original;
  const rule = q?.revisit_when;
  const comparison=createCheckFields(rule?.comparison);
  const [kind,setKind] = createSignal(rule?.type || 'source_changed');
  const [issue,setIssue] = createSignal('');
  const [title,setTitle] = createSignal(q?.text||'');
  const [origin,setOrigin] = createSignal(q?.origin_refs || []);
  const [specific,setSpecific] = createSignal(rule?.field || 'sample_count');
  const [table,setTable] = createSignal<Table>();
  const [columns,setColumns] = createSignal<Mapping>(groupColumns([]));
  const [replace,setReplace] = createSignal(!rule?.groups?.length);
  const [single,setSingle] = createSignal(false);
  const [same,setSame]=createSignal(!!rule?.same_samples);
  const [disjoint,setDisjoint]=createSignal(!!rule?.disjoint);
  const [sample,setSample] = createSignal(rule?.sample_id || '');
  const [version,setVersion] = createSignal(rule?.label_version || '');
  const labels=createMemo(()=>{
    const t=table();
    return {sample:t?sharedLabel(t,['样本批次','样本编号','sample_id']):'',
      version:t?sharedLabel(t,['标签版本','label_version']):''};
  });
  function changeTable(t?:Table) {
    if (sample() && sample()===labels().sample) setSample('');
    if (version() && version()===labels().version) setVersion('');
    if (replace()) {setSame(false);setDisjoint(false);}
    setTable(t);
    setColumns(groupColumns(t?.headers||[]));
    setIssue('');
  }
  const oneGroup=()=>single() || (replace()?table()?.rows.length:rule?.groups.length)===1;
  const sources = createMemo(()=>props.sources.filter(s=>s.question));
  const fields = ['sample_count','sample_details','sampling_times'];
  const groupData=(field:(name:string)=>string) => {
    if (!replace()) return rule!.groups;
    if (single()) return tableGroups({headers:Object.keys(columnLabels),
      rows:[['全部',field('n'),field('a'),field('b')]]},{group:'group',n:'n',a:'a',b:'b'});
    if (!table()) throw new Error('请选择已有的分组表，或使用单组汇总。');
    return tableGroups(table()!,columns());
  };
  function save(el: HTMLFormElement) {
    setIssue('');
    const data = new FormData(el);
    const field = (key:string)=>textValue(data,key);
    const wait = kind()==='field_available' ? (fields.includes(specific()) ? specific() : field('field')) : '';
    const missing = needs[wait] || wait || ({source_changed:'新的相关材料',prediction_failed:'反例',
      independent_batch:'独立复核批次',paired_count:'同批样本的配对计数'} as Record<string,string>)[kind()] || '';
    try {
      if (!title().trim()) throw new Error('请选择已有问题或写一句想弄清的事。');
      if (origin().length>32) throw new Error('最多关联 32 份依据。');
      const paired:Partial<Recheck> = kind()==='paired_count' ? {groups:groupData(field), threshold:Number(field('threshold')),
        same_samples:data.has('same'),disjoint:oneGroup()||data.has('disjoint'),sample_id:field('sample'),label_version:field('version')} : {};
      props.submit({
        text:title().trim(),purpose:field('purpose') || '核对现有材料能否回答这个问题',missing_info:field('missing') || missing,
        origin_refs:origin(),
        revisit_when:{type:kind(),field:wait,description:field('description'),
          comparison:kind()==='discriminate'?comparison.read():undefined,
          review_at:field('date') ? new Date(field('date')).toISOString() : '', ...paired},
      });
    } catch (error) { setIssue((error as Error).message); }
  }
  const initialDate = () => {
    if (!rule?.review_at) return '';
    const date = new Date(rule.review_at);
    return Number.isFinite(date.getTime()) ? new Date(date.getTime()-date.getTimezoneOffset()*60000).toISOString().slice(0,16) : '';
  };
  return <form class="rd-section" onSubmit={e=>{e.preventDefault();save(e.currentTarget);}}>
    <fieldset disabled={props.busy}>
      <legend>{q?'修订跟踪条件':'跟踪新问题'}</legend>
      <Show when={!q && (props.objective || sources().length)}>
        <div class="rd-actions">
          <Show when={props.objective && props.objective.length<=2000}>
            <button type="button" onClick={()=>{setTitle(props.objective!);setOrigin([]);}}>沿用当前目标</button>
          </Show>
          <Show when={sources().length}><select aria-label="从现有记录选择问题" value="" onChange={e=>{
            const s=sources().find(r=>r.id===e.currentTarget.value);
            if (s) {setTitle(s.question!.trim().slice(0,2000));setOrigin([s.id]);}
            e.currentTarget.value='';
          }}>
            <option value="">从已有假说或实验选取</option>
            <For each={sources()}>{s=><option value={s.id}>{s.label}</option>}</For>
          </select></Show>
        </div>
      </Show>
      <label>想弄清什么<input name="text" required maxLength={2000} value={title()} onInput={e=>setTitle(e.currentTarget.value)}
        placeholder="例如，校准后仪器还会漂移吗？"/></label>
      <div class="rd-fields">
        <label>何时复查<select name="rule" value={kind()} onChange={e=>{changeTable();setKind(e.currentTarget.value);}}>
          <For each={Object.entries(topics)}>{([key,name])=><option value={key}>{name}</option>}</For>
        </select></label>
        <Show when={kind()==='field_available'}>
          <label>等待哪项信息<select value={fields.includes(specific())?specific():'custom'} onChange={e=>setSpecific(e.currentTarget.value)}>
            <For each={fields}>{key=><option value={key}>{needs[key]}</option>}</For>
            <option value="custom">其他信息</option>
          </select></label>
          <Show when={!fields.includes(specific())}><label>信息名称<input name="field" required maxLength={200}
            value={rule?.field||''} placeholder="例如，校准日期"/></label></Show>
        </Show>
      </div>
      <Show when={kind()==='discriminate'}><comparison.Fields/></Show>
      <Show when={kind()==='paired_count'}>
        <Show when={replace()} fallback={<p>沿用已有 {rule?.groups.length} 组数据。
          <button type="button" onClick={()=>{setReplace(true);changeTable();setSample('');setVersion('');}}>更换汇总</button></p>}>
          <div class="rd-actions">
            <button type="button" aria-pressed={!single()} onClick={()=>setSingle(false)}>选择已有表格</button>
            <button type="button" aria-pressed={single()} onClick={()=>{changeTable();setSingle(true);}}>只有一组</button>
          </div>
          <Show when={!single()} fallback={<div class="rd-fields">
            <For each={['n','a','b'] as const}>{key=><label>{columnLabels[key]}
              <input name={key} type="number" required min={key==='n'?1:0} max={1e9}/></label>}</For>
          </div>}>
            <ResearchTable label="选择分组汇总" onTable={changeTable}/>
            <Show when={table()}>{t=><>
              <div class="rd-fields"><For each={Object.keys(columnLabels) as (keyof Mapping)[]}>{key=>
                <TableColumn label={columnLabels[key]} headers={t().headers} value={columns()[key]}
                  update={v=>setColumns({...columns(),[key]:v})}/>}</For></div>
              <small>已读入 {t().rows.length} 组。请核对所选列。</small>
              <Show when={(!sample() && labels().sample) || (!version() && labels().version)}>
                <button type="button" onClick={()=>{
                  if (!sample()) setSample(labels().sample);
                  if (!version()) setVersion(labels().version);
                }}>沿用表中信息 · {[
                  !sample() && labels().sample && '批次 '+labels().sample,
                  !version() && labels().version && '标签 '+labels().version,
                ].filter(Boolean).join('，')}</button>
              </Show>
            </>}</Show>
          </Show>
        </Show>
        <div class="rd-fields">
          <label>仅 B 答对的最低样本数<input name="threshold" type="number" required min="0" max={1e9} value={rule?.threshold??''}/></label>
          <label>样本批次<input name="sample" required maxLength={160} value={sample()} onInput={e=>setSample(e.currentTarget.value)}/></label>
          <label>标签版本<input name="version" required maxLength={160} value={version()} onInput={e=>setVersion(e.currentTarget.value)}/></label>
        </div>
        <label class="rd-check"><input type="checkbox" name="same" checked={same()} onChange={e=>setSame(e.currentTarget.checked)}/>A 与 B 使用同一批样本</label>
        <Show when={!oneGroup()}><label class="rd-check"><input type="checkbox" name="disjoint" checked={disjoint()} onChange={e=>setDisjoint(e.currentTarget.checked)}/>各组互不重叠</label></Show>
      </Show>
      <details><summary>关联依据与复查时间（可选{origin().length?'，已选 '+origin().length+' 项':''}）</summary>
        <div class="rd-sources">
          <For each={props.sources}>{s=><label class="rd-check"><input type="checkbox" checked={origin().includes(s.id)}
            onChange={e=>setOrigin(ids=>e.currentTarget.checked?[...ids,s.id]:ids.filter(k=>k!==s.id))}/>{s.label}</label>}</For>
          <Show when={origin().some(id=>!props.sources.some(s=>s.id===id))}><small>将保留未在本页显示的原有依据。</small></Show>
        </div>
        <label>跟踪用途<input name="purpose" maxLength={2000} value={q?.purpose||''} placeholder="核对现有材料能否回答这个问题"/></label>
        <label>缺少的材料<input name="missing" maxLength={1000} value={q?.missing_info||''} placeholder="根据复查条件自动填写"/></label>
        <label>补充条件<input name="description" maxLength={500} value={rule?.description || ''}/></label>
        <Show when={kind()!=='manual'} fallback={<small>只由你手动复查，此问题不发起后台模型请求。</small>}>
          <label>最早后台复查时间（本地时间）<input name="date" type="datetime-local" value={initialDate()}/></label>
          <small>须另行开启后台研究并有新材料才会分析。证据更正仍会及时标记。</small>
        </Show>
      </details>
      <Show when={issue()}><p role="alert" class="rd-error">{issue()}</p></Show>
      <div class="rd-actions"><button class="rd-primary" type="submit">{q?'保存新版本':'开始跟踪'}</button>
        <button type="button" onClick={props.cancel}>取消</button>
        <small>只跟踪问题，不创建实验。</small></div>
    </fieldset>
  </form>;
}
