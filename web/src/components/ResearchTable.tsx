import {createSignal, For, onCleanup, Show} from 'solid-js';
import {parseResearchTable, type Table} from '../utils/researchTable';

export function ResearchTable(props:{label:string;onTable:(value?:Table,file?:string,original?:File)=>void;hint?:string}) {
  const [error,setError]=createSignal(''), [reading,setReading]=createSignal(false);
  let version=0;
  let input!:HTMLInputElement;
  onCleanup(()=>{version++;});
  async function choose(file?:File) {
    const current=++version;
    props.onTable();setError('');setReading(!!file);
    if (!file) return;
    try {
      if (!/\.(csv|tsv)$/i.test(file.name) || file.size>1024*1024 || !file.size)
        throw new Error('请选择 1 MiB 以内的非空 CSV 或 TSV 表。');
      const bytes=await file.arrayBuffer();
      if (version!==current) return;
      let content;
      try {content=new TextDecoder('utf-8',{fatal:true}).decode(bytes);}
      catch {throw new Error('表格编码无法识别，请选用 UTF-8 表格。');}
      props.onTable(parseResearchTable(file.name,content),file.name,file);
    } catch(err) {
      if (version===current) {input.value='';setError((err as Error).message);}
    }
    finally {if (version===current) setReading(false);}
  }
  return <>
    <label>{props.label}<input ref={input} type="file" required accept=".csv,.tsv" onChange={e=>void choose(e.currentTarget.files?.[0])}/></label>
    <small>{props.hint || '选择 CSV 或 TSV。只保存选中列的数据，整张表留在本机。'}</small>
    <Show when={reading()}><p role="status">正在读取…</p></Show>
    <Show when={error()}><p class="rd-error" role="alert">{error()}</p></Show>
  </>;
}
export function TableColumn(props:{headers:string[];value:string;label:string;update:(key:string)=>void}) {
  return <label>{props.label}<select required onChange={e=>props.update(e.currentTarget.value)}>
    <option value="" selected={!props.value}>选择列</option>
    <For each={props.headers}>{header=><option selected={props.value===header} value={header}>{header}</option>}</For>
  </select></label>;
}
