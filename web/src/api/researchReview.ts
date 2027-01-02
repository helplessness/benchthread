import {createSignal, onCleanup} from 'solid-js';
import {composerIdentity} from '../stores/composer';
import {explain, readResearch, researchWriter} from './researchControl';
import {workspaceQuery} from './research';
import type {Observation} from './researchDecision';

// Optional review sections share a short-lived operation ID, not a persistent draft.
// Read only after disclosure. A late response must not resurrect another project.
export function reviewState<T>(path:string,ws?:string,defaults:Record<string,string|number>={}) {
  const identity = composerIdentity(), write = researchWriter(ws);
  const [data,setData] = createSignal<T>();
  const [busy,setBusy] = createSignal(false), [error,setError] = createSignal(''), [notice,say] = createSignal('');
  let active=true, seq=0;
  const live=()=>active && identity===composerIdentity();
  const invalidate=()=>{++seq;setData(undefined);};
  onCleanup(()=>{active=false;});
  async function work(fn:()=>Promise<void>, notificationVersion?:()=>string) {
    if (busy()||!live()) return;
    // An automatic refresh can follow the writer's own broadcast. Keep the
    // acknowledgement until the underlying state changes or the next action.
    const version=notificationVersion?.();
    setBusy(true);setError('');
    if(!notificationVersion) say('');
    try {
      await fn();
      if(live() && notificationVersion && notificationVersion()!==version) say('');
    }
    catch(e) {if(live()) {say('');setError(explain(e));}}
    finally {if(live()) setBusy(false);}
  }
  async function load(params:Record<string,string|number>={}) {
    const n=++seq;
    const next=await readResearch<T>(path,ws,{...defaults,...params});
    if (live() && n===seq) setData(()=>next);
  }
  const reload=(params:Record<string,string|number>={})=>work(()=>load(params));
  const save=<R,>(part:string,body:object,revision:number,method?:string)=>write<R>(path+part,body,revision,method);
  const download=async(part:string,name:string)=>{
    const res=await fetch('/api/research'+path+part+'?'+workspaceQuery(ws));
    if (!res.ok) throw new Error((await res.json().catch(()=>({}))).detail||'无法读取原件，请重新核对。');
    const blob=await res.blob();
    if (live()) saveResearchBlob(blob,name);
  };
  return {data,busy,error,notice,say,live,work,load,reload,save,download,invalidate};
}

export function saveResearchBlob(blob:Blob,name:string) {
  const url=URL.createObjectURL(blob), link=document.createElement('a');
  link.href=url; link.download=name; link.click();
  window.setTimeout(()=>URL.revokeObjectURL(url),1000);
}

export type Study = {
  protocol_id:string; revision:number; plan_revision:number; timing:string; locked_at:string; digest:string;
  body:{task:string;design:string;groups:string[];unit_of_analysis:string;meaningful:number;rule:Observation;
    changes:string; changed:string[];holdout:string;split:string;stratified:boolean;original_version:string;next_check:string;stop:string;
    comparisons:string[];multiple:string;interim:string;purpose:string;
    predictions:{prediction_id:string;hypothesis:string;revision:number;statement:string;expected:string;counterexample:string;premise:string}[]};
};
type Summary={mean:number|null;n:number;sd:number|null;median:number|null;q1:number|null;q3:number|null;outliers:number};
export type RecordRow={value:number|null;[column:string]:string|number|null};
export type Observations = {
  dataset_id:string; protocol_id:string; source:string; n:number; stale:boolean; created_at:string;
  metadata:{input_ids:string[];sha256?:string;filename?:string;unit:string;conditions:string;method:string;origin:string;
    source_version:string;edit_row?:number;supersedes_id?:string};
  offset?:number; rows?:RecordRow[];
  result:{algorithm:string;seed:number;warnings:string[];evidence:string;independent_n:number|null;missing:number;
    input_digest:string;timing:string;summary:Summary;comparisons?:number;draws?:number;
    groups:(Summary & {group:string;stratum:string})[];
    strata:{stratum:string;units:number;estimate?:number;practical?:boolean;interval?:number[];p_adjusted?:number|null}[];
    effects:{prediction_id:string;relation:string}[]};
};
export type StudyView = {
  protocols:Study[];datasets:Observations[];tasks:Record<string,string[]>;failures:Record<string,string>;
  notes:{title:string;condition:string;retry:string;matches:boolean}[];
};
export const timing:Record<string,string>={prospective:'事前登记',retrospective:'事后分析',unknown:'登记时点未知'};
export const designs:Record<string,string>={description:'描述统计',single:'独立单组',paired:'配对比较',groups:'两独立组'};
export const expected:Record<string,string>={met:'达到判据',missed:'未达判据',uncertain:'待核对'};
export const effects:Record<string,string>={consistent:'方向一致',inconsistent:'方向不一致',inconclusive:'尚不能判断'};
export const warnings:Record<string,string>={
  sample_reused:'同一样本对应多个独立单元',inconclusive_interval:'区间未能明确区分计划幅度与未达判据',
  heterogeneous_strata:'各层结果不同，请按层核对',missing:'含缺失值，未填补',outliers_retained:'保留离群值',multiple_exploratory:'多次比较仅供探索',
  pair_unknown:'未标明配对',pair_incomplete:'配对不完整',duplicate_pair:'同组存在重复配对',unit_reused:'同一单元跨组',
  group_mismatch:'组别与设计不同',unit_unknown:'独立单元未知',mixed_groups:'混合了多个组',repeat_unclear:'重复测量层级待核对',
  unit_across_strata:'同一单元跨层',pair_across_strata:'同一配对跨层',batch_unknown:'采集批次未知',unexpected_strata:'尚未登记分层',
  stratum_missing:'缺少层标记',few_units:'独立单元不足',kind_mismatch:'来源不能代替实测',method_mismatch:'测量方法不同',
  metric_mismatch:'指标不同',unit_mismatch:'单位不同',conditions_mismatch:'条件不同',baseline_missing:'缺少对照',
  statistic_mismatch:'比较方式与判据不一致',holdout_unverified:'保留集未核实',reused_data:'已有分析使用过这批数据',
  interim:'中途查看',too_many_comparisons:'比较过多',exploratory_only:'仅供探索',
};
