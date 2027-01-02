import { createMemo, createSignal, For } from 'solid-js';
import type { Accessor, JSX } from 'solid-js';
import WikiReviewPager from './WikiReviewPager';

export const resourcePageSize = 10;

/** Keep filtering, selection and actions in their native panels. */
export default function ResourceList<T>(props:{
  label:string; each:readonly T[]; filter?:string; pageSize?:number; selected?:(item:T)=>boolean; fallback?:JSX.Element;
  children:(item:T,index:Accessor<number>)=>JSX.Element;
}) {
  const size = () => props.pageSize ?? resourcePageSize;
  const cursor = createMemo(()=>{
    void props.filter;
    return createSignal<number>();
  });
  // A selection can arrive after the list opens. Follow it until the user pages manually.
  const page = createMemo(() => {
    const selected = !props.filter && props.selected;
    const requested = cursor()[0]() ?? (selected ? Math.floor(props.each.findIndex(selected)/size()) : 0);
    return Math.max(0,Math.min(requested,Math.ceil(props.each.length/size())-1));
  });
  const rows = () => props.each.slice(page()*size(),(page()+1)*size());
  return <>
    <WikiReviewPager compact label={props.label} total={props.each.length} size={size()}
      page={page()} move={p=>cursor()[1](p)}/>
    <For each={rows()} fallback={props.fallback}>{props.children}</For>
  </>;
}
