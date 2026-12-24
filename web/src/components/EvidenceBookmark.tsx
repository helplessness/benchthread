import {createSignal, createEffect, onCleanup, on, Show} from 'solid-js';
import {evidenceCenter} from '../api/paperWiki';
import {openEvidenceLibrary} from '../utils/wikiNavigation';
import { namedSite, capabilities } from '../siteSession';
import './EvidenceBookmark.css';

// A source pane may render hundreds of citations. Coalesce status reads per
// workspace into one request per render turn; no evidence payloads in memory.
type Listener = (saved:boolean) => void;
const requests = new Map<string, Map<string, Set<Listener>>>();
function lookup(workspace: string, id: string, callback: Listener) {
  const queue = requests.get(workspace) || new Map<string, Set<Listener>>();
  if (!requests.has(workspace)) {
    requests.set(workspace, queue);
    queueMicrotask(async () => {
      requests.delete(workspace);
      const ids = [...queue.keys()];
      for (let n=0;n<ids.length;n+=500) {
        const batch = ids.slice(n,n+500);
        try {
          const saved = new Set(await evidenceCenter(workspace,'saved',{ids:batch}));
          for(const key of batch) queue.get(key)?.forEach(fn=>fn(saved.has(key)));
        } catch { /* A failed status read must not block opening a source. */ }
      }
    });
  }
  if(!queue.has(id)) queue.set(id,new Set());
  queue.get(id)!.add(callback);
  return () => queue.get(id)?.delete(callback);
}

export type BookmarkEvent = {workspace:string; evidence_id:string; saved:boolean};
export const BOOKMARK = 'tcode-evidence-saved';
export default function EvidenceBookmark(props:{
  workspace:string; id:string; saved?:boolean; compact?:boolean; origin?:'chat'|'wiki'|'library';
  capture?:{doc_id:string;kind:'chunk'|'fact';ref:string};
}) {
  const available = !namedSite || (!!capabilities()?.wiki && !props.capture);
  const [saved,setSaved] = createSignal(false);
  const [busy,setBusy] = createSignal(false);
  const [error,setError] = createSignal('');
  let version = 0;
  createEffect(on(()=>[props.workspace,props.id,props.saved] as const, ([workspace,id,marked])=>{
    let changed = false;
    setSaved(Boolean(marked));
    setError('');
    setBusy(false);
    const stop = available && marked === undefined ? lookup(workspace,id,v=>{if(!changed) setSaved(v);}) : undefined;
    const sync = (e:Event)=>{
      const d = (e as CustomEvent<BookmarkEvent>).detail;
      if (d.workspace===workspace && d.evidence_id===id) {changed=true; setSaved(d.saved);}
    };
    window.addEventListener(BOOKMARK,sync);
    onCleanup(()=>{version++; stop?.(); window.removeEventListener(BOOKMARK,sync);});
  }));
  async function toggle() {
    if (busy()) return;
    setBusy(true); setError('');
    const seq=version, workspace=props.workspace;
    try {
      const result=props.capture && !saved()
        ? await evidenceCenter(workspace,'capture',props.capture)
        : await evidenceCenter(workspace,'bookmark',{evidence_id:props.id,saved:!saved()});
      window.dispatchEvent(new CustomEvent(BOOKMARK,{detail:{...result,workspace}}));
    } catch(e) {
      if (seq===version) setError(e instanceof Error?e.message:'收藏失败，请重试');
    } finally { if (seq===version) setBusy(false); }
  }
  return <span class="ev-pin">
    <button type="button" disabled={!available || busy()} aria-label={saved()?'取消收藏证据':'收藏证据'} aria-pressed={saved()}
      title={!available ? '本站未启用此项收藏' : saved()?'取消收藏，不删除原证据':'收藏到证据库，不复制文件'} onClick={()=>void toggle()}>
      <svg width="17" height="17" viewBox="0 0 20 20" fill={saved()?'currentColor':'none'} aria-hidden="true">
        <path stroke="currentColor" stroke-linejoin="round" stroke-width="1.6" d="M5 2.8h10a1 1 0 0 1 1 1V18l-6-4-6 4V3.8a1 1 0 0 1 1-1Z"/>
      </svg>
      <Show when={!props.compact}>{saved()?'已收藏':'收藏'}</Show>
    </button>
    <Show when={available && props.origin && (!props.capture || saved())}>
      <button type="button" onClick={()=>openEvidenceLibrary({evidenceId:props.id,workspace:props.workspace,origin:props.origin})}>证据库 ↗</button>
    </Show>
    <Show when={error()}><small role="alert">{error()}</small></Show>
  </span>;
}
