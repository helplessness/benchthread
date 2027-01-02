import {For, Show} from 'solid-js';
import {moneyFields} from '../utils/researchBudget';
import {explain, localTime, type AccountView, type Limits, type ProjectUsage, type Scope} from '../api/researchControl';
import type {ResearchProject} from '../api/research';

export const states: Record<string,string> = {
  reserved:'预留中', submitted:'已请求', unknown:'待核对', settled:'已结算', queued:'排队中',
  sending:'投递中', displayed:'已显示', suppressed:'已静默', unsupported:'系统不支持',
  failed:'失败', cancelled:'已取消', sent:'已发出', accepted:'渠道已接收',
};
export const amount = (n: number|null, currency='') => n == null ? '未知' : String(n/1e6) + (currency ? ' ' + currency : '');
export const sameScope = (a: Scope, b: Scope) => a.workspace_id === b.workspace_id && a.research_id === b.research_id;
export const limitFields = [
  ['min_minutes','最短间隔（分钟）'],['max_rounds','每日轮数'],['max_requests','每日请求数'],['max_tokens','每日 token'],
] as const;

export function LimitsForm(props: {value: Partial<Scope>; currency: string; project?: boolean; part?:'money'|'volume'|'short';
  ceiling?: Partial<Limits>; update: (patch: Partial<Scope>) => void}) {
  return <div class="rd-fields">
    <Show when={!props.part || props.part==='volume'}><For each={limitFields}>{([key,name]) => <label>{name}
      <input type="number" min={key==='min_minutes' ? props.ceiling?.min_minutes || 1 : 0}
        max={key==='min_minutes' ? 1e9 : props.ceiling?.[key] ?? 1e9}
        required={!props.project} placeholder={props.project ? '随账号' : ''} value={props.value[key] ?? ''}
        onInput={e => props.update({[key]:e.currentTarget.value === '' ? null : e.currentTarget.valueAsNumber})}/>
    </label>}</For></Show>
    <For each={moneyFields}>{([key,name]) =>
      <Show when={!props.part || props.part===(key==='monthly_micros'?'money':'short')}>
        <label>{name}（{props.currency}）
          <input type="number" min="0" step="0.000001" max={(props.ceiling?.[key] ?? 1e15)/1e6}
            placeholder={props.project ? '随账号' : '留空不设金额限制'}
            value={props.value[key] == null ? '' : String(props.value[key]!/1e6)}
            onChange={e => {
              const field=e.currentTarget;
              // Keep invalid drafts editable. Never round a smaller cap up to a valid amount.
              if (field.validity.valid) props.update({[key]: field.value==='' ? null : Math.round(field.valueAsNumber*1e6)});
            }}/>
        </label>
      </Show>}</For>
  </div>;
}

export function ProjectPicker(props: {ws?: string; active: ResearchProject[]; selected: Scope[];
  update: (rows: Scope[]) => void; currency?: string; limits?: Limits}) {
  const ids = () => Array.from(new Set([
    ...props.active.map(p => JSON.stringify([props.ws,p.research_id])),
    ...props.selected.map(p => JSON.stringify([p.workspace_id,p.research_id])),
  ]));
  return <fieldset class="rd-group"><legend>参与课题</legend>
    <Show when={!props.active.length}><p>当前工作区没有可加入的课题。请先在研究中心创建或恢复课题。</p></Show>
    <For each={ids()}>{key => {
      const [workspace_id,research_id] = JSON.parse(key) as string[];
      const ref = {workspace_id, research_id};
      const found = () => props.selected.find(row => sameScope(ref,row));
      const active = () => props.ws === workspace_id && props.active.find(p => p.research_id === research_id);
      return <div><label class="rd-check">
        <input type="checkbox" checked={!!found()} disabled={!found() && !active()}
          onChange={e => props.update(e.currentTarget.checked ? [...props.selected,ref] : props.selected.filter(p=>!sameScope(p,ref)))}/>
        {props.active.find(p=>props.ws===workspace_id && p.research_id===research_id)?.title || '课题尾号 '+research_id.slice(-6)}
        <small>{workspace_id}</small>
      </label>
      <Show when={found() && props.currency}><details><summary>单课题限额（只能收紧）</summary>
        <LimitsForm project currency={props.currency!} value={found() || {}} ceiling={props.limits}
          update={patch=>props.update(props.selected.map(p=>sameScope(ref,p) ? {...p,...patch} : p))}/>
      </details></Show></div>;
    }}</For>
    <small>在其他工作区打开设置，可加入该工作区的课题。移除后{props.currency?'不再为该课题发起新请求。':'不再主动推送该课题的动态。'}</small>
  </fieldset>;
}

export function LimitFeedback(props:{item:ProjectUsage['last_limit'];currency?:string;zone?:string}) {
  return <Show when={props.item}>{hit=><p class="rd-warn">
    上次跳过分析 · {explain(hit().reason)} 预计需预留 {hit().tokens} token，费用{amount(hit().micros,props.currency)}。
    <small>{localTime(hit().created,props.zone)}</small>
  </p>}</Show>;
}

export function Usage(props: {view: AccountView; refresh: () => void; busy: boolean;
  title:(scope:Scope)=>string}) {
  const view = () => props.view, cfg = () => view().settings, usage = () => view().usage;
  const money = (n: number|null) => amount(n,cfg().currency);
  return <section aria-label="共享账本" class="rd-section">
    <div class="rd-line"><h3>本账号的共享用量</h3>
      <button type="button" onClick={props.refresh} disabled={props.busy}>刷新账本</button></div>
    <div class="rd-ledger">
      <span>今日轮数<strong>{usage().rounds}{view().enabled && ' / ' + cfg().max_rounds}</strong></span>
      <span>今日请求<strong>{usage().requests}{view().enabled && ' / ' + cfg().max_requests}</strong></span>
      <span>今日 token<strong>{usage().tokens}{view().enabled && ' / ' + cfg().max_tokens}</strong><small>另预留 {usage().reserved_tokens}</small></span>
      <Show when={cfg().daily_micros != null}>
        <span>今日结算<strong>{money(usage().daily_spent_micros)}</strong></span>
        <span>今日预留<strong>{money(usage().daily_reserved_micros)}</strong></span>
        <span>今日可用<strong>{money(usage().daily_available_micros)}</strong><small>上限 {money(cfg().daily_micros)}</small></span>
      </Show>
      <span>本月结算<strong>{money(usage().spent_micros)}</strong></span>
      <span>本月预留<strong>{money(usage().reserved_micros)}</strong></span>
      <span>本月可用<strong>{cfg().monthly_micros == null ? '未设金额上限' : money(usage().available_micros)}</strong>
        <Show when={cfg().monthly_micros!=null}><small>上限 {money(cfg().monthly_micros)}</small></Show></span>
    </div>
    <Show when={cfg().per_request_micros!=null}><p>单次费用上限 {money(cfg().per_request_micros)}。</p></Show>
    <Show when={view().enabled && usage().warning}><p class="rd-warn" role="status">
      {usage().warning==='exhausted' ? '已达到上限，暂停新请求。' : '已使用至少一项额度的 80%。'}</p></Show>
    <Show when={usage().unknown_requests || usage().unknown_costs || usage().daily_unknown_costs}><p class="rd-warn">待核对请求 {usage().unknown_requests} 笔，计价未知 {Math.max(usage().unknown_costs, usage().daily_unknown_costs || 0)} 笔。缺少回执的预留不会自动释放或重发。</p></Show>
    <small>仅统计本站点同账号的后台研究，按 {cfg().timezone} 计日。{view().manual_tasks}。</small>
    <details><summary>最近的请求与费用（{view().entries.length}）</summary>
      <For each={view().entries} fallback={<p>尚无已占用额度的请求。</p>}>{row =>
        <div class="rd-entry"><strong>{states[row.state] || row.state}</strong> {localTime(row.created, cfg().timezone)}
          <p>{props.title(row)}</p>
          <p>预留 {row.reserved_tokens} token，{amount(row.reserved_micros,row.currency)}。实际 {row.tokens ?? '未知'} token，{amount(row.micros,row.currency)}。</p>
          <Show when={row.reason}><small>{explain(row.reason)}</small></Show>
          <details><summary>核对请求编号</summary><code>{row.request_id}</code></details>
        </div>}</For>
    </details>
  </section>;
}
