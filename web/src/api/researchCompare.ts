export type ComparisonColumn = {key: string; label: string; kind: 'text' | 'number' | 'boolean'; unit: string};
export type Cell = number | string | boolean | null;
export type Candidate = {
  candidate_id: string; label: string; fields: Record<string, Cell>;
  details: Array<{label: string; text: string; source_refs: string[]}>;
  sources: string[];
};
export type Comparison = {
  title: string; note: string; max_selection: number; actions: Record<string, string>;
  columns: ComparisonColumn[]; sort: { key: string; order: 'asc' | 'desc' } | null;
  run_id: string; result_digest: string; candidates: Candidate[]; display_style: 'clay' | 'manual';
  selection_status: 'current' | 'stale';
  selection: { items: Array<{ item_id: string }>; inputs: { reason?: string }; result_digest: string } | null;
  decision_state: { enabled: boolean; status?: 'current' | 'stale'; record: DecisionRecord | null; projects: Array<{ research_id: string; title: string }> };
};
export type CandidateDecision = { candidate_id: string; state: string; reason: string };
export type DecisionRecord = { experience_id: string; revision: number; result_digest: string; decisions: CandidateDecision[]; research_id: string; occurred_at: string };
export type DecisionHistory = { records: DecisionRecord[]; next_before_revision: number };
export type Evidence = { status: string; message?: string; reference: string;
  claim?: { statement: string; sources?: unknown[] }; scope?: string };

export function displayCell(cell: Cell | undefined): string {
  if (cell === null || cell === undefined || cell === '') return '未知';
  return typeof cell === 'boolean' ? (cell ? '是' : '否') : String(cell);
}

export function visibleRows(data: Pick<Comparison, 'candidates'|'sort'> | undefined,
                            query: string, withSources: boolean, sortKey: string, descending: boolean) {
  const needle = query.trim().toLowerCase();
  const rows = (data?.candidates || []).filter(c =>
    (!withSources || c.sources.length > 0) &&
    [c.label, c.candidate_id, ...Object.values(c.fields)].some(v => String(v ?? '').toLowerCase().includes(needle)));
  const key = sortKey || data?.sort?.key;
  const desc = sortKey ? descending : data?.sort?.order === 'desc';
  if (!key) return rows;
  return rows.sort((a,b) => {
    const left = a.fields[key], right = b.fields[key];
    if (left == null || right == null) return Number(left == null) - Number(right == null);
    const order = typeof left === 'number' && typeof right === 'number' ? left - right
      : String(left).localeCompare(String(right), undefined, {numeric: true});
    return desc ? -order : order;
  });
}

export async function comparisonRequest<T>(runId: string, sessionId: string, digest: string, suffix = '', body?: unknown, extra: Record<string, string> = {}): Promise<T> {
  const query = new URLSearchParams({ session_id: sessionId, result_digest: digest, ...extra });
  const response = await fetch(`/api/intelligent-ui/v1/comparisons/${encodeURIComponent(runId)}${suffix}?${query}`, {
    method: body ? 'POST' : 'GET', credentials: 'same-origin',
    headers: { Accept: 'application/json', ...(body ? { 'Content-Type': 'application/json' } : {}) },
    ...(body ? { body: JSON.stringify(body) } : {}),
  });
  const value = await response.json();
  if (!response.ok) throw new Error(value.detail === 'result_changed_reload_required'
    ? '研究结果已改变。请让 Agent 重新打开比较台并重新选择。'
    : value.detail === 'research_decision_changed_reload_required' ? '研究决策已被其他页面更新。请重新读取，再核对并保存；本次修改尚未保存。'
    : value.detail === 'research_project_unavailable' ? '关联课题不可用或已归档，请重新读取并选择。'
    : '无法读取或保存研究结果，请重新打开后再试。');
  return value as T;
}
