import type {Autonomy, Frequency, Limits, ModelOption, Scope} from '../api/researchControl';

export const frequencies = {never:'从不', low:'低频', normal:'一般', frequent:'频繁', custom:'自定义'};
export const moneyFields = [
  ['monthly_micros','月费用上限'],['daily_micros','每日费用上限'],['per_request_micros','单次费用上限'],
] as const;
export const hasFeeLimit = (value: Autonomy) =>
  [value,...value.projects].some(item=>moneyFields.some(([key])=>item[key]!=null));
export const zeroLimit = (value: Partial<Scope>) =>
  moneyFields.some(([key])=>value[key]===0) || value.max_requests===0 || value.max_rounds===0 || value.max_tokens===0;

const presets = {never:[0,0,0,0], low:[1440,1,1,8000], normal:[360,4,4,32000], frequent:[120,12,12,96000]};
const volumes = ['min_minutes','max_rounds','max_requests','max_tokens'] as const;
type Volume = Pick<Limits,typeof volumes[number]>;
export function ceilings(frequency:Frequency):Volume | undefined {
  if (frequency==='custom') return undefined;
  const [min_minutes,max_rounds,max_requests,max_tokens] = presets[frequency];
  return {min_minutes,max_rounds,max_requests,max_tokens};
}

export function overrides(prior:Autonomy):Partial<Volume> {
  if (prior.frequency==='never') return {};
  const initial=ceilings(prior.frequency);
  return Object.fromEntries(volumes.filter(key=>prior[key]!==initial?.[key]).map(k=>[k,prior[k]]));
}
export function preset(frequency:Frequency, prior:Autonomy, manual=overrides(prior)):Autonomy {
  const defaults=ceilings(frequency);
  if (!defaults) return {...prior, ...(prior.frequency==='never'?ceilings('normal'):{}),...manual,frequency};
  if (frequency==='never') return {...prior,...defaults,frequency};
  for (const key of volumes) {
    if (manual[key]!=null) defaults[key]=(key==='min_minutes'?Math.max:Math.min)(defaults[key],manual[key]!);
  }
  return {...prior,...defaults,frequency};
}

export function boundedProjects(draft:Autonomy):Scope[] {
  // A global limit also applies to every project. Do not require the user to
  // re-edit every override just because they have lowered a shared ceiling.
  return draft.projects.map(row=>{
    const item = {...row};
    for (const key of [...volumes,...moneyFields.map(([k])=>k)]) {
      const local=row[key], global=draft[key];
      if (local!=null && global!=null) item[key]=(key==='min_minutes'?Math.max:Math.min)(local,global);
    }
    return item;
  });
}

const million=1000000n;
const side=(tokens:number,rate:number)=>(BigInt(tokens)*BigInt(rate)+million-1n)/million;
const bound=(value:bigint,...caps:(number|null)[])=>caps.reduce<bigint>(
  (n,cap)=>cap!=null && BigInt(cap)<n?BigInt(cap):n, value);
const units=(n:bigint)=>String(n/million)+(n%million?'.'+String(n%million).padStart(6,'0').replace(/0+$/,''):'');

// Budget envelope, not a prediction. The provider checks bytes + framing and
// rounds input/output separately. Use integer micros even above JS safe range.
export function budgetRange(cfg:Autonomy, rate:ModelOption['tariff']) {
  if (!rate?.bounded || cfg.currency!==rate.currency || cfg.frequency==='never') return;
  const input=Math.min(cfg.per_request_tokens,cfg.max_tokens)-cfg.output_tokens;
  const fields=[input,cfg.per_request_tokens,cfg.max_tokens,cfg.output_tokens,cfg.max_requests,cfg.max_rounds,
    rate.input_micros_per_million,
    rate.output_micros_per_million,...moneyFields.map(([key])=>cfg[key]??0)];
  if (fields.some(n=>!Number.isSafeInteger(n) || n<0) || !input || !cfg.output_tokens) return;
  const worst=side(input,rate.input_micros_per_million)+side(cfg.output_tokens,rate.output_micros_per_million);
  const single=zeroLimit(cfg) ? 0n : bound(worst,cfg.per_request_micros,cfg.daily_micros,cfg.monthly_micros);
  const requests=BigInt(cfg.max_requests);
  const total=side(cfg.max_tokens,Math.max(rate.input_micros_per_million,rate.output_micros_per_million))+requests*2n;
  const daily=bound(single*requests,cfg.daily_micros,cfg.monthly_micros);
  return {single:units(single), daily:units(daily<total?daily:total), currency:cfg.currency};
}
