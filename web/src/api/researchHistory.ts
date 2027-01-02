import {operationId, postResearch, type AccountView, type Autonomy, type HistoryGrant, type ProjectBudget, type Scope} from './researchControl';
import {composerIdentity} from '../stores/composer';

export type HistoryAction='track'|'follow'|'snooze'|'ignore'|'incorrect'|'known'|'restore';
export type HistoryItem = {
  finding_id:string; revision:number; watermark:number;
  state:'proposed'|'snoozed'|'ignored'|'known'|'incorrect'|'tracked'|'stale';
  question:string; decision_at_stake:string; minimum_check?:string; tracked?:string;
  via?:'model'|'local'; important?:boolean;
};
export type HistoryDetail = HistoryItem & {
  usage?:{exposure?:string|null};
  follow_preview?:import('./researchDecision').FollowPreview;
  claims?:{text:string;ref_ids:string[]}[]; alternatives?:{explanation:string;prediction:string}[];
  stop_when?:string; unknowns?:string[]; scope?:string; request_id?:string;
  counter_refs?:string[]; why_now?:string;
  sources?:{ref_id:string;kind:string;label:string;version:string}[];
};
export type HistoryOverview = {
  budget?:ProjectBudget|null;
  workspace_id?:string; title?:string; grant_revision?:string;
  enabled:boolean; configured?:boolean; available?:boolean; status:string; watermark:number; next_before?:number;
  items:HistoryItem[]; last_scan?:number; next_check?:number; coverage?:Record<string,number>;
  scanned?:number; excluded?:number; errors?:Record<string,string>; remaining?:number; blocked?:string;
  reasons?:Record<string,number>; excluded_by_reason?:Record<string,number>;
  timezone?:string; latest_usage?:{request_id:string;state:string;tokens:number|null;reserved_tokens?:number;created:number}|null;
};
export const sameScope=(a:Scope,b:Scope)=>a.research_id===b.research_id && a.workspace_id===b.workspace_id;
export const pickScope=(a:Scope)=>({workspace_id:a.workspace_id,research_id:a.research_id});
export const historyDefaults=(project:Scope,view:AccountView):HistoryGrant=>{
  const sources = (['project','chat','knowledge'] as const).filter(key=>!!view.capabilities.history?.[key]);
  return {...pickScope(project),sources,model_sources:[...sources],digest:false,
    ...(view.capabilities.history?.inquiry ? {inquiry:true} : {})};
};
export async function previewHistory(view:AccountView, settings:Autonomy, history:HistoryGrant){
  const identity=composerIdentity();
  const model=view.capabilities.models.find(m=>m.model===settings.model);
  if (!history.sources.length || !model) throw new Error('请选择可用来源和模型。');
  const result=await postResearch<AccountView>('/autonomy',{
    action:'preview',expected_revision:view.revision,operation_id:operationId(),
    settings,model_revision:model.revision,history_changes:[history],
  },undefined,'PATCH');
  const prepared=result.history_preview?.find(g=>sameScope(g,history));
  if (identity!==composerIdentity() || !prepared?.confirmation || result.revision!==view.revision)
    throw new Error('设置已变化，请重新查看范围。');
  return {...history,confirmation:prepared.confirmation};
}
