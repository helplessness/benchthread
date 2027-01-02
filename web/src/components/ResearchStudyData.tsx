import {For,Show,createSignal} from 'solid-js';
import type {DecisionInput} from '../api/researchDecision';
import type {Study} from '../api/researchReview';
import {guessHeader,smallReadings,sharedLabel,type Table} from '../utils/researchTable';
import {tableContent} from '../utils/goalResearch';
import {ResearchTable} from './ResearchTable';
import {createReadingFields} from './ResearchReadings';

const fields:Record<string,string[]>={
  value:['读数','测量值','reading','数值','结果'],unit_id:['独立单元','单元','对象编号','object','unit_id'],
  group:['组别','组','分组'],pair_id:['配对','配对编号','配对ID'],batch:['批次','批号','batch_id'],
  sample_id:['样本编号','样本','样本ID'],time:['时间','时点','timestamp'],replicate:['技术重复','重复编号','重复'],
  stratum:['层','分层','层别'],
};
export function matchStudyColumns(headers:string[],metric:string) {
  return Object.fromEntries(Object.entries(fields).map(([key,names])=>
    [key,guessHeader(headers,[key,...names,...(key==='value'?[metric]:[])])]).filter(([,h])=>!!h));
}

export function StudyData(props:{study:Study;materials:DecisionInput[];busy:boolean;
  analyze:(draft:()=>Promise<object>)=>void;close:()=>void}) {
  const input=()=>props.materials.filter(m=>!!m.batch && !m.stale);
  const study=props.study.body, rule=study.rule;
  const [mode,choose]=createSignal(input().length?'prior':'import');
  const [selected,select]=createSignal(input()[0]?.input_id||'');
  const [file,setFile]=createSignal<File>(), [table,setTable]=createSignal<Table>();
  const [columns,setColumns]=createSignal<Record<string,string>>({});
  const [kind,setKind]=createSignal('measurement');
  const prior=()=>input().find(m=>m.input_id===selected());
  const existing=()=>mode()==='prior'?prior():undefined;
  const name=()=>existing()?.source|| (mode()==='import'?file()?.name:'手动记录')||'';
  const ReadingFields=createReadingFields([]);
  function pick(value?:Table,_?:string,original?:File) {
    setColumns(value?matchStudyColumns(value.headers,rule.metric):{});
    setTable(value);setFile(original);
  }
  const detected=(keys:string[],otherwise:string)=>mode()==='import' && table()?sharedLabel(table()!,keys)||otherwise:otherwise;
  const mapped=()=>Object.keys(columns());
  const preview=()=>table()?.rows.slice(0,4).map(row=>row[table()!.headers.indexOf(columns().value)]||'缺失').join('、');
  async function build(form:FormData) {
    const value=(k:string)=>String(form.get(k)||'').trim();
    const metadata={
      source:value('source')||name(),source_version:existing()?.source_version||value('version')||'1',
      unit:value('unit')||rule.unit,method:value('method')||rule.method,conditions:value('conditions')||rule.conditions,
      kind:existing()?.batch?.kind||kind(),protocol_id:props.study.protocol_id,confirm:true,
    };
    if (mode()==='prior' && existing()) return {...metadata,input_ids:[selected()]};
    if (mode()==='manual') return {...metadata,rows:smallReadings(form).map(value=>({value}))};
    const original=file();
    if (!original||!table()||!columns().value) throw new Error('请选择表格并核对读数列。');
    if (new Set(Object.values(columns())).size!==mapped().length) throw new Error('每列只可使用一次，请重新选择。');
    return {...metadata,filename:original.name,columns:columns(),csv_base64:await tableContent(original)};
  }
  return <form onSubmit={e=>{
    e.preventDefault();const data=new FormData(e.currentTarget);props.analyze(()=>build(data));
  }}>
    <label>数据来源<select value={mode()} onChange={e=>{choose(e.currentTarget.value);pick();}}>
      <Show when={input().length}><option value="prior">已有批次</option></Show>
      <option value="import">导入 CSV 或 TSV</option><option value="manual">少量读数</option>
    </select></label>
    <Show when={mode()==='prior'}>
      <label>选择批次<select required onChange={e=>select(e.currentTarget.value)}>
        <For each={input()}>{m=><option selected={m.input_id===selected()} value={m.input_id}>
          {m.source} · {m.batch?.label} · {m.batch?.count} 个读数
        </option>}</For>
      </select></label>
    </Show>
    <Show when={mode()==='manual'}><ReadingFields/></Show>
    <Show when={mode()==='import'} fallback={<small>单列读数缺少独立单元信息，仅用于描述统计。</small>}>
      <ResearchTable label="复核表格" onTable={pick} hint="最多 1,000 行。确认后完整原件保存在工作区，仅对选中列做统计。"/>
      <Show when={table()}>{t=>{
        const column=(key:string)=><label>{fields[key][0]}<select aria-label={fields[key][0]+'列'} required={key==='value'}
          onChange={e=>{
            const next={...columns()};
            if (e.currentTarget.value) next[key]=e.currentTarget.value;else delete next[key];
            setColumns(next);
          }}>
          <option value="" selected={!columns()[key]}>{key==='value'?'选择列':'未指定'}</option>
          <For each={t().headers}>{h=><option value={h} selected={columns()[key]===h}>{h}</option>}</For>
        </select></label>;
        return <>
          <div class="rd-fields">{column('value')}{column('unit_id')}</div>
          <details open={['groups','paired'].includes(study.design)}>
            <summary>核对其余列 · 已匹配 {mapped().length} 列</summary>
            <div class="rd-fields"><For each={Object.keys(fields).slice(2)}>{column}</For></div>
          </details>
          <Show when={columns().value}><p>{t().rows.length} 行 · 预览 {preview()} {t().rows.length>4?'…':''}</p></Show>
        </>;
      }}</Show>
    </Show>
    <Show when={!existing()}>
      <details><summary>核对来源与测量条件 · {rule.unit}</summary>
        <label>来源名称<input name="source" maxlength="200" value={name()}/></label>
        <div class="rd-fields">
          <label>来源类型<select onChange={e=>setKind(e.currentTarget.value)} value={kind()}>
            <option value="measurement">实测</option><option value="prediction">计算预测</option><option value="literature">原文报告</option>
          </select></label>
          <label>版本<input name="version" maxlength="120" value="1"/></label>
          <label>单位<input name="unit" maxlength="120" value={detected(['unit','单位'],rule.unit)}/></label>
          <label>方法<input name="method" maxlength="200" value={detected(['method','方法'],rule.method)}/></label>
          <label>条件<input name="conditions" maxlength="400" value={detected(['conditions','条件'],rule.conditions)}/></label>
        </div>
      </details>
      <small>按{kind()==='measurement'?'实测声明':kind()==='prediction'?'计算预测':'文献报告'}登记，来源真实性待核实。</small>
    </Show>
    <div class="rd-actions">
      <button type="submit" class="rd-primary" disabled={props.busy||(mode()==='import'&&(!file()||!columns().value))}>
        {mode()==='import'?'确认保存原件并复核':'确认本次复核'}
      </button>
      <button type="button" disabled={props.busy} onClick={props.close}>取消</button>
    </div>
  </form>;
}
