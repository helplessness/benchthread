import {createSignal, onCleanup, onMount} from 'solid-js';
import {explain, listenResearchChanges, projectPath, readResearch, researchWriter} from './researchControl';
import {composerIdentity} from '../stores/composer';

export type Mode = 'ask'|'limited'|'suggest';
export const modes = {ask:'确认后执行',suggest:'仅建议',limited:'限定范围自动执行'};
export const states:Record<string,string> = {
  waiting_goal:'等待目标交接',pending:'待你确认',approved:'已同意',deferred:'已暂缓',rejected:'已拒绝',withdrawn:'已撤销',
  reserved:'已预留',prepared:'已准备',linked:'已关联',ready:'待启动',dispatched:'执行中',uncertain:'原号待核对',
  void:'未启动',settled:'复核完成',
};
export type Offer = {
  offer_id:string; binding:string; state:string; revision:number; decision_id:string; title:string; step:string;
  purpose:string; basis:string; plan_revision:number; reason:string; waiting:string; stop:string;
  inputs:{source:string;role:string;input_id:string;source_version:string}[];
  run_id?:string; experiment_id?:string; updated_at:string; missing:string[]; allow_scope:boolean;
  limits:{max_runs:number;max_minutes:number}; accepted?:boolean;
  result?:{summary:string; artifact:{relative_path:string;sha256:string}; actual:{requests:number;tokens:number;runs:number};
    results:{by_hour?:{hour:number;count:number;mean:number}[];independent?:{sensitivity_changes:number|null}}};
};
type Status = {
  enabled:boolean; reason:string; can_prepare:boolean; offers:Offer[]; deadline:number; generation:number; revision:number;
  current_decision_id:string; remaining:number;
  preference:{mode:Mode; revision:number; active?:boolean; used:number;
    scope:{title?:string; plan_revision?:number; until?:number; count?:number}};
};

export function executionState(researchId:string, ws?:string, decisionId?:string, changed?:()=>void) {
  const path = projectPath(researchId)+'/execution', identity = composerIdentity(), write = researchWriter(ws);
  const [data,setData] = createSignal<Status>();
  const [busy,setBusy] = createSignal(false);
  const [error,setError] = createSignal('');
  const [loading,setLoading] = createSignal(true);
  const row = ()=>data()?.offers[0];
  let disposed=false, sequence=0, timer:number|undefined;
  const current = ()=>!disposed && identity===composerIdentity();
  function refresh() {
    const at=++sequence;
    window.clearTimeout(timer);
    return readResearch<Status>(path,ws,{decision_id:decisionId||''}).then(value=>{
      if (!current() || at!==sequence) return;
      // A duplicate broadcast or a second window refreshing another task
      // must not remount the active button or clear the user's scope choice.
      const existing=row(), next=value.offers[0];
      if (existing && next && existing.offer_id===next.offer_id && existing.revision===next.revision
        && existing.binding===next.binding) value.offers[0]=existing;
      setData(value); setError('');
      if (['reserved','linked','prepared','approved','ready','dispatched'].includes(row()?.state||'')) {
        timer = window.setTimeout(()=>void refresh(),2000);
      } else if (value.preference.mode==='limited' && value.preference.scope.until &&
                 value.preference.used<(value.preference.scope.count||0)) {
        // Recheck once at the scope deadline even if the settings page stays open.
        const remaining=value.preference.scope.until*1000-Date.now();
        if (remaining>0) timer=window.setTimeout(()=>void refresh(),remaining+50);
      }
    }).catch(e=>{if(current() && at===sequence) setError(explain(e));})
      .finally(()=>{if(current() && at===sequence)setLoading(false);});
  }
  onMount(()=>{
    void refresh();
    onCleanup(listenResearchChanges(kind=>{
      if (current() && !busy() && (kind==='execution'||kind==='suggestions')) void refresh();
    }));
  });
  onCleanup(()=>{disposed=true;window.clearTimeout(timer);});
  async function submit(endpoint:string, body:object, revision:number, method?:string, reloadPlan=true) {
    if (busy()||!current()) return;
    ++sequence;window.clearTimeout(timer);
    setBusy(true);setError('');
    try {
      await write(path+endpoint,body,revision,method);
      if (!current()) return;
      await refresh();
      if (current() && reloadPlan) changed?.();
      return true;
    } catch (e) {
      if (current()) setError(explain(e)+' 请先刷新核对原记录。');
    } finally {if(current())setBusy(false);}
  }
  const ref = (item:Offer)=>({offer_id:item.offer_id,binding:item.binding});
  return {
    data,row,busy,error,loading,refresh,
    act:(item:Offer,action:string)=>submit('/actions',{action,...ref(item)},item.revision, 'POST',
      ['approve','reconcile','withdraw'].includes(action)),
    prepare:()=>submit('/prepare',{decision_id:decisionId,generation:data()!.generation},data()!.revision),
    setMode:(mode:Mode, item?:Offer, count?:number, hours?:number)=>submit('/preferences', {
      mode,...(item?{...ref(item),offer_revision:item.revision,count,hours,confirm_scope:true}:{}),
    },data()!.preference.revision,'PATCH'),
  };
}
