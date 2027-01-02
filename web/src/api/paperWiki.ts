export type WikiEvidenceLink = {
  claim_id?: string;
  evidence_id: string;
  relation: 'supports' | 'contradicts' | 'context_only' | string;
  support_strength?: number;
  note?: string;
  source_hash?: string;
  verified_at?: string;
};

export type WikiExtractionField = { name: string; type?: 'text' | 'number' | 'integer' | 'boolean' | 'term'; unit?: string; required?: boolean };
export type WikiExtractionRule = {
  enabled: boolean;
  standalone: boolean;
  description: string;
  fields: Array<string | WikiExtractionField>;
  relations?: Array<{ predicate: string; target_type: string }>;
};
export type WikiEntityType = { type_id: string; display_name: string; status: string; page_count?: number; delete_token?: string; schema: { requested_by?: string; reviewed_by?: string; review_reason?: string; extraction?: WikiExtractionRule } };
export type WikiNoteDraft = { content: string; base_revision: number; revision: number; updated_at: string };
export type WikiLinkChoice = { start: number; label: string; page_id: string };
export type WikiLinkTarget = Pick<WikiPage, 'page_id' | 'title' | 'page_type'>;
export type WikiLinkMention = Omit<WikiLinkChoice, 'page_id'> & { excerpt: string; targets: WikiLinkTarget[] };
export type WikiLinkOptions = {
  revision?: number;
  proposal_hash?: string;
  mentions: WikiLinkMention[];
};
export const getWikiLinkOptions = (path: string, workspaceId: string, query: string) =>
  requestJson<WikiLinkOptions>(`/api/paper-wiki/${path}/entity-links?${workspaceQuery(workspaceId)}&q=${encodeURIComponent(query)}`);
export const getProposalLinkOptions = (proposalId: string, operation: number, workspaceId: string, query: string) =>
  requestJson<WikiLinkOptions>(`/api/paper-wiki/proposals/${encodeURIComponent(proposalId)}/entity-links?${workspaceQuery(workspaceId)}&operation_index=${operation}&q=${encodeURIComponent(query)}`);
export const addWikiEntityLinks = (page: WikiPage, workspaceId: string, links: WikiLinkChoice[]) =>
  requestJson<WikiPage>(`/api/paper-wiki/pages/${encodeURIComponent(page.page_id)}/entity-links`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ workspace_id: workspaceId, revision: page.revision, links }),
  });
export const getWikiNoteDraft = (pageId: string, workspaceId?: string) => requestJson<{ draft: WikiNoteDraft | null }>(`/api/paper-wiki/pages/${encodeURIComponent(pageId)}/note-draft?${workspaceQuery(workspaceId)}`);
export const saveWikiNoteDraft = (pageId: string, workspaceId: string, draft: Partial<WikiNoteDraft> & { expected_revision: number; delete?: boolean }) => requestJson<{ draft: WikiNoteDraft | null }>(`/api/paper-wiki/pages/${encodeURIComponent(pageId)}/note-draft`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ ...draft, workspace_id: workspaceId }) });
export const manageWikiEntityTypes = (workspaceId: string) => requestJson<{ types: WikiEntityType[] }>(`/api/paper-wiki/entity-types?${workspaceQuery(workspaceId)}&include_all=true`);
export const requestWikiEntityType = (workspaceId: string, type_id: string, display_name: string) => requestJson<{ types: WikiEntityType[] }>('/api/paper-wiki/entity-types', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ workspace_id: workspaceId, type_id, display_name }) });
export const reviewWikiEntityType = (workspaceId: string, item: WikiEntityType, status: string, reason: string) => requestJson<{ types: WikiEntityType[] }>(`/api/paper-wiki/entity-types/${encodeURIComponent(item.type_id)}/review`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ workspace_id: workspaceId, expected_status: item.status, status, reason }) });
export type WikiEntityTypeDeleteResult = {
  types?: WikiEntityType[];
  status?: 'deleted' | 'partial';
  type_id?: string;
  deleted_pages?: number;
  failed_pages?: Array<{ page_id: string; error: string }>;
  type_deleted?: boolean;
  cleanup_warnings?: string[];
  message?: string;
};
export const deleteWikiEntityType = (
  workspaceId: string, item: WikiEntityType, confirmation: string,
) => {
  const params = workspaceQuery(workspaceId);
  if (!item.delete_token) throw new Error('缺少删除确认信息，请刷新后重试');
  if (item.page_count) params.set('delete_pages', 'true');
  params.set('confirmation', confirmation);
  params.set('delete_token', item.delete_token);
  return requestJson<WikiEntityTypeDeleteResult>(
    `/api/paper-wiki/entity-types/${encodeURIComponent(item.type_id)}?${params}`,
    { method: 'DELETE' },
  );
};
export const generateWikiPageBackground = (workspaceId: string, pageId: string, confirmedRevision?: number) =>
  requestJson<{ proposal_id: string | null; existing?: boolean; background_count?: number; record_count?: number }>(
    `/api/paper-wiki/pages/${encodeURIComponent(pageId)}/background?${workspaceQuery(workspaceId)}` +
      (confirmedRevision == null ? '' : `&confirmed_revision=${confirmedRevision}`), { method: 'POST' },
  );
export const saveWikiExtractionRule = (workspaceId: string, typeId: string, rule: WikiExtractionRule) =>
  requestJson<{ types: WikiEntityType[] }>(`/api/paper-wiki/entity-types/${encodeURIComponent(typeId)}/extraction`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ workspace_id: workspaceId, rule }),
  });

export type WikiEvidenceState = 'none' | 'complete' | 'partial' | 'missing' | 'inactive' | 'changed';
export type EvidenceAnchor = {
  precision: string; page: number; page_span?: number[]; table_id?: string; issue?: string;
  row_index?: number; column_index?: number; header?: string; row?: string[]; headers?: string[];
  cell?: string; quote_match?: boolean;
};

export type WikiEvidenceResult = {
  claim?: WikiClaim;
  links?: WikiEvidenceLink[];
  evidence_ids?: string[];
  requested_evidence_ids: string[];
  missing_evidence_ids: string[];
  effective_support_status?: string;
  inactive_evidence_ids?: string[];
  changed_evidence_ids?: string[];
  evidence_state: WikiEvidenceState;
  evidence: Array<Record<string, any>>;
};

export type WikiClaim = {
  claim_id: string;
  page_id?: string;
  statement: string;
  scope?: Record<string, unknown>;
  evidence_ids: string[];
  evidence_links?: WikiEvidenceLink[];
  support_status: string;
  effective_support_status?: string;
  evidence_warnings?: string[];
  verification_issue?: string;
  source_anchors?: EvidenceAnchor[];
  compare_claim_ids?: string[];
  confidence: number;
  origin: string;
};

export type WikiReference = {
  doc_id: string;
  page_id?: string | null;
  title?: string | null;
  authors?: string[];
  journal?: string | null;
  year?: number | string | null;
  volume?: string;
  printed_pages?: string;
  doi?: string | null;
  pmid?: string | null;
  page_count?: number;
  pdf_available?: boolean;
  abstract?: string;
  abstract_page?: number;
};

export type WikiPage = {
  inline_entities?: (WikiLinkTarget & { labels: string[] })[];
  readable_link_ids?: string[];
  page_id: string;
  canonical_key?: string;
  page_type: string;
  title: string;
  slug?: string;
  summary: string;
  content: string;
  user_notes?: string;
  user_notes_revision?: number;
  duplicates?: Array<{ page_id: string; revision: number; title: string; summary: string; matches: string[] }>;
  user_notes_updated_by?: string;
  user_notes_updated_at?: string;
  status: string;
  revision: number;
  content_hash?: string;
  aliases: string[];
  source_doc_ids: string[];
  evidence_ids: string[];
  origin?: string;
  updated_by?: string;
  updated_at?: string;
  archived_at?: string | null;
  markdown_path?: string;
  claims?: WikiClaim[];
  article?: {
    references: WikiReference[];
    tables?: { doc_id: string; title?: string; page?: number; label: string; rows: string[][]; truncated: boolean; ambiguous: boolean }[];
    entities: { page_id: string; title: string; page_type: string }[];
  };
  pending_changes?: { proposal_id: string; record_count: number; background_count?: number }[];
  relations?: Array<{
    predicate: string;
    page_id: string | null;
    title: string;
    page_type: string;
    canonical_key?: string;
    aliases?: string[];
    available: boolean;
    source_doc_id: string;
  }>;
  matched_claims?: WikiClaim[];
  matched_chunks?: Array<{
    chunk_id: string;
    heading_path?: string;
    content: string;
    line_start: number;
    line_end: number;
    byte_start: number;
    byte_end: number;
    score: number;
  }>;
  history?: WikiRevision[];
};

export type WikiPageUserNotes = {
  page_id: string;
  user_notes: string;
  user_notes_revision: number;
  user_notes_updated_by: string;
  user_notes_updated_at: string;
};

export type WikiRevision = {
  revision_id: string;
  revision: number;
  parent_revision?: number;
  actor: string;
  reason: string;
  origin: string;
  created_at: string;
};

export type WikiOperation = {
  type: 'upsert_page' | 'archive_page' | 'restore_page' | string;
  page_id?: string;
  page?: Partial<WikiPage> & { claims?: WikiClaim[] };
  before?: Partial<WikiPage> & { claims?: WikiClaim[] };
  link_candidates?: WikiLinkMention[];
};

export type WikiClaimChange = {
  change_id: string;
  claim_key: string;
  kind: 'added' | 'modified' | 'removed';
  before?: WikiClaim;
  after?: WikiClaim;
};

export type WikiReviewOperation = {
  operation_index: number;
  type: string;
  page_id: string;
  title: string;
  is_new: boolean;
  page_fields_changed: boolean;
  page_field_changes: Array<{ field: string; before: unknown; after: unknown }>;
  claim_changes: WikiClaimChange[];
};

export type WikiReviewSelection = {
  operations: Array<{
    operation_index: number;
    include_operation: boolean;
    include_page_fields: boolean;
    accepted_claim_change_ids: string[];
  }>;
};

export type WikiSourceConflict = {
  id: string;
  key: string;
  title: string;
  claim: WikiClaim;
  alternatives: {id: string; title: string; claim: WikiClaim; created_at: string}[];
};

export type WikiDisposition = {
  version: string;
  ignored: string[];
  accepted: Record<string, string>;
  reasons: Record<string, string>;
  action?: string;
};

export type WikiProposal = {
  unaccepted?: {version: string; count: number; ignored: number};
  disposition?: WikiDisposition;
  hold_reasons?: Record<string, string>;
  display_title?: string;
  current_proposal_id?: string;
  source_review?: {
    kind: string;
    mode: string;
    title: string;
    path?: string;
    batch_count: number;
    conflict_count: number;
    duplicates: number;
    published: number;
    batches?: {proposal_id: string; mode: string; created_at: string}[];
    conflicts?: WikiSourceConflict[];
  };
  undone?: boolean;
  claim_count?: number;
  claim_change_count?: number;
  remaining_proposal_id?: string;
  proposal_id: string;
  status: string;
  trigger_kind: string;
  trigger_doc_ids: string[];
  base_revisions: Record<string, number>;
  operations?: WikiOperation[];
  operation_count?: number;
  validation: { valid?: boolean; errors?: string[]; warnings?: string[]; changes?: {id:string; before:string; after:string}[] };
  proposal_hash: string;
  compiler_version?: string;
  created_by?: string;
  reviewed_by?: string;
  review_comment?: string;
  created_at?: string;
  updated_at?: string;
  applied_at?: string;
  review_model?: { operations: WikiReviewOperation[]; change_count: number };
  review_selection?: WikiReviewSelection;
  applied_operations?: WikiOperation[];
  approval_hash?: string;
  parent_proposal_id?: string;
  superseded_by?: string;
};

export type WikiStats = {
  enabled: boolean;
  page_count: number;
  active_page_count: number;
  archived_page_count: number;
  claim_count: number;
  pending_proposal_count: number;
  active_job_count: number;
  page_types: Record<string, number>;
  fts_available: boolean;
  vector?: {
    enabled: boolean;
    available: boolean;
    dirty: boolean;
    min_pages: number;
    weight: number;
    state?: Record<string, any>;
  };
  features?: {
    regeneration_enabled: boolean;
    markdown_sync_enabled: boolean;
    markdown_sync_interval_seconds: number;
    vector_search_enabled: boolean;
  };
  access?: {
    mode: 'owner' | 'shared_read_only' | string;
    read_only: boolean;
    source_id?: string;
    owner_user_id?: string;
    workspace_id?: string;
  };
};

export type WikiSharedSource = {
  source_id: string;
  tenant_id: string;
  owner_user_id: string;
  workspace_id: string;
  permission: 'wiki_read' | string;
  read_only: true;
  page_ids: string[];
  page_types: string[];
  share_ids: string[];
  grant_count: number;
  owner: { user_id: string; name: string; email: string };
};

export type WikiShareMember = {
  user_id: string;
  email: string;
  name: string;
  role: string;
};

export type WikiShareCollection = {
  collection_id: string;
  tenant_id: string;
  owner_user_id: string;
  workspace_id: string;
  name: string;
  description: string;
  page_ids: string[];
  created_at: number;
  updated_at: number;
};

export type WikiShareGrant = {
  share_id: string;
  source_id: string;
  target_type: 'page' | 'entity_type' | 'collection';
  target_id: string;
  grantee_user_id: string;
  status: string;
  updated_at: number;
};

export type WikiShareContext = {
  tenant_id: string;
  owner_user_id: string;
  workspace_id: string;
  members: WikiShareMember[];
  collections: WikiShareCollection[];
  shares: WikiShareGrant[];
};

export type WikiReviewProgress = {
  phase?: 'review'|'resolve'|'publish'; published?: number; held?: number; ignored?: number; already_present?: number; pages?: number;
  total: number; reviewed: number; remaining: number; missing: number;
  batch: number; batches: number; size?: number; retry?: boolean; cursor?: number;
};

export type WikiJob = {
  job_id: string;
  job_type: string;
  status: 'queued' | 'running' | 'completed' | 'failed' | string;
  progress: number;
  message: string;
  payload: Record<string, unknown>;
  result: Record<string, unknown> & {live?: WikiReviewProgress; cursor?: number; remaining?: number;
    published?: number; held?: number; ignored?: number; already_present?: number; resolved_versions?: number;
    pages?: number; proposal_id?: string; remaining_proposal_id?: string;
    approval_hash?: string; undone?: boolean; unchanged?: boolean; stopped?: boolean; failed_groups?: number};
  created_at: string;
  updated_at: string;
};

const workspaceQuery = (workspaceId?: string) => {
  const params = new URLSearchParams();
  if (String(workspaceId || '').trim()) params.set('workspace_id', String(workspaceId).trim());
  return params;
};

const wikiReadQuery = (workspaceId?: string, sourceId?: string) => {
  const params = workspaceQuery(workspaceId);
  if (String(sourceId || '').trim()) params.set('source_id', String(sourceId).trim());
  return params;
};

async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, init);
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(String(payload.detail || payload.message || `请求失败 (${response.status})`));
  }
  return payload as T;
}

export type WikiMeasurement = {
  metric: string;
  value: number;
  unit: string;
};

export type WikiMeasurementScope = {
  schema?: string;
  page?: number;
  row_object?: string;
  table_id?: string;
  source_doc_id: string;
  assay: Record<string, unknown>;
  measurement: Record<string, unknown>;
  construct: Record<string, unknown>;
  entity?: { canonical_key?: string; title?: string; kind?: string };
  metrics: WikiMeasurement[];
  provenance: { page: number; locator: string; quote?: string }[];
};

export const importExtraction = (workspaceId: string, extraction: File, pdf: File) => {
  const body = new FormData();
  body.set('workspace_id', workspaceId);
  body.set('extraction', extraction);
  body.set('pdf', pdf);
  return requestJson<Pick<WikiProposal, 'proposal_id' | 'status'> & { measurements: number }>('/api/paper-wiki/extractions/import', { method: 'POST', body });
};

export const listWikiMeasurements = (pageId: string, workspaceId: string, sourceId: string) =>
  requestJson<{ measurements: (WikiClaim & { scope: WikiMeasurementScope })[] }>(
    `/api/paper-wiki/pages/${encodeURIComponent(pageId)}/measurements?${wikiReadQuery(workspaceId, sourceId)}`,
  );

export const exportWikiMeasurements = async (pageId: string, workspaceId: string, sourceId: string, claimIds: string[]) => {
  const body = new FormData();
  body.set('workspace_id', workspaceId);
  body.set('source_id', sourceId);
  claimIds.forEach(id => body.append('claim_ids', id));
  const response = await fetch(`/api/paper-wiki/pages/${encodeURIComponent(pageId)}/measurements/export`, { method: 'POST', body });
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(error.detail || `导出失败 (${response.status})`);
  }
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement('a');
  link.href = url;
  link.download = 'measurements.xlsx';
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
};

export const getWikiStats = (workspaceId?: string, sourceId?: string) =>
  requestJson<WikiStats>(`/api/paper-wiki/stats?${wikiReadQuery(workspaceId, sourceId)}`);

export const listWikiEntityTypes = (workspaceId?: string, sourceId?: string) =>
  requestJson<{ count: number; types: Array<{ type_id: string; display_name: string }> }>(
    `/api/paper-wiki/entity-types?${wikiReadQuery(workspaceId, sourceId)}`,
  );

export async function listWikiPages(options: {
  workspaceId?: string;
  pageType?: string;
  status?: string;
  includeArchived?: boolean;
  limit?: number;
  offset?: number;
  sourceId?: string;
} = {}) {
  const params = wikiReadQuery(options.workspaceId, options.sourceId);
  if (options.pageType) params.set('page_type', options.pageType);
  if (options.status) params.set('status', options.status);
  if (options.includeArchived) params.set('include_archived', 'true');
  params.set('limit', String(options.limit || 100));
  params.set('offset', String(options.offset || 0));
  return requestJson<{ total: number; pages: WikiPage[] }>(`/api/paper-wiki/pages?${params}`);
}

export async function searchWikiPages(query: string, workspaceId?: string, includeArchived = false, sourceId?: string, status = '', pageType = '') {
  const params = wikiReadQuery(workspaceId, sourceId);
  params.set('q', query);
  params.set('limit', '50');
  if (pageType) params.set('page_type', pageType);
  if (status) params.set('status', status);
  if (includeArchived) params.set('include_archived', 'true');
  return requestJson<{
    query: string;
    total: number;
    hits: WikiPage[];
    search_mode?: 'hybrid' | 'fts' | 'recent' | string;
    vector?: Record<string, any>;
  }>(`/api/paper-wiki/search?${params}`);
}

export async function getWikiPage(pageId: string, workspaceId?: string, includeHistory = true, sourceId?: string) {
  const params = wikiReadQuery(workspaceId, sourceId);
  if (includeHistory) params.set('include_history', 'true');
  return requestJson<WikiPage>(`/api/paper-wiki/pages/${encodeURIComponent(pageId)}?${params}`);
}

export async function updateWikiPageUserNotes(
  page: WikiPage,
  userNotes: string,
  workspaceId?: string,
) {
  return requestJson<WikiPageUserNotes>(`/api/paper-wiki/pages/${encodeURIComponent(page.page_id)}/user-notes`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      user_notes: userNotes,
      expected_notes_revision: page.user_notes_revision || 0,
      workspace_id: workspaceId || '',
    }),
  });
}

async function pageAction(
  page: WikiPage,
  action: 'archive' | 'restore',
  workspaceId?: string,
) {
  return requestJson<WikiPage>(
    `/api/paper-wiki/pages/${encodeURIComponent(page.page_id)}/${action}`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ expected_revision: page.revision, workspace_id: workspaceId || '' }),
    },
  );
}

export const archiveWikiPage = (page: WikiPage, workspaceId?: string) =>
  pageAction(page, 'archive', workspaceId);
export const restoreWikiPage = (page: WikiPage, workspaceId?: string) =>
  pageAction(page, 'restore', workspaceId);

export type WikiPagePurgeResult = {
  status: 'purged' | string;
  page_id: string;
  deleted: {
    claims?: number;
    evidence_links?: number;
    user_notes?: number;
    revisions?: number;
    dependencies?: number;
    redacted_proposals?: number;
  };
  removed_file_groups?: number;
  cleanup_warnings?: string[];
  source_records_preserved?: boolean;
  share_cleanup?: {
    revoked_direct_shares?: number;
    revoked_collection_shares?: number;
    updated_collections?: number;
    deleted_empty_collections?: number;
  };
  vector_job_id?: string;
};

export async function purgeWikiPage(
  page: WikiPage,
  confirmation: string,
  workspaceId?: string,
) {
  return requestJson<WikiPagePurgeResult>(
    `/api/paper-wiki/pages/${encodeURIComponent(page.page_id)}`,
    {
      method: 'DELETE',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        expected_revision: page.revision,
        confirmation,
        workspace_id: workspaceId || '',
      }),
    },
  );
}

export async function rollbackWikiPage(pageId: string, revision: number, workspaceId?: string) {
  return requestJson<WikiPage>(`/api/paper-wiki/pages/${encodeURIComponent(pageId)}/rollback`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ revision, workspace_id: workspaceId || '' }),
  });
}

export async function getClaimEvidence(claimId: string, workspaceId?: string, sourceId?: string) {
  const params = wikiReadQuery(workspaceId, sourceId);
  return requestJson<WikiEvidenceResult & { claim: WikiClaim; links: WikiEvidenceLink[] }>(
    `/api/paper-wiki/claims/${encodeURIComponent(claimId)}/evidence?${params}`,
  );
}

export function repairClaimEvidence(claimId: string, workspaceId: string) {
  return requestJson<WikiEvidenceResult & { claim: WikiClaim; links: WikiEvidenceLink[] }>(
    `/api/paper-wiki/claims/${encodeURIComponent(claimId)}/repair-evidence`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ workspace_id: workspaceId }),
    },
  );
}

export async function getWikiEvidence(evidenceIds: string[], workspaceId?: string, sourceId?: string, claim?: WikiClaim) {
  // Merge the IDs actually authorized by the server, not the original input.
  const ids = [...new Set(evidenceIds)];
  const result: WikiEvidenceResult & { evidence_ids: string[] } = {
    evidence_ids: [], requested_evidence_ids: [], missing_evidence_ids: [], inactive_evidence_ids: [],
    evidence: [], evidence_state:'none',
  };
  const metrics = claim?.scope?.metrics;
  const preview = !sourceId && claim ? {
    quote: claim.scope?.source_quote || (claim.origin === 'paper_library' && !claim.scope?.source_fact_id
      ? claim.statement : undefined),
    metric: Array.isArray(metrics) && metrics.length === 1 ? metrics[0] : undefined,
  } : undefined;
  for (let i=0; i<ids.length; i+=500) {
    const part = await requestJson<WikiEvidenceResult>('/api/paper-wiki/evidence', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ evidence_ids: ids.slice(i,i+500), workspace_id: workspaceId || '', source_id: sourceId || '', preview }),
    });
    result.requested_evidence_ids.push(...(part.requested_evidence_ids || part.evidence_ids || []));
    result.missing_evidence_ids.push(...part.missing_evidence_ids);
    result.inactive_evidence_ids!.push(...(part.inactive_evidence_ids || []));
    result.evidence.push(...part.evidence);
  }
  result.evidence_ids = result.requested_evidence_ids;
  result.evidence_state = !result.evidence_ids.length ? 'none'
    : result.missing_evidence_ids.length ? (result.evidence.length ? 'partial' : 'missing')
    : result.inactive_evidence_ids?.length ? 'inactive' : 'complete';
  return result;
}

export type WikiSourceRow = {
  locator: string;
  text: string;
  sheet?: string;
  line_start?: number;
  line_end?: number;
  headers?: string[];
};

export type WikiSourceUpload = {
  path: string;
  title: string;
  sha256: string;
  size: number;
  suffix: string;
  indexed_rows: number;
  preview: {
    kind: string;
    sheets: string[];
    rows: WikiSourceRow[];
    truncated: boolean;
    limit: number;
  };
};

export type WikiSourceInference = {
  matched: boolean;
  row: (WikiSourceRow & { path: string; source_id: string; title: string }) | null;
};

export async function inferWikiSourceRow(workspaceId: string, statement: string, sourceId = '') {
  return requestJson<WikiSourceInference>('/api/paper-wiki/sources/infer', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ workspace_id: workspaceId, source_id: sourceId, statement }),
  });
}

export async function suggestWikiSourceClaim(
  workspaceId: string,
  payload: {
    page_id?: string;
    path: string;
    locator: string;
    quote: string;
    title?: string;
    headers?: string[];
    existing?: string;
  },
) {
  return requestJson<{ statement: string; fallback: boolean }>(
    '/api/paper-wiki/sources/suggest',
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ workspace_id: workspaceId, ...payload }),
    },
  );
}

export async function uploadWikiSourceFile(workspaceId: string, file: File) {
  const body = new FormData();
  body.append('file', file);
  body.append('workspace_id', workspaceId);
  return requestJson<WikiSourceUpload>('/api/paper-wiki/sources/files', {
    method: 'POST',
    body,
  });
}

export async function searchWikiSourceRows(
  workspaceId: string, sourceId: string, query: string,
) {
  const params = new URLSearchParams({ q: query, source_id: sourceId, workspace_id: workspaceId });
  return requestJson<{ count: number; rows: WikiSourceRow[] }>(
    `/api/paper-wiki/sources/search?${params}`,
  );
}

export async function stageWikiSourceFile(
  workspaceId: string,
  payload: {
    page_id: string;
    revision: number;
    statement: string;
    path: string;
    locator: string;
    quote: string;
    title?: string;
    section?: string;
    confidence?: number;
    review_only?: boolean;
  },
) {
  return requestJson<{
    proposal_id: string; status: string; statement: string; page_title?: string; reason?: string;
  }>(
    '/api/paper-wiki/sources/stage',
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ workspace_id: workspaceId, ...payload }),
    },
  );
}

export type WikiStorageStats = {
  file_evidence_count: number;
  auto_captured_count: number;
  unreferenced_auto_count: number;
  file_bytes: number;
  evidence_bytes: number;
  quota_bytes: number;
  ttl_days: number;
  files?: Array<{
    path: string;
    title: string;
    bytes: number;
    evidence_count: number;
    unreferenced_count: number;
  }>;
};

export async function getWikiStorage(workspaceId?: string, sourceId?: string) {
  const params = wikiReadQuery(workspaceId, sourceId);
  return requestJson<WikiStorageStats>(`/api/paper-wiki/storage?${params}`);
}

export async function cleanupWikiStorage(
  workspaceId: string,
  options?: { ttlDays?: number; quotaBytes?: number },
) {
  return requestJson<{
    deleted_evidence: number;
    deleted_files: number;
    freed_bytes: number;
    storage: WikiStorageStats;
  }>('/api/paper-wiki/storage/cleanup', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      workspace_id: workspaceId,
      ttl_days: options?.ttlDays || 30,
      quota_bytes: options?.quotaBytes || 2 * 1024 * 1024 * 1024,
    }),
  });
}

export type WikiAutoUpdate = {
  event_id: string;
  page_id: string;
  proposal_id?: string;
  page_title: string;
  statement: string;
  source_title: string;
  source_locator: string;
  created_at: string;
  can_undo: boolean;
};

export async function listWikiAutoUpdates(workspaceId?: string, sourceId?: string) {
  const params = wikiReadQuery(workspaceId, sourceId);
  return requestJson<{ count: number; updates: WikiAutoUpdate[] }>(`/api/paper-wiki/auto-updates?${params}`);
}

export async function undoWikiAutoUpdate(eventId: string, workspaceId?: string, sourceId?: string) {
  return requestJson<WikiPage>(`/api/paper-wiki/auto-updates/${encodeURIComponent(eventId)}/undo`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ workspace_id: workspaceId || '', source_id: sourceId || '' }),
  });
}

export async function listWikiProposals(workspaceId?: string, status = '', sourceId?: string, offset = 0) {
  const params = wikiReadQuery(workspaceId, sourceId);
  if (status) params.set('status', status);
  params.set('limit', '100');
  if(offset) params.set('offset',String(offset));
  return requestJson<{ count: number; proposals: WikiProposal[]; has_more?:boolean; review_mode?:ReviewPolicy['mode'] }>(`/api/paper-wiki/proposals?${params}`);
}

export async function getWikiProposal(proposalId: string, workspaceId?: string, sourceId?: string) {
  const params = wikiReadQuery(workspaceId, sourceId);
  return requestJson<WikiProposal>(
    `/api/paper-wiki/proposals/${encodeURIComponent(proposalId)}?${params}`,
  );
}

export type ReviewPolicy = {mode:'manual'|'assist'|'auto'; types:string[]; auto_files?:boolean};
export type IdentityIssue = {
  key: string; title: string; fingerprint: string; count: number;
  options: {canonical_key:string; page_type:string; page_id?:string; revision?:number; title:string;
    summary?:string; matches:string[]; same_name:boolean; exact_key:boolean; source_doc_ids?:string[]}[];
};
export type IdentityAdvice = {choice:string; reason:string};
export type ReviewState = {
  policy: ReviewPolicy;
  identities?: IdentityIssue[];
  processed?: {proposal_id?:string; job_id?:string; checked:number; applied:number; corrections:number; assignments:number;
    merged:number; failed:number; deferred:number; advice:Record<string, IdentityAdvice>;
    resolved:number; versions?:Record<string, IdentityAdvice>; review_job_id?:string};
  retry_count?:number;
  draft?: {hash:string; selection:WikiReviewSelection; comment:string; reason:string; query:string;
    type:string; risk:string; group?:string; entry:number; page:number; size:number; claimPage:number; claimSize:number};
  review?: {hash:string; job_id:string; cached:number; model?:string; calls?:number; seconds?:number; tokens?:number; items:Record<string,{risk:string; reason:string; source:string}>};
};
export type ReviewDelta = NonNullable<ReviewState['review']> & {offset:number;cursor:number};
export function reviewAction<T=ReviewState>(p: Pick<WikiProposal,'proposal_id'|'proposal_hash'>, workspace: string|undefined, action:string, args:Record<string,unknown>={}, signal?:AbortSignal) {
  return requestJson<T>(`/api/paper-wiki/proposals/${encodeURIComponent(p.proposal_id)}/review`, {
    method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({workspace_id:workspace || '', hash:p.proposal_hash,action,...args}), signal,
  });
}

export function controlWikiCompile(workspaceId: string | undefined, target: { cancel: string } | { job_id: string } | { proposal_id: string; hash?:string; subset?:string; operation_index?:number; change_id?:string }) {
  if ('cancel' in target) return requestJson<WikiJob>(
    `/api/paper-wiki/jobs/${encodeURIComponent(target.cancel)}/cancel?${workspaceQuery(workspaceId)}`, { method: 'POST' });
  return requestJson<WikiJob>('/api/paper-wiki/recompile', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ...target, workspace_id: workspaceId || '' }),
  });
}

export function mergeWikiEntities(target: WikiPage, source: {page_id: string; revision: number}, workspaceId?: string) {
  return requestJson<{references: number}>(`/api/paper-wiki/pages/${encodeURIComponent(target.page_id)}/merge`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ workspace_id: workspaceId, source_id: source.page_id,
      revisions: { [target.page_id]: target.revision, [source.page_id]: source.revision } }),
  });
}

export async function listWikiJobs(workspaceId?: string, status = '', signal?: AbortSignal) {
  const params = workspaceQuery(workspaceId);
  if (status) params.set('status', status);
  else params.set('include_active_reviews', 'true');
  params.set('limit', '30');
  return requestJson<{ count: number; jobs: WikiJob[] }>(`/api/paper-wiki/jobs?${params}`, {signal});
}

export async function approveWikiProposal(
  proposal: WikiProposal,
  workspaceId?: string,
  comment = '',
  selection?: WikiReviewSelection,
  entityLinks?: Record<number, WikiLinkChoice[]>,
  retainUnselected = false,
) {
  return requestJson<WikiProposal>(
    `/api/paper-wiki/proposals/${encodeURIComponent(proposal.proposal_id)}/approve`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        proposal_hash: proposal.proposal_hash,
        comment,
        selection,
        entity_links: entityLinks,
        retain_unselected: retainUnselected,
        workspace_id: workspaceId || '',
      }),
    },
  );
}

export async function regenerateWikiProposal(
  proposal: WikiProposal,
  instructions: string,
  workspaceId?: string,
) {
  return requestJson<{ status: string; job: WikiJob; proposal_id: string }>(
    `/api/paper-wiki/proposals/${encodeURIComponent(proposal.proposal_id)}/regenerate`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ instructions, workspace_id: workspaceId || '' }),
    },
  );
}

export async function reconcileWikiMarkdown(
  workspaceId?: string,
  options: { force?: boolean; dryRun?: boolean; maxPages?: number } = {},
) {
  return requestJson<{
    status: string;
    changed_count: number;
    changed_pages: Array<Record<string, any>>;
    rejected_count: number;
    rejected_pages: Array<Record<string, any>>;
    issues: Array<Record<string, any>>;
    scanned_count: number;
  }>('/api/paper-wiki/reconcile', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      workspace_id: workspaceId || '',
      force: Boolean(options.force),
      dry_run: Boolean(options.dryRun),
      max_pages: options.maxPages || 2000,
    }),
  });
}

export async function rebuildWikiVectorIndex(workspaceId?: string, force = false) {
  return requestJson<{ status: string; job: Partial<WikiJob> & { status?: string } }>('/api/paper-wiki/vector/rebuild', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ workspace_id: workspaceId || '', force }),
  });
}

export async function rejectWikiProposal(proposal: WikiProposal, reason: string, workspaceId?: string) {
  return requestJson<WikiProposal>(
    `/api/paper-wiki/proposals/${encodeURIComponent(proposal.proposal_id)}/reject`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ reason, workspace_id: workspaceId || '' }),
    },
  );
}

export async function runWikiLint(workspaceId?: string) {
  return requestJson<{ status: string; issue_count: number; issues: Array<Record<string, any>> }>(
    '/api/paper-wiki/lint',
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ workspace_id: workspaceId || '' }),
    },
  );
}

export const listWikiSharedSources = () =>
  requestJson<{ sources: WikiSharedSource[] }>('/api/paper-wiki/shared-sources');

export const getWikiShareContext = (workspaceId?: string) =>
  requestJson<WikiShareContext>(`/api/paper-wiki/share-context?${workspaceQuery(workspaceId)}`);

export async function grantWikiShare(options: {
  workspaceId?: string;
  targetType: WikiShareGrant['target_type'];
  targetId: string;
  expectedRevision?: number;
  granteeUserIds: string[];
}) {
  return requestJson<{ shares: WikiShareGrant[]; count: number }>('/api/paper-wiki/shares', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      workspace_id: options.workspaceId || '',
      target_type: options.targetType,
      target_id: options.targetId,
      expected_revision: options.expectedRevision,
      grantee_user_ids: options.granteeUserIds,
    }),
  });
}

export const revokeWikiShare = (shareId: string, workspaceId?: string) =>
  requestJson<{ status: string }>(
    `/api/paper-wiki/shares/${encodeURIComponent(shareId)}?${workspaceQuery(workspaceId)}`,
    { method: 'DELETE' },
  );

export async function createWikiShareCollection(options: {
  workspaceId?: string;
  name: string;
  description?: string;
  pageIds: string[];
}) {
  return requestJson<{ collection: WikiShareCollection }>('/api/paper-wiki/share-collections', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      workspace_id: options.workspaceId || '',
      name: options.name,
      description: options.description || '',
      page_ids: options.pageIds,
    }),
  });
}

export const deleteWikiShareCollection = (collectionId: string, workspaceId?: string, revision?: number) =>
  requestJson<{ status: string }>(
    `/api/paper-wiki/share-collections/${encodeURIComponent(collectionId)}?${workspaceQuery(workspaceId)}${revision === undefined ? '' : '&expected_revision=' + revision}`,
    { method: 'DELETE' },
  );


export type EvidenceItem = {
  saved?: boolean;
  evidence_id: string; title: string; excerpt: string; source_id: string; source_type: string;
  kind: string; doc_id?: string; locator: string; status: string; reference_count: number;
};
export type EvidenceInventory = {
  saved_total: number;
  items: EvidenceItem[]; total: number; counts: Record<string, number>;
  documents: {doc_id: string; title: string; stage: string; visual_errors: number}[];
  coverage?: {pages: number; expected_pages: number; tables: number; figures: number; errors: number;
    synced_chunks: number; chunks: number; synced_facts: number; facts: number; truncated: boolean; inactive: number;
    on_demand: boolean; unavailable?: boolean; reference_only?: boolean};
};
export type EvidenceRef = {title: string; page_id: string; claim_id: string; statement: string; status: string; relation: string};
export type EvidenceDetail = {
  saved: boolean; saved_at: string; changed_since_save: boolean;
  record: EvidenceItem & {content: string; citations: {page?: number; doc_id?: string}[]};
  revision: string; references: EvidenceRef[];
  history: {version: number; actor: string; at: string; old_status: string; new_status: string;
    old_source: string; new_source: string; reason: string; previous: {content: string; locator: string}}[];
};
export type EvidenceIssue = {
  measurement?:boolean;
  code: string; severity: 'info' | 'warning' | 'error'; title: string; page_id?: string;
  claim_id?: string; statement?: string; evidence_id?: string; compare_claim_ids?: string[];
  comparisons?: {claim_id: string; title: string; statement: string; doc_id: string}[];
};
export type EvidenceReport = {
  measurements?:{pending:number;overlap:number;history:number};
  counts: Record<string, number>; by_code: Record<string, number>; issues: EvidenceIssue[]; issue_count: number;
};
export type EvidenceBatch = {items: {claim_id: string; state: string; reason?: string}[]; complete: number};
export type AnswerSource = {
  side_source_id?:string;
  truncated?:boolean;
  id:string; title:string; locator:string; excerpt:string; kind:string; saved:boolean; version:string; can_cite:boolean;
};
export type AnswerPage = Pick<WikiPage,'page_id'|'page_type'|'title'|'revision'> & {type_label?:string};
type EvidenceActions = {
  'answer-sources': {items:AnswerSource[]; total:number; unavailable:number};
  'answer-pages': {items:AnswerPage[]; more:boolean};
  'save-sources': string[];
  'propose-answer': {proposal_id:string; status:string; statement:string};
  saved: string[]; bookmark: {evidence_id:string; saved:boolean};
  capture: {evidence_id:string; saved:boolean};
  list: EvidenceInventory; detail: EvidenceDetail; check: EvidenceReport;
  status: EvidenceDetail; repair: EvidenceBatch; sync: WikiJob;
};
export const evidenceCenter = <K extends keyof EvidenceActions>(workspace: string, action: K,
    params: Record<string, unknown> = {}, signal?: AbortSignal) =>
  requestJson<EvidenceActions[K]>('/api/paper-wiki/evidence-center/' + action, {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({...params, workspace_id: workspace}), signal,
  });
export const evidenceJob = (workspace: string, id: string, signal: AbortSignal) =>
  requestJson<WikiJob>('/api/paper-wiki/jobs/' + encodeURIComponent(id) + '?' + workspaceQuery(workspace), {signal});


export type VerifyFields = Record<'metric'|'value'|'error'|'unit'|'condition'|'quote',string>;
export type VerifyChoice = {title:string; page_type:string; type_label?:string; target:{page_id:string; revision:number}};
export type VerifyRow = {
  id:string; version:string; page_id:string; title:string; doc_id:string; statement:string;
  label:string; entity_type:string; group:string; evidence_id:string; fields:VerifyFields;
  pending:boolean; issue:string; must_edit?:boolean; blocked:string; choice?:VerifyChoice; legacy:boolean; direct:boolean; anchor:EvidenceAnchor;
};
export type VerifySuggestion = {
  named_in_sources?:boolean;
  context?:Array<{page?:number;caption?:string;notes?:string;headers?:string[];nearby?:string}>;
  reason:string; option?:VerifyChoice; calls:number; cached?:boolean; tokens?:number;
  corrections?:Record<string,VerifyFields>;
};
export type VerifyScan = {items:VerifyRow[]; checked:number; cursor:string;
  options:Record<string,VerifyChoice[]>; policy:ReviewPolicy & {version?:string}};
export type VerifyBatch = {proposal_id:string; approval_hash:string; page_ids:string[]; count:number};
type VerifyActions = {scan:VerifyScan; suggest:VerifySuggestion; apply:VerifyBatch};
export const verifyWiki = <K extends keyof VerifyActions>(workspace:string, action:K,
    params:Record<string,unknown>, signal?:AbortSignal) =>
  requestJson<VerifyActions[K]>('/api/paper-wiki/verification/'+action, {
    method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({...params,workspace_id:workspace}),signal,
  });
export const undoVerification = (workspace:string, batch:VerifyBatch) =>
  requestJson('/api/paper-wiki/proposals/'+encodeURIComponent(batch.proposal_id)+'/review', {
    method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'undo',workspace_id:workspace,approval_hash:batch.approval_hash}),
  });
