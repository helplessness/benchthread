import type {FollowUp, InquiryStep} from './researchDecision';

export type PaperRef = {
  key:string; title:string; sources:string[]; ids:Record<string,string>; version:string; doc_id?:string;preview_key?:string;
  year?:number; authors?:string[]; level:string; stance:string; edge:string; verified:boolean;
  conditions:string; limit:string; metric:string; search_excerpt?:string;
  location?:{page:number; paragraph:number; quote:string; segment:string};
};
export type Investigation = {
  summary?:string; state:string; mode?:string; coverage?:string; conflict?:boolean;
  binding?:string; revoke_binding?:string; refs:PaperRef[]; requests?:number; expires?:number;
  errors?:unknown[]; checked?:number; independent?:number; missing?:string[]; required?:string[];
  directions?:{key:string;state:string;required:boolean}[];
  recheck?:{passages:number;revised:boolean;conditions:string[];local_counter:number};
  permit?:{mode:'metadata'|'document';queries:{source:string;text:string}[];identifiers:string[];
    purpose:string;host:string;sources:string[];limit:number;citation_depth:number;fee:number;
    max_candidates:number;valid_seconds:number;preview_expires:number};
};
export type MethodPlan = {
  title:string;reason:string;method:string;metric:string;scope:string;stop:string;source:string;
  exploratory:boolean;limitation?:string;labels?:string[];lines?:[number,number];
  environment?:{platform:string;python:string;sqlite:string;profile:string};
  verification?:string;source_digest?:string;environment_digest?:string;
};
type Pair = [number,number];
export type Supplement = {
  method:string;summary:string;unit:string;job_id:string;artifact:string;program:string;
  environment:string;evidence:string;points?:number;rates?:Pair;
  table:{stratum?:string;before:Pair;after:Pair;weight?:Pair;points?:number;interval?:Pair;
    both?:number;old_only?:number;new_only?:number;neither?:number}[];
  excluded?:{old_unmatched:number;new_unmatched:number;changed:number;duplicate_keys:number;missing_keys:number};
};
export type Chapter = {
  question_id:string;revision:number;version:string;title:string;purpose:string;tracking:string;
  deadline:string;change:string;next:string;basis?:string;phase?:string;follow_revision?:number;
  forecast?:FollowUp['forecast'];attempts:{state:string;label:string;job?:string;charge?:{cost_micros?:number};
    locator?:string;method?:MethodPlan;inputs?:string[];artifact?:string;target?:string}[];
  analysis?:Supplement;steps:InquiryStep[];investigation?:Investigation;limits:string[];
  counter_steps:number[];counter_papers:number[];changed:boolean;review:string;
};
export type StudyReport = {
  scope:string;partial:boolean;binding:string;title:string;goal:string;revision:number;question_id:string;
  chapters:Chapter[];notice:string;review:string;export_available:boolean;
};
export type StudyPreview = {
  readable:string;missing:string[];source_digest:string;revision:number;preview_digest:string;
  estimated_bytes:number;export_ready:boolean;counts:Record<string,number>;
};
export type StudyExport = {pack_id:string; archive_name:string; created_at:string; sha256:string};
export const shortVersion = (v?:string)=>v?.replace(/^sha256:/,'').slice(0,10)||'待核对';
