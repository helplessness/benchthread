import {describe, expect, it} from 'vitest';
import type {Autonomy, ModelOption} from '../api/researchControl';
import {boundedProjects, budgetRange, hasFeeLimit, overrides, preset, zeroLimit} from './researchBudget';

const rate:NonNullable<ModelOption['tariff']>={version:'v1',currency:'USD',bounded:true,
  input_micros_per_million:1000000,output_micros_per_million:2000000};
const cfg:Autonomy={min_minutes:360, max_rounds:4, max_requests:4, max_tokens:32000, projects:[],
  frequency:'normal', window_start:'08:00',window_end:'21:00', timezone:'UTC', currency:'USD',
  per_request_tokens:8000,output_tokens:48,monthly_micros:null,daily_micros:null,per_request_micros:null,
  allow_unpriced:false,include_existing:false,model:'test',paused_until:0};
const project={workspace_id:'a',research_id:'b'};

describe('research fees',()=>{
  it('estimates separate input/output ceilings and observes all three money limits',()=>{
    expect(budgetRange(cfg,rate)).toEqual({single:'0.008048',daily:'0.032192',currency:'USD'});
    const cap={...cfg,per_request_micros:2001,daily_micros:7000,monthly_micros:6789};
    expect(budgetRange(cap,rate)).toEqual({single:'0.002001',daily:'0.006789',currency:'USD'});
    expect(budgetRange({...cap,daily_micros:0},rate)).toEqual({single:'0',daily:'0',currency:'USD'});
    expect(budgetRange({...cap,monthly_micros:1},rate)?.single).toBe('0.000001');
    expect(budgetRange({...cap,max_requests:0},rate)?.daily).toBe('0');
  });
  it('rounds each side up even below one micro-unit, without float products',()=>{
    const tiny={...rate,input_micros_per_million:1,output_micros_per_million:1};
    expect(budgetRange(cfg,tiny)?.single).toBe('0.000002');
    const huge={...rate,input_micros_per_million:9999999999999,output_micros_per_million:9999999999999};
    expect(budgetRange({...cfg,per_request_tokens:1000000,max_tokens:1e9},huge)?.single).toBe('10000000');
    expect(budgetRange({...cfg,per_request_tokens:1000000,max_tokens:1e9,max_requests:1e9},huge)?.daily)
      .toBe('10000001999.999');
  });
  it('does not invent a price when authorization cannot be bounded',()=>{
    expect(budgetRange(cfg,null)).toBeUndefined();
    expect(budgetRange(cfg,{...rate,bounded:false})).toBeUndefined();
    expect(budgetRange({...cfg,currency:'CNY'},rate)).toBeUndefined();
    expect(budgetRange({...cfg,max_tokens:10},rate)).toBeUndefined();
    expect(budgetRange({...cfg,max_requests:NaN},rate)).toBeUndefined();
  });
  it('does not compute an estimate while editing a fractional or incomplete token limit',()=>{
    for(const patch of [{max_tokens:8500.5},{per_request_tokens:8001.5,max_tokens:7000},{max_tokens:NaN},
      {per_request_tokens:Infinity},{max_tokens:Number.MAX_SAFE_INTEGER+1},{output_tokens:4.5}]) {
      expect(budgetRange({...cfg,...patch},rate)).toBeUndefined();
    }
  });
  it('keeps the stricter project and site constraints, including explicit zero',()=>{
    const v={...cfg,projects:[{...project,daily_micros:0,monthly_micros:35000,max_requests:5,min_minutes:200}]};
    expect(hasFeeLimit(v)).toBe(true);
    expect(zeroLimit(v.projects[0])).toBe(true);
    expect(boundedProjects({...v,monthly_micros:30000})).toEqual([
      {...project,daily_micros:0,monthly_micros:30000,max_requests:4,min_minutes:360}]);
    expect(v.projects[0].max_requests).toBe(5);
  });
  it('keeps deliberate manual restrictions while switching presets',()=>{
    const modified={...cfg,max_requests:2,min_minutes:540,daily_micros:27000};
    const manual=overrides(modified);
    const lower=preset('low',modified,manual);
    expect(lower.max_requests).toBe(1);
    expect(preset('frequent',preset('never',lower,manual),manual)).toMatchObject({
      max_requests:2,min_minutes:540,max_rounds:12,max_tokens:96000,daily_micros:27000});
    expect(preset('custom',cfg)).toMatchObject({max_requests:4,min_minutes:360});
  });
});
