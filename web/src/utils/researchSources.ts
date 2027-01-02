import type {GoalBatch, GoalState} from '../api/goalMode';
import type {ResearchExperiment} from '../api/research';
import {localTime} from '../api/researchControl';

export type LiveGoal = {sessionId:string; goal:GoalState};
export function batchSources(ex?:ResearchExperiment,live?:LiveGoal) {
  const sources = [];
  if (live && (!live.goal.experiment || !ex || live.goal.experiment.experiment_id===ex.experiment_id)) {
    for (const batch of live.goal.batches || []) if (!batch.review_note) sources.push({
      batch, title:'当前目标 · '+batch.label+' · '+batch.values.length+' 个读数',
      goal:{session_id:live.sessionId,goal_id:live.goal.id,batch_id:batch.id,record_id:'',confirm_project:!live.goal.experiment},
    });
  }
  for (const record of ex?.goal_records || []) {
    for (const batch of record.batches || []) if (!batch.review_note) sources.push({
      batch, title:'已保存 · '+batch.label+' · '+localTime(record.saved_at),
      goal:{session_id:record.session_id,goal_id:record.goal_id,batch_id:batch.id,record_id:record.id,confirm_project:false},
    });
  }
  return sources;
}

export function sameMeasurement(a:Partial<GoalBatch>,b:Partial<GoalBatch>) {
  return ['metric','method','unit','conditions'].every(key=>{
    const k=key as keyof GoalBatch;
    return !!a[k] && a[k]===b[k];
  });
}
export function nextVersion(version?:string) {
  if (!version) return '1';
  const match=version.match(/^(.*?)(\d{1,10})$/);
  if (!match) return version.slice(0,198)+'-2';
  const number=String(Number(match[2])+1).padStart(match[2].length,'0');
  return match[1].slice(0,200-number.length)+number;
}
