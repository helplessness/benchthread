import {describe,expect,it} from 'vitest';
import {amendedReadings,smallReadings,columnValues,groupColumns,guessHeader,parseResearchTable,sharedLabel,tableGroups} from './researchTable';
import {batchSources,nextVersion,sameMeasurement} from './researchSources';
import type {ResearchExperiment} from '../api/research';
import type {GoalState} from '../api/goalMode';

describe('Local spreadsheet import',()=>{
  it('reads quoted headers and embedded newlines without exporting the other columns',()=>{
    const table=parseResearchTable('data.CSV','\uFEFF"v, 1","memo"\r\n"1e-2","hidden ""x"""\r\n0,"x\nx"\r\n');
    expect(table.headers).toEqual(['v, 1','memo']);
    expect(columnValues(table,'v, 1')).toEqual([0.01,0]);
    expect(()=>columnValues(table,'memo')).toThrow(/第 2 行/);
    expect(()=>columnValues(table,'missing')).toThrow(/请选择/);
  });
  it.each(['v\n"2','v\n"2"x','v\n0"2"','v\n2\u0000','v\n2,3','v,\n1,2','v,v\n1,2','v\n',''])(
    'rejects malformed sheet %j',body=>expect(()=>parseResearchTable('d.csv',body)).toThrow());
  it('validates a complete column and fails closed on missing or composite values',()=>{
    for (const bad of ['', '"1,2"','2 3','Infinity','1e999','5a']) {
      const table=parseResearchTable('d.csv','v,notes\n0,a\n'+bad+',private');
      expect(()=>columnValues(table,'v')).toThrow(/第 3 行/);
    }
    expect(guessHeader(['Value','value','notes'],['value'])).toBe('');
    expect(guessHeader(['x','A - 答对数'],['a答对数'])).toBe('A - 答对数');
  });
  it('bounds spreadsheet and group sizes',()=>{
    const text='v\n'+'0\n'.repeat(1000);
    const full=parseResearchTable('d.csv',text);
    expect(columnValues(full,'v')).toHaveLength(1000);
    expect(()=>tableGroups(full,groupColumns(full.headers))).toThrow(/100 组/);
    expect(()=>parseResearchTable('d.csv',text+'1\n')).toThrow(/1000 行/);
    expect(()=>parseResearchTable('wide.csv','v,'.repeat(256)+'v\n')).toThrow(/256 列/);
  });
  it('maps only chosen groups and suggests exact shared metadata without guessing conflicts',()=>{
    const table=parseResearchTable('r.TSV','group\tA\tB\tn\tnotes\t样本批次\t标签版本\np\t2\t3\t5\tx\tK\t1\nq\t3\t1\t4\ty\tK\t2');
    const mapping=groupColumns(table.headers);
    expect(tableGroups(table,mapping)).toEqual([{group:'p',a:2,b:3,n:5},{group:'q',a:3,b:1,n:4}]);
    expect(sharedLabel(table,['样本批次'])).toBe('K');
    expect(sharedLabel(table,['标签版本'])).toBe('');
    expect(sharedLabel(table,['unknown'])).toBe('');
    expect(()=>tableGroups(table,{...mapping,n:mapping.a})).toThrow(/重复选择/);
    table.rows[1][0]='p';
    expect(()=>tableGroups(table,mapping)).toThrow(/第 3 行/);
    table.rows[1][0]='q';table.rows[1][1]='5';
    expect(()=>tableGroups(table,mapping)).toThrow(/超出/);
  });
});

describe('Existing records and labels',()=>{
  it('amends one reading by its one-based index and preserves prior evidence',()=>{
    const prior=Array.from({length:1000},(_,i)=>i);
    const form=new FormData();
    expect(amendedReadings(prior,form)).toEqual(prior);
    form.set('previous_index','1000');
    form.set('replacement_value','-1.25');
    expect(amendedReadings(prior,form)).toEqual([...prior.slice(0,-1),-1.25]);
    expect(prior[999]).toBe(999);
    for (const value of ['','1,2','Infinity']) {
      form.set('replacement_value',value);
      expect(()=>amendedReadings(prior,form)).toThrow();
    }
    for (const index of ['0','-1','1.1','1001']) {
      form.set('previous_index',index);
      expect(()=>amendedReadings(prior,form)).toThrow(/序号/);
    }
  });
  it('retains padded versions and the server length limit',()=>{
    expect(nextVersion()).toBe('1');
    expect(nextVersion('c-008')).toBe('c-009');
    expect(nextVersion('v')).toBe('v-2');
    expect(nextVersion('x'.repeat(199)+'9')).toHaveLength(200);
  });
  it('does not silently reuse a control without all four matching conditions',()=>{
    const item={unit:'nm',metric:'drift',conditions:'T',method:'m'};
    expect(sameMeasurement(item,{...item})).toBe(true);
    for (const key of Object.keys(item)) expect(sameMeasurement(item,{...item,[key]:''})).toBe(false);
  });
  it('filters pending corrections and unrelated live experiments, retaining the saved record ID',()=>{
    const batches=[{id:'a',label:'old',values:[1]},{id:'b',label:'fix',values:[2],review_note:'pending'}];
    const goal={id:'g',batches} as GoalState;
    const experiment={experiment_id:'e',goal_records:[{id:'r',session_id:'s',goal_id:'g',saved_at:'2026-12-28T08:00:00Z',batches}]} as ResearchExperiment;
    expect(batchSources(experiment,{sessionId:'s',goal}).map(s=>s.goal.confirm_project)).toEqual([true,false]);
    const other={...goal,experiment:{experiment_id:'other'}} as GoalState;
    expect(batchSources(experiment,{sessionId:'s',goal:other}).map(s=>s.goal.record_id)).toEqual(['r']);
  });
});


it('takes up to six individual reading cells and never silently skips a gap',()=>{
  const parse=(...items:string[])=>{
    const form=new FormData();
    for (const v of items)form.append('reading',v);
    return smallReadings(form);
  };
  expect(parse('0','-0.05','2e2','','')).toEqual([0,-.05,200]);
  expect(parse(...Array(6).fill('2'))).toEqual(Array(6).fill(2));
  for (const bad of [['1','','3'],['1,2'],[],Array(7).fill('1')])expect(()=>parse(...bad)).toThrow();
});
