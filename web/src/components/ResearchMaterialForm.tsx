import {sourceVersion} from '../api/researchDecision';
import {For, Show, createMemo, createSignal} from 'solid-js';
import type {ResearchExperiment} from '../api/research';
import {operationId} from '../api/researchControl';
import {roles, needs, textValue, type ResearchPlan, type ResearchQuestion, type DecisionInput} from '../api/researchDecision';
import {batchSources, nextVersion, sameMeasurement, type LiveGoal} from '../utils/researchSources';
import {createReadingFields, PreviousReadings} from './ResearchReadings';
import {amendedReadings, smallReadings, columnValues, guessHeader, type Table} from '../utils/researchTable';
import {ResearchTable, TableColumn} from './ResearchTable';

const types:Record<string,string> = {
  goal:'目标读数',reference:'已有材料',fact:'记录事实',paired_count:'配对计数',batch:'补充读数',
};

export function ResearchMaterialForm(props:{experiment?:ResearchExperiment; plan?:ResearchPlan|null; live?:LiveGoal;
  question?:ResearchQuestion; suggestedCheck?:string; materials:DecisionInput[]; busy:boolean; original?:DecisionInput;
  onSave:(data:object)=>void; onCancel:()=>void}) {
  const q = props.question, old = props.original, ex = props.experiment;
  const rule = ex?.experiment_id===props.plan?.experiment_id ? props.plan?.observation : undefined;
  const sources = batchSources(ex,props.live);
  const references=props.materials.filter(m=>!m.stale && !['reference','withdraw'].includes(m.source_type));
  const paired=q?.revisit_when.type==='paired_count';
  const [kind,setKind]=createSignal(old?.source_type || (paired ? 'paired_count' :
    sources.length && (ex || q?.revisit_when.type==='independent_batch') ? 'goal' : ex ? 'batch':'fact'));
  const [category,setCategory]=createSignal(old?.batch?.kind || 'measurement');
  const [role,setRole]=createSignal(old?.role || (q?.revisit_when.type==='independent_batch'?'independent':'observation'));
  const [error,setError]=createSignal('');
  const request=operationId();
  const [chosen,setChosen]=createSignal(sources.length===1 ? '0' : '');
  const selected=()=>chosen()===''?undefined:sources[+chosen()];
  const [origin,setOrigin]=createSignal('');
  const prior=old?.batch?.values || [];
  const [reuse,setReuse]=createSignal(prior.length>6);
  const [file,setFile]=createSignal(false);
  const [table,setTable]=createSignal<Table>(), [filename,nameFile]=createSignal(''), [column,pickColumn]=createSignal('');
  const [source,rename]=createSignal(old?.source || '');
  const checks=q?.revisit_when.comparison?.choices || [];
  const suggested=checks.find(c=>c.key===props.suggestedCheck)?.key;
  const [fieldName,customField]=createSignal(old?.field || suggested || q?.revisit_when.field ||
    (q?.revisit_when.type==='prediction_failed'?'prediction_failed':''));
  const [reason,setReason]=createSignal('补全记录');
  const defaults=old?.batch || rule;
  const quickFact = () => !old && kind()==='fact' && q?.revisit_when.type==='manual';
  const manualName='手动记录 · '+new Date().toLocaleString('zh-CN',{hour12:false});
  const defaultName = () => {
    if (quickFact()) return manualName;
    if (kind()==='goal') return selected()?.batch.label || '';
    if (kind()==='paired_count' && q?.revisit_when.sample_id) return '补充计数 · '+q.revisit_when.sample_id;
    if (kind()==='reference') return references.find(m=>m.input_id===origin())?.source || '';
    if (kind()==='batch' && category()!=='literature') return file() && filename() ? filename().slice(0,200) : '';
    return '';
  };
  const baselines=references.filter(m=>m.batch && m.role==='baseline' && m.input_id!==old?.input_id);
  const baseline = createMemo(()=>{
    if (old) return old.depends?.[0] || '';
    const target=kind()==='goal'?selected()?.batch:defaults;
    const matches=target?baselines.filter(m=>m.experiment_id===ex?.experiment_id && sameMeasurement(m.batch!,target)):[];
    return matches.length===1 && role()==='observation' ? matches[0].input_id : '';
  });
  const ReadingFields=createReadingFields(prior);
  function readings(form:FormData) {
    if (reuse()) return amendedReadings(prior,form);
    if (file()) {
      if (!table()) throw new Error('请选择有效表格。');
      return columnValues(table()!,column());
    }
    return smallReadings(form);
  }
  const save = (form:HTMLFormElement) => {
    setError('');
    const data = new FormData(form), field = (key:string)=>textValue(data,key);
    try {
      const title=source().trim() || defaultName().trim();
      if (!title) throw new Error('请标明材料来自哪里。');
      const batch = kind()==='batch' ? {
        request_id:request,label:(old?.batch?.label || title).slice(0,100),kind:category(),reference:category()==='literature'?title:'',metric:field('metric'),unit:field('unit'),
        conditions:field('conditions'),method:field('method'),values:readings(data),
        min_repeats:+field('repeats'),direction:rule?.direction || 'le',
      } : undefined;
      if (kind()==='goal' && !selected()) throw new Error('目标或快照已变化，请重新选择。');
      props.onSave({question_id:old?.question_id ?? q?.question_id ?? '',experiment_id:old?.experiment_id ?? ex?.experiment_id ?? '',
        source:title,source_version:field('version') || '1',kind:kind(),field:kind()==='fact'?fieldName().trim() || 'observation':'',
        value:field('value'),role:field('role') || 'observation', independent:data.has('independent'),
        sample_id:field('sample'),label_version:field('label_version'), count:kind()==='paired_count'?+field('count'):undefined,
        batch, goal:kind()==='goal'?selected()?.goal:undefined, baseline_id:field('baseline'), origin_id:field('origin'),
        supersedes_id:old?.input_id || '',reason:reason()==='其他'?field('note'):field('reason'),
        intent:data.has('check')?'evaluate':'save'});
    } catch (err) {setError((err as Error).message);}
  };
  const available=()=>Object.keys(types).filter(key=>old?key===kind():
    key==='goal'?!!sources.length:key==='reference'?!!q && !!references.length:
      key==='fact'?!!q:key==='paired_count'?paired:true);
  return <form class="rd-section" onSubmit={e=>{e.preventDefault();save(e.currentTarget);}}>
    <fieldset disabled={props.busy}>
      <legend>{old?'更正材料':'添加材料'}</legend>
      <Show when={available().length>1}><div class="rd-actions" role="group" aria-label="材料类型">
        <For each={available()}>{key=><button type="button" aria-pressed={kind()===key} onClick={()=>{
          if (kind()!==key) {setKind(key);setError('');rename('');setTable();nameFile('');pickColumn('');}
        }}>{types[key]}</button>}</For>
      </div></Show>
      <Show when={kind()==='goal'}>
        <label>选择原始批次<select name="notebook" required value={chosen()} onChange={e=>setChosen(e.currentTarget.value)}>
          <option value="">请选择</option>
          <For each={sources}>{(s,i)=><option value={i()}>{s.title}</option>}</For>
        </select></label>
        <Show when={selected()}>{item=><p>{item().batch.metric} · {item().batch.unit} · {item().batch.method} · {item().batch.conditions}</p>}</Show>
        <Show when={selected()?.goal.confirm_project}><label class="rd-check"><input type="checkbox" required/>确认未绑定的目标批次属于本课题</label></Show>
      </Show>
      <Show when={kind()==='reference'}>
        <label>原始观察<select name="origin" required value={origin()} onChange={e=>setOrigin(e.currentTarget.value)}>
          <option value="">请选择</option>
          <For each={references}>{m=><option value={m.input_id}>{m.source}（{sourceVersion(m.source_version)}）</option>}</For>
        </select></label>
        <small>引用只关联原材料，不重复计数。</small>
      </Show>
      <Show when={kind()==='batch'||kind()==='goal'}>
        <div class="rd-fields">
          <label>批次用途<select name="role" value={role()} onChange={e=>setRole(e.currentTarget.value)}>
            <For each={Object.entries(roles)}>{([key,label])=><option value={key}>{label}</option>}</For></select></label>
          <Show when={role()!=='baseline' && baselines.length}>
            <label>对应基线<select name="baseline" value={baseline()}>
              <option value="">暂不指定</option>
              <For each={baselines}>{m=><option value={m.input_id}>{m.source}（{sourceVersion(m.source_version)}）</option>}</For>
            </select></label>
          </Show>
        </div>
        <Show when={role()==='independent'}>
          <label class="rd-check"><input type="checkbox" name="independent" required/>确认是独立取得的新材料，未重复使用原样本</label>
        </Show>
      </Show>
      <Show when={kind()==='batch'}>
        <div class="rd-actions">
          <Show when={prior.length>6} fallback={
            <button type="button" aria-pressed={!file()} onClick={()=>{setFile(false);setTable();nameFile('');pickColumn('');}}>少量读数</button>}>
            <button type="button" aria-pressed={reuse()} onClick={()=>{setReuse(true);setFile(false);setTable();nameFile('');pickColumn('');}}>沿用原读数</button>
          </Show>
          <button type="button" aria-pressed={file()} onClick={()=>{setReuse(false);setFile(true);}}>从表格选列</button>
        </div>
        <Show when={!reuse()} fallback={<PreviousReadings values={prior} unit={old?.batch?.unit}/>}>
        <Show when={file()} fallback={<ReadingFields/>}>
          <ResearchTable label="选择读数表" onTable={(t,name)=>{
            setTable(t);nameFile(name||'');
            pickColumn(!t?'':t.headers.length===1?t.headers[0]:guessHeader(t.headers,[defaults?.metric || '', '读数','value']));
          }}/>
          <Show when={table()}>{t=><>
            <TableColumn label="读数列" headers={t().headers} value={column()} update={pickColumn}/>
            <Show when={column()}><p>将记录 {t().rows.length} 个数值。首行 {t().rows[0][t().headers.indexOf(column())]}</p></Show>
          </>}</Show>
        </Show>
        </Show>
      </Show>
      <Show when={kind()==='fact'}>
        <Show when={checks.length && !old}>
          <label>核对项目<select required value={fieldName()} onChange={e=>customField(e.currentTarget.value)}>
            <option value="">请选择</option>
            <For each={checks}>{c=><option value={c.key}>{c.key}{c.key===suggested?'（建议核对）':''}</option>}</For>
          </select></label>
          <small>请按原始记录填写实际结果。与预测不符时保留原值。</small>
        </Show>
        <label>{checks.length?'实际结果':needs[fieldName()] || fieldName() || '观察到什么'}
          <input name="value" required maxLength={2000} value={old?.value||''} placeholder="填一个数或一句话即可"/></label>
      </Show>
      <Show when={kind()==='paired_count'}>
        <label>仅 B 答对的样本数<input name="count" type="number" required min="0" value={old?.count??''}/></label>
        <div class="rd-fields">
          <label>样本批次<input name="sample" required maxLength={160} value={old?.sample_id || q?.revisit_when.sample_id||''}/></label>
          <label>标签版本<input name="label_version" required maxLength={160} value={old?.label_version || q?.revisit_when.label_version||''}/></label>
        </div>
      </Show>
      <Show when={!['reference','goal'].includes(kind()) && kind()!=='paired_count' && !quickFact()}>
        <label>{kind()==='batch'&&category()==='literature'?'文献出处':'来源名称'}<input name="source" required={!defaultName()} maxLength={200} value={source()} onInput={e=>rename(e.currentTarget.value)}
          placeholder={defaultName() || '例如，校准记录 3'}/></label>
      </Show>
      <Show when={kind()==='batch'}>
        <label>数据类别<select name="category" disabled={!!old} value={category()}
          onChange={e=>setCategory(e.currentTarget.value as ReturnType<typeof category>)}>
          <option value="measurement">实测</option><option value="prediction">预测</option><option value="literature">文献</option>
        </select></label>
        <details class="rd-options" open={!defaults}>
          <summary>{defaults ? '沿用'+(old?'原记录':'计划')+' · '+defaults.metric+'（'+defaults.unit+'）· '+defaults.method+' · '+defaults.conditions : '测量条件'}</summary>
          <div class="rd-fields">
            <label>指标<input name="metric" required maxLength={80} value={defaults?.metric || ''}/></label>
            <label>单位<input name="unit" required maxLength={40} value={defaults?.unit || ''}/></label>
            <label>测量方法<input name="method" required maxLength={160} value={defaults?.method || ''}/></label>
            <label>实验条件<input name="conditions" required maxLength={400} value={defaults?.conditions || ''}/></label>
            <label>最少重复次数<input name="repeats" type="number" min="1" max="1000" required value={defaults?.min_repeats || 1}/></label>
          </div>
        </details>
      </Show>
      <Show when={old}><label>更正原因<select name="reason" value={reason()} onChange={e=>setReason(e.currentTarget.value)}>
        <option>补全记录</option><option>录入有误</option><option>修正单位</option><option>来源更新</option><option>其他</option>
      </select></label>
        <Show when={reason()==='其他'}><label>简短说明<input name="note" required maxLength={500}/></label></Show>
      </Show>
      <Show when={kind()!=='goal'}><details class="rd-options"><summary>{quickFact() ? source().trim() || defaultName() : '来源版本'} · {nextVersion(old?.source_version)}</summary>
        <Show when={kind()==='paired_count' || quickFact()}><label>来源名称<input name="source" maxLength={200}
          value={source()} onInput={e=>rename(e.currentTarget.value)} placeholder={defaultName()}/></label></Show>
        <label>版本<input name="version" required maxLength={200} value={nextVersion(old?.source_version)}/></label>
        <Show when={kind()==='fact' && (!checks.length || old)}><label>信息名称<input maxLength={200} value={fieldName()} onInput={e=>customField(e.currentTarget.value)}/></label></Show>
      </details></Show>
      <Show when={q && !ex && !old}><label class="rd-check"><input name="check" type="checkbox" checked={q?.revisit_when.type!=='manual' && (!q?.revisit_when.review_at || Date.parse(q.revisit_when.review_at)<=Date.now())}/>保存时复查问题</label></Show>
      <Show when={error()}><p role="alert" class="rd-error">{error()}</p></Show>
      <div class="rd-actions"><button type="submit" class="rd-primary">{old?'确认更正':'保存材料'}</button>
        <button type="button" onClick={props.onCancel}>取消</button></div>
    </fieldset>
  </form>;
}
