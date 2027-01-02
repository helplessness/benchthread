import { For, Show, createEffect, createSignal, createUniqueId, onMount, onCleanup, type Accessor } from 'solid-js';
import { sessionStore } from '../../stores/session';
import { isWorkflowModeAgent, usesFixedScheduler } from '../../utils/teamRegistry';
import { agentDisplayLabel, reasoningEffortLabel, reasoningEffortOptions } from './executionLabels';
import { autoSwarmAvailability, schedulerHelp } from '../../utils/schedulerCapabilities';
import SchedulerOptions from './SchedulerOptions';
import { modelDisplayLabel, isBoundModel } from './modelSelection';
import { currentGrant } from '../../desktop-app/subscriptionSnapshot';
import SubscriptionPicker from './SubscriptionPicker';
import { desktop } from '../../desktop-app/bridge';
import { namedSite } from '../../siteSession';
import BenchModelPicker, { type StationGroup } from './BenchModelPicker';
import { benchAccount } from '../../desktop-app/benchThread';
import type { ModelOption } from '../../api/catalog';
import type { SiteReasoning } from '../../api/resourceCatalog';

type RuntimeOption = { runtime_id: string; display_name: string; available: boolean; enabled: boolean; capabilities?: Record<string, unknown> };

type ExecutionSettingsProps = {
  side?: Pick<import('../MessageInput').SideComposer, 'id' | 'agentName' | 'running' | 'blocked' | 'effort'>;
  goalControlRef?: (element: HTMLDivElement) => void;
  goalMode?: Accessor<boolean>;
  guidingGoal?: Accessor<boolean>;
  agentPending?: Accessor<boolean>;
  agents: Accessor<Array<{ name: string; description: string; mode: string }>>;
  handleAgentChange: (name: string) => Promise<void>;
  handleReasoningEffortChange: (effort: 'minimal' | 'low' | 'medium' | 'high') => void;
  runtime: {
    selected: Accessor<string>;
    available: Accessor<RuntimeOption[]>;
    error: Accessor<string>;
    pending: Accessor<boolean>;
    onChange: (id: string) => Promise<void>;
  };
  model: {
    selected: Accessor<string>;
    available: Accessor<ModelOption[]>;
    visible: Accessor<ModelOption[]>;
    loading?: Accessor<boolean>;
    sites?: Accessor<StationGroup[]>;
    reasoning?: { policy: Accessor<SiteReasoning | undefined>; effort: Accessor<string | undefined>; choose: (value:string) => void };
    scope?: Accessor<{session_id: string; workspace_id: string} | undefined>;
    desktopScope?: Accessor<boolean>;
    onManage?: () => void;
    onBoundPending?: (busy: boolean) => void;
    onBoundChanged?: (model: string) => void;
    error: Accessor<string>;
    pending: Accessor<boolean>;
    onChange: (id: string) => Promise<void>;
    onRefresh?: () => void;
    onMenuReady?: (open: () => void) => void;
    hasDetails?: Accessor<boolean>;
    showDetails?: Accessor<boolean>;
    toggleDetails?: () => void;
  };
};

// The model selector follows the input card's width, including split panes.
export function bindModelSlot(details: HTMLDetailsElement, direct: Accessor<boolean> = () => false) {
  const pane = details.closest('.composer-input-card');
  let compact: boolean | undefined;
  const observer = new ResizeObserver(([entry]) => {
    const next = entry.contentRect.width <= 420;
    if (next !== compact) details.open = direct() || !next;
    compact = next;
  });
  if (pane) observer.observe(pane);
  else details.open = true;
  createEffect(() => { details.open = direct() || !compact; });
  const dismiss = (e: PointerEvent) => {
    if (compact && !direct() && details.open && !details.contains(e.target as Node)) details.open = false;
  };
  document.addEventListener('pointerdown', dismiss);
  onCleanup(() => {
    observer.disconnect();
    document.removeEventListener('pointerdown', dismiss);
  });
}

export default function ExecutionSettings(props: ExecutionSettingsProps) {
  const sessionId = props.side?.id ?? sessionStore.currentSessionId;
  const running = props.side?.running ?? sessionStore.isRunning;
  const agentName = props.side?.agentName ?? sessionStore.selectedAgentName;
  const [showExecution, setShowExecution] = createSignal(false);
  const panelId=createUniqueId();
  let root!:HTMLDivElement;
  let trigger!:HTMLButtonElement;
  let executionPanel: HTMLDivElement | undefined;
  let modelSelectRef: HTMLSelectElement | undefined;
  let openBenchPicker: (() => void) | undefined;
  let openSubscription: (() => void) | undefined;
  const desktopPicker = () => !!desktop?.modelSettings && !namedSite && !!props.model.onManage
    && props.runtime.selected() === 'tcode-native';
  const boundSource = () => desktopPicker() && isBoundModel(props.model.selected());
  const siteModel = () => props.model.selected().startsWith('site:');
  const efforts = (): string[] => siteModel() ? props.model.reasoning?.policy()?.efforts ?? [] : boundSource()
    ? reasoningEffortOptions.filter(value => currentGrant()?.efforts?.includes(value))
    : reasoningEffortOptions;
  const effort = () => siteModel() ? props.model.reasoning?.effort() ?? ''
    : props.side ? props.side.effort() : sessionStore.selectedReasoningEffort();
  function chooseEffort(value:string) {
    if (siteModel()) props.model.reasoning?.choose(value);
    else {
      const local = reasoningEffortOptions.find(level=>level===value);
      if (local) props.handleReasoningEffortChange(local);
    }
  }
  const useBenchPicker = () => !!(props.model.desktopScope?.() && (benchAccount().configured ||
    props.model.sites?.().some(group => group.official && group.balance)));
  onMount(()=>{
    const details = root.querySelector<HTMLDetailsElement>('.composer-model-slot')!;
    bindModelSlot(details, () => desktopPicker() || useBenchPicker());
    props.model.onMenuReady?.(() => {
      if (desktopPicker()) { openSubscription?.(); return; }
      if (useBenchPicker()) {
        details.open = true;
        openBenchPicker?.();
        return;
      }
      if (!modelSelectRef?.isConnected || modelSelectRef.disabled) return;
      details.open = true;
      modelSelectRef.focus();
      try { modelSelectRef.showPicker?.(); } catch { /* Open via keyboard if unsupported. */ }
    });
    const dismiss = (event: PointerEvent) => {
      const target = event.target as Node;
      if (showExecution() && !trigger.contains(target) && !executionPanel?.contains(target)) setShowExecution(false);
    };
    document.addEventListener('pointerdown',dismiss);
    onCleanup(()=>document.removeEventListener('pointerdown',dismiss));
  });

  createEffect(() => {
    const model = props.model.selected();
    props.model.visible();
    props.model.sites?.();
    queueMicrotask(() => {
      if (modelSelectRef && (model || props.model.sites?.()?.length) && modelSelectRef.value !== model) modelSelectRef.value = model;
    });
  });

  const isNativeHarness = () => props.runtime.selected() === 'tcode-native';
  const modelLabel = (model: ModelOption) => modelDisplayLabel(
    isNativeHarness() ? model : { id: model.id, name: model.name },
  );
  const selectedModelLabel = () => {
    const id = props.model.selected();
    const option = props.model.visible().find(item => item.id === id);
    if (id.startsWith('site:')) return option?.name || '请重新选择模型';
    return option ? modelLabel(option) : id ? modelDisplayLabel({ id, name: id }) : '选择模型';
  };
  const emptyModelLabel = () => props.model.loading?.() ? '正在加载模型…' : props.model.error() ? '模型加载失败' : '无可用模型';
  const switching = () => props.runtime.pending() || props.model.pending() || props.agentPending?.() || props.side?.blocked() || running();
  const planning = () => agentName() === 'plan' || (!props.side && sessionStore.currentSession()?.metadata?.plan_mode === true);
  const showScheduler = () => {
    const name = agentName();
    const agent = props.agents().find(item => item.name === name);
    return !props.side && isNativeHarness() && !props.goalMode?.() && !planning()
      && agent?.mode !== 'manager' && !usesFixedScheduler(name) && !isWorkflowModeAgent(name);
  };
  const nativeCapabilities = () => props.runtime.available().find(item => item.runtime_id === 'tcode-native')?.capabilities;
  const autoSwarm = () => autoSwarmAvailability(nativeCapabilities());
  const [schedulerReset, setSchedulerReset] = createSignal<string | null>(null);
  const selectScheduler = (mode: ReturnType<typeof sessionStore.selectedSchedulerMode>) => {
    const id = sessionId();
    if (id) sessionStore.updateSessionSchedulerMode(id, mode);
    else sessionStore.setSelectedSchedulerMode(mode);
  };
  createEffect(() => {
    if (nativeCapabilities()?.schedulerModes && showScheduler() && !running()
      && !autoSwarm().available && sessionStore.selectedSchedulerMode() === 'auto_swarm_builder') {
      selectScheduler('supervisor');
      setSchedulerReset(sessionId());
    }
  });

  return (
    <div ref={root} class="composer-execution-settings" onKeyDown={event=>{if(event.key==='Escape'&&showExecution()){event.preventDefault();event.stopPropagation();setShowExecution(false);trigger.focus();}}}>
      <div class="composer-execution-controls">
        <details class="composer-model-slot" classList={{"composer-inline-model":desktopPicker() || useBenchPicker()}}>
          <summary aria-label="展开模型选择" title="模型与推理强度">模型</summary>
          <div class="composer-model-fields">
        <Show when={!desktopPicker()} fallback={
          <SubscriptionPicker selected={props.model.selected()} label={selectedModelLabel()}
            running={running()} disabled={!!switching() || !sessionId()} manage={() => props.model.onManage?.()}
            available={props.model.available} sites={props.model.sites} scope={props.model.scope} side={!!props.side}
            empty={emptyModelLabel()} change={props.model.onChange} refreshModels={props.model.onRefresh}
            permissions={props.model.hasDetails?.() ? props.model.toggleDetails : undefined}
            pending={busy=>props.model.onBoundPending?.(busy)} changed={model=>props.model.onBoundChanged?.(model)}
            ready={open => { openSubscription = open; }}/>
        }>
        <Show when={!useBenchPicker()} fallback={
          <BenchModelPicker selected={props.model.selected} available={props.model.available} sites={props.model.sites}
            disabled={switching() || !sessionId()} empty={emptyModelLabel()}
            onRefresh={props.model.onRefresh} onChange={props.model.onChange} onManage={props.model.onManage}
            onPermissions={props.model.hasDetails?.() ? props.model.toggleDetails : undefined}
            ready={open => { openBenchPicker = open; }}/>
        }>
        <select
          ref={modelSelectRef}
          aria-label="模型"
          title={selectedModelLabel()}
          class="select select-sm h-8 w-[190px] min-w-0 shrink px-2 text-[11px] backdrop-blur-md sm:w-[220px]"
          style={{ background: 'color-mix(in srgb, var(--tcode-surface) 72%, transparent)', color: 'var(--tcode-text)', 'border-color': 'var(--tcode-border)' }}
          value={props.model.selected()}
          onFocus={() => props.model.onRefresh?.()}
          onChange={(event) => void props.model.onChange(event.currentTarget.value)}
          disabled={switching() || !sessionId() || props.model.available().length === 0}
        >
          <Show when={props.model.sites?.()?.length || props.model.selected().startsWith('site:')} fallback={
            <For each={props.model.visible()} fallback={<option value="">{emptyModelLabel()}</option>}>
              {(model) => <option value={model.id}>{modelLabel(model)}</option>}
            </For>
          }>
            <Show when={!props.model.selected()}><option disabled value="">请选择模型</option></Show>
            <Show when={props.model.selected().startsWith('site:') && !props.model.available().some(v => v.id === props.model.selected())}>
              <option disabled value={props.model.selected()}>{selectedModelLabel()}</option>
            </Show>
            <Show when={props.model.visible().some(v => !v.id.startsWith('site:'))}>
            <optgroup label="我的模型">
              <For each={props.model.visible().filter(v => !v.id.startsWith('site:'))}>
                {v => <option value={v.id}>{modelLabel(v)}</option>}
              </For>
            </optgroup>
            </Show>
            <For each={props.model.sites?.()}>{group =>
              <optgroup label={group.models[0]?.official ? '官方模型' : '自建 · ' + group.label + ' · ' + new URL(group.origin).host}>
                <For each={group.models} fallback={<option disabled>{group.error ? '模型暂不可用' : '暂无授权模型'}</option>}>
                  {(v, index) => <option value={v.ref}>{v.catalog?.label || v.name}
                    {!v.official && ' · ' + (group.models.filter(m => m.name === v.name).length > 1 ? '模型 ' + (index() + 1) : group.label)}</option>}
                </For>
              </optgroup>
            }</For>
          </Show>
        </select>
        </Show>
        </Show>
        <Show when={!desktopPicker() && !useBenchPicker() && props.model.hasDetails?.()}>
          <button type="button" class="site-info" aria-expanded={props.model.showDetails?.()}
            title="模型权限" aria-label="模型权限" onClick={() => props.model.toggleDetails?.()}>
            <svg aria-hidden="true" viewBox="0 0 24 24" width="17" height="17" fill="none"
              stroke="currentColor" stroke-width="1.8" stroke-linecap="round">
              <circle cx="12" cy="12" r="9"/><path d="M12 11v5m0-9v.3"/>
            </svg>
          </button>
        </Show>
        <Show when={isNativeHarness() && efforts().length > 0 && !props.guidingGoal?.()}>
          <select
            aria-label="推理强度"
            class="select select-sm h-8 w-[96px] px-2 text-[11px] backdrop-blur-md"
            style={{ background: 'color-mix(in srgb, var(--tcode-surface) 72%, transparent)', color: 'var(--tcode-text)', 'border-color': 'var(--tcode-border)' }}
            value={effort()}
            onChange={(event) => chooseEffort(event.currentTarget.value)}
            disabled={switching()}
          >
            <Show when={boundSource() && !efforts().includes(effort())}><option disabled value={effort()}>默认</option></Show>
            <For each={efforts()}>
              {(level) => <option value={level} selected={effort()===level}>{reasoningEffortLabel(level)}</option>}
            </For>
          </select>
        </Show>

          </div>
        </details>

        <button
          ref={trigger}
          type="button"
          aria-label="高级配置"
          aria-controls={panelId}
          aria-haspopup="true"
          aria-expanded={showExecution()}
          class={`h-8 shrink-0 rounded-md border px-2.5 text-[11px] font-medium transition-colors ${showExecution() ? 'border-[#66727b] bg-[#20272c]/70 text-white' : 'border-[#485159]/55 bg-[#0f1418]/30 text-[#aebbc4] hover:border-[#66727b] hover:text-white'}`}
          style={{ background: 'color-mix(in srgb, var(--tcode-surface) 68%, transparent)', color: 'var(--tcode-text)', 'border-color': 'var(--tcode-border)' }}
          onClick={() => setShowExecution((visible) => !visible)}
        >
          <svg aria-hidden="true" width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M4 7h16M4 17h16M9 4v6M15 14v6"/></svg><span>配置</span>
        </button>
        <Show when={props.goalControlRef}><div ref={props.goalControlRef} class="ml-auto shrink-0" /></Show>
      </div>

      <Show when={props.model.error()}>
        <div class="composer-model-error text-[11px] text-[#fca5a5]" role="status">{props.model.error()}</div>
      </Show>

      <Show when={showExecution()}>
        <div ref={executionPanel} id={panelId} role="region" aria-label="高级执行配置" class="composer-execution-popover grid gap-2 rounded-lg border p-2.5 backdrop-blur-xl md:grid-cols-3" style={{ background: 'var(--tcode-surface)', 'border-color': 'var(--tcode-border)' }}>
          <label class="min-w-0">
            <span class="mb-1 block text-[10px] uppercase tracking-[0.14em] text-[#7f8b93]">Harness</span>
            <select
              data-testid="harness-runtime-select"
              class="select select-sm w-full border-[#2a3136] bg-[#0b1013] text-[#e6edf3]"
              value={props.runtime.selected()}
              onChange={async (event) => {
                const select = event.currentTarget;
                await props.runtime.onChange(select.value);
                select.value = props.runtime.selected();
              }}
              disabled={!!props.side || switching()}
            >
              <For each={props.runtime.available()}>
                {(runtime) => (
                  <option value={runtime.runtime_id} selected={runtime.runtime_id === props.runtime.selected()}
                    disabled={!runtime.available || !runtime.enabled}>
                    {runtime.display_name}{!runtime.available ? '（未安装）' : !runtime.enabled ? '（未启用）' : ''}
                  </option>
                )}
              </For>
            </select>
          </label>

          <Show when={isNativeHarness()} fallback={
            <p class="self-center text-xs leading-5 text-[var(--tcode-text-muted)] md:col-span-2">
              运行模式由当前 Harness 管理，切回 BenchThread 后可设置原生模式和调度器。
            </p>
          }>
            <label class="min-w-0">
              <span class="mb-1 block text-[10px] uppercase tracking-[0.14em] text-[#7f8b93]">模式</span>
              <select
                aria-label="运行模式"
                class="select select-sm w-full border-[#2a3136] bg-[#0b1013] text-[#e6edf3]"
                value={agentName()}
                onChange={async (event) => {
                  const select = event.currentTarget;
                  await props.handleAgentChange(select.value);
                  select.value = agentName();
                }}
                disabled={!!props.side || switching()}
              >
                <For each={props.agents().length > 0 ? props.agents() : [{ name: 'build', description: '', mode: 'primary' }]}>
                  {(agent) => <option value={agent.name} selected={agent.name === agentName()}>
                    {agentDisplayLabel(agent.name)}
                  </option>}
                </For>
              </select>
            </label>

            <Show when={showScheduler()} fallback={
              <p class="self-center text-xs leading-5 text-[var(--tcode-text-muted)]">
                {props.goalMode?.() ? '目标模式不支持普通子任务调度。'
                  : planning() ? '退出计划阶段后可调度子任务。' : '由团队分配任务。'}
              </p>
            }>
              <label class="min-w-0">
                <span class="mb-1 block text-[10px] uppercase tracking-[0.14em] text-[#7f8b93]">调度器</span>
                <select
                  aria-label="调度器"
                  class="select select-sm w-full border-[#2a3136] bg-[#0b1013] text-[#e6edf3]"
                  value={sessionStore.selectedSchedulerMode()}
                  onChange={(event) => {
                    selectScheduler(event.currentTarget.value as ReturnType<typeof sessionStore.selectedSchedulerMode>);
                    setSchedulerReset(null);
                  }}
                  disabled={switching()}
                >
                  <SchedulerOptions autoSwarm={autoSwarm()} />
                </select>
                <span class="mt-1 block text-[11px] leading-5 text-[var(--tcode-text-muted)]">{schedulerHelp[sessionStore.selectedSchedulerMode()]}</span>
                <Show when={!autoSwarm().available}>
                  <span class="mt-1 block text-[11px] leading-5 text-[#9faeb7]">
                    自动群体构建不可用：{autoSwarm().reason}{schedulerReset() && schedulerReset() === sessionId() && sessionStore.selectedSchedulerMode() === 'supervisor' ? ' 已切换为监督式。' : ''}
                  </span>
                </Show>
              </label>
            </Show>
          </Show>

          <Show when={props.runtime.error()}>
            <div class="text-[11px] text-[#fca5a5] md:col-span-3">{props.runtime.error()}</div>
          </Show>

        </div>
      </Show>
    </div>
  );
}
