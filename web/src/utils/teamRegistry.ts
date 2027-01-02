import { createSignal } from 'solid-js';

export type TeamWorkerCatalogEntry = {
  name: string;
  agent_name?: string;
  role?: string;
  enabled?: boolean;
  visible?: boolean;
  resident?: boolean;
  permission_preset?: string;
  deletable?: boolean;
  peer_whitelist?: string[];
  skill_tags?: string[];
  metadata?: Record<string, any>;
};

export type TeamCatalogEntry = {
  key: string;
  display_name: string;
  runtime_agent: string;
  visible_agent_name: string;
  slug?: string;
  source?: string;
  delegation_reason?: string;
  hidden_agent_names?: string[];
  execution_agent_names?: string[];
  bootstrap_agent_names?: string[];
  team_mode_agent_names?: string[];
  workflow_mode_agent_names?: string[];
  forced_scheduler_agent_names?: string[];
  mode_hint_visible?: string;
  mode_hint_runtime?: string;
  supports_memory?: boolean;
  supports_subagents?: boolean;
  worker_names?: string[];
  resident_worker_names?: string[];
  session_prefixes?: string[];
  disabled_worker_names?: string[];
  workers?: TeamWorkerCatalogEntry[];
  available?: boolean;
};

// A missing or empty workspace registry must never reactivate an uninstalled team.
const [catalogEntries, setCatalogEntries] = createSignal<TeamCatalogEntry[]>([]);

const MANAGER_AGENT_NAMES = new Set(['manager']);

function normalizeNames(...groups: Array<string[] | undefined>): string[] {
  const merged = groups.flatMap((group) => group || []);
  const result: string[] = [];
  const seen = new Set<string>();
  for (const item of merged) {
    const value = String(item || '').trim();
    if (!value) continue;
    const lowered = value.toLowerCase();
    if (seen.has(lowered)) continue;
    seen.add(lowered);
    result.push(value);
  }
  return result;
}

function normalizeEntry(entry: TeamCatalogEntry): TeamCatalogEntry {
  const runtimeAgent = String(entry.runtime_agent || '').trim();
  const visibleAgent = String(entry.visible_agent_name || runtimeAgent).trim() || runtimeAgent;
  const hiddenAgentNames = normalizeNames(
    entry.hidden_agent_names,
    visibleAgent !== runtimeAgent ? [runtimeAgent] : [],
  );
  const executionAgentNames = normalizeNames(entry.execution_agent_names, [runtimeAgent]);
  const bootstrapAgentNames = normalizeNames(entry.bootstrap_agent_names, [visibleAgent, runtimeAgent]);
  const teamModeAgentNames = normalizeNames(entry.team_mode_agent_names, bootstrapAgentNames);
  const workflowModeAgentNames = normalizeNames(entry.workflow_mode_agent_names, teamModeAgentNames);
  const forcedSchedulerAgentNames = normalizeNames(
    entry.forced_scheduler_agent_names,
    workflowModeAgentNames,
  );
  const residentWorkerNames = normalizeNames(entry.resident_worker_names);
  const normalizedWorkers = (entry.workers || [])
    .map((worker) => ({
      ...worker,
      name: String(worker?.name || '').trim().toLowerCase(),
      agent_name: String(worker?.agent_name || '').trim(),
      role: String(worker?.role || worker?.name || '').trim(),
      enabled: worker?.enabled !== false,
      visible: worker?.visible !== false,
      resident: worker?.resident === true,
      permission_preset: String(worker?.permission_preset || 'developer').trim() || 'developer',
      deletable: worker?.deletable === true,
      peer_whitelist: Array.isArray(worker?.peer_whitelist) ? worker.peer_whitelist : [],
      skill_tags: Array.isArray(worker?.skill_tags) ? worker.skill_tags : [],
    }))
    .filter((worker) => worker.name);
  const workerNames = normalizeNames(
    entry.worker_names,
    normalizedWorkers
      .filter((worker) => worker.enabled !== false && worker.visible !== false)
      .map((worker) => worker.name),
    residentWorkerNames,
  );
  const sessionPrefixes = normalizeNames(entry.session_prefixes);

  return {
    ...entry,
    runtime_agent: runtimeAgent,
    visible_agent_name: visibleAgent,
    hidden_agent_names: hiddenAgentNames,
    execution_agent_names: executionAgentNames,
    bootstrap_agent_names: bootstrapAgentNames,
    team_mode_agent_names: teamModeAgentNames,
    workflow_mode_agent_names: workflowModeAgentNames,
    forced_scheduler_agent_names: forcedSchedulerAgentNames,
    worker_names: workerNames,
    resident_worker_names: normalizeNames(
      residentWorkerNames,
      normalizedWorkers
        .filter((worker) => worker.enabled !== false && worker.visible !== false && worker.resident)
        .map((worker) => worker.name),
    ),
    session_prefixes: sessionPrefixes,
    disabled_worker_names: normalizeNames(entry.disabled_worker_names),
    workers: normalizedWorkers,
  };
}

export function hydrateTeamCatalog(entries?: TeamCatalogEntry[]) {
  setCatalogEntries(Array.isArray(entries) ? entries.filter(e => e.available !== false).map(normalizeEntry) : []);
}

export function getTeamCatalogEntries(): TeamCatalogEntry[] {
  return catalogEntries().map(normalizeEntry);
}

export function getTeamCatalogEntryByAgentName(agentName?: string | null): TeamCatalogEntry | undefined {
  const raw = String(agentName || '').trim().toLowerCase();
  if (!raw) return undefined;
  return catalogEntries().find((entry) => {
    const names = normalizeNames([
      entry.runtime_agent,
      entry.visible_agent_name,
      ...(entry.hidden_agent_names || []),
      ...(entry.execution_agent_names || []),
      ...(entry.bootstrap_agent_names || []),
      ...(entry.team_mode_agent_names || []),
      ...(entry.workflow_mode_agent_names || []),
      ...(entry.forced_scheduler_agent_names || []),
    ]);
    return names.some((name) => name.toLowerCase() === raw);
  });
}

export function toVisibleTeamAgentName(agentName?: string | null): string {
  const raw = String(agentName || '').trim();
  if (!raw) return '';
  return getTeamCatalogEntryByAgentName(raw)?.visible_agent_name || raw;
}

export function resolveExecutionAgentName(
  selectedAgentName?: string | null,
  currentAgentName?: string | null,
): string {
  const selected = String(selectedAgentName || '').trim();
  const current = String(currentAgentName || '').trim();
  if (!selected) return '';
  const entry = catalogEntries().find((item) => item.visible_agent_name === selected);
  if (!entry) return selected;
  if ((entry.execution_agent_names || []).some((name) => name === current)) {
    return current;
  }
  return selected;
}

export function isFrontendHiddenAgent(agentName?: string | null): boolean {
  const raw = String(agentName || '').trim().toLowerCase();
  if (!raw) return false;
  return catalogEntries().some((entry) =>
    (entry.hidden_agent_names || []).some((name) => name.toLowerCase() === raw),
  );
}

export function isFixedTeamBootstrapAgent(agentName?: string | null): boolean {
  const raw = String(agentName || '').trim().toLowerCase();
  if (!raw) return false;
  return catalogEntries().some((entry) =>
    (entry.bootstrap_agent_names || []).some((name) => name.toLowerCase() === raw),
  );
}

export function isFixedTeamAgent(agentName?: string | null): boolean {
  return Boolean(getTeamCatalogEntryByAgentName(agentName));
}

export function isTeamModeAgent(agentName?: string | null): boolean {
  const raw = String(agentName || '').trim().toLowerCase();
  if (!raw) return false;
  if (MANAGER_AGENT_NAMES.has(raw)) return true;
  return catalogEntries().some((entry) =>
    (entry.team_mode_agent_names || []).some((name) => name.toLowerCase() === raw),
  );
}

export function usesFixedScheduler(agentName?: string | null): boolean {
  const raw = String(agentName || '').trim().toLowerCase();
  if (!raw) return false;
  if (MANAGER_AGENT_NAMES.has(raw)) return true;
  return catalogEntries().some((entry) =>
    (entry.forced_scheduler_agent_names || []).some((name) => name.toLowerCase() === raw),
  );
}

export function isWorkflowModeAgent(agentName?: string | null): boolean {
  const raw = String(agentName || '').trim().toLowerCase();
  if (!raw) return false;
  if (MANAGER_AGENT_NAMES.has(raw)) return true;
  return catalogEntries().some((entry) =>
    (entry.workflow_mode_agent_names || []).some((name) => name.toLowerCase() === raw),
  );
}

export function getWorkflowModeHint(
  selectedAgentName?: string | null,
  actualAgentName?: string | null,
): string {
  const selected = String(selectedAgentName || '').trim();
  const actual = String(actualAgentName || '').trim();
  const entry = getTeamCatalogEntryByAgentName(selected) || getTeamCatalogEntryByAgentName(actual);
  if (!entry) {
    return '当前模式已启用。';
  }
  if (actual && actual === entry.runtime_agent && entry.mode_hint_runtime) {
    return entry.mode_hint_runtime;
  }
  return entry.mode_hint_visible || entry.mode_hint_runtime || entry.display_name;
}
