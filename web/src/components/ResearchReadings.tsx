import {For, Show, createSignal} from 'solid-js';
import './ResearchReadings.css';

const size=12;

export function ReadingPage(props:{values:number[];unit?:string}) {
  const [start,move]=createSignal(0);
  const count=()=>props.values.length;
  const first=()=>start()<count()?start():0;
  return <Show when={count()>size} fallback={<p class="goal-raw">{props.values.join('，')} {props.unit}</p>}>
    <div class="rd-values" role="group" aria-label="原始读数分页">
      <div class="rd-range">
        <span aria-live="polite">{first()+1}–{Math.min(first()+size,count())} / {count()} {props.unit}</span>
        <div><button type="button" aria-label="上一页读数" disabled={!first()} onClick={()=>move(first()-size)}>上一页</button>
          <button type="button" aria-label="下一页读数" disabled={first()+size>=count()} onClick={()=>move(first()+size)}>下一页</button></div>
      </div>
      <ol start={first()+1}><For each={props.values.slice(first(),first()+size)}>{value=>
        <li>{value}</li>}</For>
      </ol>
    </div>
  </Show>;
}

export function PreviousReadings(props:{values:number[];unit?:string}) {
  const [edit,setEdit]=createSignal(false);
  const [index,setIndex]=createSignal('1');
  return <div class="goal-full rd-previous">
    <p>沿用原批次的 {props.values.length} 个读数。更正后仍保留原版。</p>
    <label class="rd-check goal-table-consent">
      <input type="checkbox" checked={edit()} onChange={e=>setEdit(e.currentTarget.checked)}/>只改一个读数
    </label>
    <Show when={edit()}>
      <div class="rd-correction">
        <label>读数序号<input type="number" name="previous_index" value={index()} min="1" max={props.values.length} required
          onInput={e=>setIndex(e.currentTarget.value)}/></label>
        <label>新读数<input type="number" step="any" name="replacement_value" required/></label>
      </div>
      <small>按数据顺序从 1 计数，不含表头。原值 {props.values[Number(index())-1] ?? '—'} {props.unit}</small>
    </Show>
  </div>;
}


// The owner retains the short draft while the user inspects a file or switches
// input modes. Large batches are imported or edited from the original version.
export function createReadingFields(prior:number[]) {
  const draft=prior.length<=6?prior.map(String):[];
  const [length,resize]=createSignal(Math.max(3,draft.length));
  return function ReadingFields() {
    return <div class="goal-full rd-manual">
      <div class="rd-readings">
        <For each={Array.from({length:length()},(_,i)=>i)}>{i=><label>读数 {i+1}
          <input type="number" name="reading" step="any" required={i===0} value={draft[i]??''}
            onInput={e=>{draft[i]=e.currentTarget.value;}}/>
        </label>}</For>
      </div>
      <Show when={length()<6}><button type="button" onClick={()=>resize(length()+1)}>增加一个读数</button></Show>
      <small>更多读数可以从表格导入。</small>
    </div>;
  };
}
