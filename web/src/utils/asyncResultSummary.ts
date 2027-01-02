import type { Message } from '../stores/session';
import type { DataTableContentBlock } from './contentBlocks';

// Keep the canonical request (and its task ID) in the original conversation.
// Only humanize a matching receipt when presenting it to the user.
export function continuationLabel(text: string, tasks?: readonly {identifier: string}[]) {
  const command = text.match(/^继续异步任务 ([A-Za-z0-9_-]+)。$/);
  return command && tasks?.some(task => task.identifier === command[1])
    ? '继续分析这次任务的结果' : text;
}

// Completion cards and final replies may arrive in either order, interleaved with
// other tasks. Only the explicit async result identity establishes provenance.
export function asyncFinalForIssue(messages: Message[], identifier: string): string {
  if (!identifier) return '';
  for (let i=messages.length-1; i>=0; i--) {
    const message = messages[i];
    if (message.role !== 'assistant' || !message.content?.trim()) continue;
    const owner = message.metadata?.async_completion_identifier;
    if (owner ? owner === identifier && message.presentation === 'async_final'
              : message.id === 'msg-async-final-' + identifier) return message.content.trim();
  }
  return '';
}

export type AsyncResultSummaryView = {
  text: string;
  raw: string;
  structured: boolean;
  chatText?: string;
  metrics?: string;
  validated?: boolean;
  technicalDetails?: string;
  reportedOutputPath?: string;
};

type JsonRecord = Record<string, any>;

// Only opaque registration IDs, not human-readable plugin or software names.
export const hideTargetId = (text: string) => text.replace(/\bplugin-[0-9a-f]{32}\b(?:\.[\w-]+)?/gi, '计算工具');

const completionHeader = /^\[Symphony:[\w-]+\]\r?\n[^\n]+异步任务已完成。\r?\n任务编号: [^\n]+\n任务状态: [^\n]+\n/;

export function hasRemoteCatalogOnly(message: string): boolean {
  const header = message.match(completionHeader);
  return !!header && /^远端产物清单已登记：[^\n]*；文件内容未自动下载。/.test(message.slice(header[0].length));
}

export function returnedFilePreview(message: string): string[] {
  // Read the host-generated header, never a line embedded in the remote result text.
  const header = message.match(completionHeader);
  const line = header && message.slice(header[0].length).match(/^已回传的工作区文件: ([^\n]+)/);
  if (!line) return [];
  try {
    const paths: unknown = JSON.parse(line[1]);
    return Array.isArray(paths) ? paths.filter((p): p is string => typeof p === 'string'
      && p.startsWith('artifacts/jobs/') && !/[\\\x00-\x1f]/.test(p)
      && p.split('/').every(part => part && part !== '.' && part !== '..')).slice(0, 5) : [];
  } catch { return []; }
}

const asRecord = (value: unknown): JsonRecord | null => (
  value && typeof value === 'object' && !Array.isArray(value)
    ? value as JsonRecord
    : null
);

export const parseAsyncResultSummary = (value?: string): JsonRecord | null => {
  const raw = String(value || '').trim();
  if (!raw) return null;
  try {
    return asRecord(JSON.parse(raw));
  } catch {
    const start = raw.indexOf('{');
    const end = raw.lastIndexOf('}');
    if (start < 0 || end <= start) return null;
    try {
      return asRecord(JSON.parse(raw.slice(start, end + 1)));
    } catch {
      return null;
    }
  }
};

// Only complete JSON receipts count for statuses. Never lift a JSON
// fragment out of prose or treat a success phrase as verification.
const exactRecord = (raw: string): JsonRecord | null => {
  try { return asRecord(JSON.parse(raw)); } catch { return null; }
};

const nestedRecord = (value: unknown): JsonRecord | null => {
  const record = asRecord(value);
  if (record) return record;
  if (typeof value === 'string') return exactRecord(value);
  return null;
};

// The tracker preview is deliberately capped. Keep it out of the detail
// parser and use only a matching, finalized, local broker receipt.
export function localJobJson(workspace?: import('../api/jobs').JobWorkspace): string {
  const ref = workspace?.job_ref;
  if (ref?.broker !== 'tcode-local' || !workspace?.job_id || workspace.job_id !== ref.job_id
      || workspace.lifecycle_status !== 'completed' || !workspace.result_summary) return '';
  try {
    const envelope = asRecord(JSON.parse(workspace.result_summary));
    if (!envelope || envelope.isError) return '';
    const receipt = asRecord(envelope.structuredContent) || envelope;
    if (receipt.job_id !== workspace.job_id || receipt.status !== 'completed' || receipt.validated !== true
        || receipt.result_type !== 'generic' || receipt.output_bundle || !asRecord(receipt.target_result)) return '';
    return JSON.stringify(receipt.target_result, null, 2);
  } catch {
    return '';
  }
}

const firstRecord = (...values: unknown[]) => {
  for (const value of values) {
    const record = nestedRecord(value);
    if (record) return record;
  }
  return null;
};

// MCP may wrap a JSON result in text content, including the collected target result.
const unwrapResult = (value: JsonRecord): JsonRecord => {
  let current = value;
  for (let depth = 0; depth < 5; depth++) {
    const block = Array.isArray(current.content)
      ? current.content.find((item: any) => item?.type === 'text' && nestedRecord(item.text))
      : undefined;
    const next = block ? nestedRecord(block.text) : null;
    if (!next) break;
    // The envelope owns validation and errors, even if a text block disagrees.
    current = { ...next, ...current, content: next.content };
  }
  return current;
};

const formatBytes = (value: unknown) => {
  const bytes = Number(value || 0);
  if (!Number.isFinite(bytes) || bytes <= 0) return '';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
  return `${(bytes / 1024 / 1024 / 1024).toFixed(1)} GB`;
};

const statusLabel = (value: unknown) => {
  const status = String(value || '').trim().toLowerCase();
  return ({
    completed: '已完成',
    done: '已完成',
    failed: '失败',
    error: '失败',
    cancelled: '已取消',
    canceled: '已取消',
    running: '运行中',
    queued: '排队中',
  } as Record<string, string>)[status] || String(value || '').trim();
};

const compactText = (value: string, limit = 600) => {
  const text = String(value || '').trim();
  return text.length > limit ? `${text.slice(0, limit)}…` : text;
};

const labels = {sum: '合计', count: '数量', mean: '平均值', min: '最小值', max: '最大值', total: '总计'};
const displayableNumber = (value: unknown) =>
  Number.isFinite(value) && (!Number.isInteger(value) || Number.isSafeInteger(value));

// A clipped preview must never look like a complete measurement table.
// Keep the original JSON available for units, settings and source precision.
export function asyncMeasurementTable(text: string, id: string): DataTableContentBlock | undefined {
  if (!text.startsWith('{') || text.length > 4096 || new TextEncoder().encode(text).length > 4096) return;
  let rows: unknown;
  try { rows = asRecord(JSON.parse(text))?.rows; } catch { return; }
  if (!Array.isArray(rows) || !rows.length || rows.length > 100) return;
  const keys = Object.keys(asRecord(rows[0]) || {});
  if (!keys.length || keys.length > 16 || keys.some(key => !key.trim() || key.length > 64)) return;
  for (const item of rows) {
    const row = asRecord(item);
    if (!row || Object.keys(row).length !== keys.length || !keys.every(key =>
      Object.prototype.hasOwnProperty.call(row, key) && displayableNumber(row[key]))) return;
  }
  return {
    type: 'data_table', schema: 'tcode.table.v1', id, title: '计算结果',
    columns: keys.map(key => ({ key, title: key, type: 'number' })),
    rows, total_rows: rows.length, primary_key: keys[0], fallback: text,
  };
}

const numericSummary = (data: JsonRecord) => Object.entries(labels).flatMap(([key, label]) =>
  displayableNumber(data[key]) ? [label + ' ' + data[key]] : []
).slice(0, 4).join(' · ');

const validatedMetrics = (result: JsonRecord, target: JsonRecord) => {
  if (result.result_type !== 'generic' || result.status !== 'completed' || result.validated !== true
    || result.isError || target.isError || target.validated === false || target.result_code === false
    || (target.status && !['completed', 'done'].includes(target.status))) return '';
  return numericSummary(target);
};

export const formatAsyncResultSummary = (
  value?: string,
  fallback?: string,
): AsyncResultSummaryView => {
  const raw = String(value || fallback || '').trim();
  if (!raw) return { text: '', raw: '', structured: false };

  const source = exactRecord(raw);
  if (!source) {
    if (/^[\[{]/.test(raw)) {
      return { text: '摘要不完整，请查看任务详情。', raw, structured: false };
    }
    return { text: compactText(raw), raw, structured: false };
  }

  // Station JSON receipts are the data itself. Display a standalone, all-numeric
  // record as reported, without inferring validation or interpreting MCP fields.
  if (raw.startsWith('{') && raw.endsWith('}') && Object.keys(source).length
    && Object.entries(source).every(([key, v]) =>
      Object.prototype.hasOwnProperty.call(labels, key) && displayableNumber(v))) {
    const metrics = numericSummary(source);
    return { text: metrics, chatText: metrics, metrics, raw, structured: true };
  }

  const envelope = unwrapResult(source);
  const parsed = {...asRecord(envelope.structuredContent), ...envelope};
  const target = unwrapResult(firstRecord(parsed.target_result) || {});
  const structured = firstRecord(
    target.structuredContent,
    target.data,
    parsed.structuredContent,
    parsed.data,
  ) || {};
  const outputBundle = firstRecord(
    parsed.output_bundle,
    structured.output_bundle,
    target.output_bundle,
  ) || {};
  const manifest = firstRecord(
    parsed.output_manifest,
    structured.output_manifest,
    target.output_manifest,
  ) || {};
  const summary = firstRecord(parsed.summary) || {};

  const failed = [parsed, target, structured].some(part =>
    part.isError || part.validated === false || part.result_code === false ||
    ['failed', 'cancelled', 'canceled', 'error'].includes(part.status));
  const validated = parsed.validated === false ? false
    : !failed && parsed.validated === true ? true : undefined;
  const status = statusLabel(parsed.status || structured.status || target.status);
  const jobId = String(parsed.job_id || '').trim();
  const runId = String(parsed.run_id || structured.run_id || target.run_id || '').trim();
  const bundleId = String(outputBundle.bundle_id || '').trim();
  const totalFiles = Number(manifest.total_files || outputBundle.total_files || 0);
  const totalSize = formatBytes(manifest.total_size || outputBundle.total_size);
  const validatedCount = Number(summary.validated_count || 0);
  const rejectedCount = Number(summary.rejected_count || 0);
  const outputPath = String(parsed.output_path || structured.output_path || '').trim();

  const metrics = validated === true ? validatedMetrics(parsed, target) : '';
  const headline = [
    status ? `状态：${status}` : '',
    validated === true ? '结果校验通过' : validated === false ? '结果校验未通过' : '',
  ].filter(Boolean).join(' · ');
  const lines = [
    headline, metrics,
    jobId ? `Job：${jobId}` : '',
    runId ? `Run：${runId}` : '',
    bundleId
      ? `输出包：${bundleId}${totalFiles > 0 ? ` · ${totalFiles} 个文件` : ''}${totalSize ? ` · ${totalSize}` : ''}`
      : totalFiles > 0
        ? `输出：${totalFiles} 个文件${totalSize ? ` · ${totalSize}` : ''}`
        : '',
    (validatedCount > 0 || rejectedCount > 0)
      ? `产物校验：${validatedCount} 项通过${rejectedCount > 0 ? `，${rejectedCount} 项被拒绝` : ''}`
      : '',
    outputPath ? `输出目录：${outputPath}` : '',
  ].filter(Boolean);

  return {
    metrics, validated,
    chatText: [headline, metrics, totalFiles > 0 ? `输出：${totalFiles} 个文件${totalSize ? ` · ${totalSize}` : ''}` : '',
      lines.find(line => line.startsWith('产物校验：'))].filter(Boolean).join('\n') || '结果详情已回传。',
    technicalDetails: [jobId && `Job：${jobId}`, runId && `Run：${runId}`,
      bundleId && `输出包：${bundleId}`].filter(Boolean).join('\n'),
    reportedOutputPath: outputPath,
    text: lines.length > 0 ? lines.join('\n') : '结果详情已回传，请打开原会话查看。',
    raw,
    structured: true,
  };
};

export function chatTechnicalDetails(summary: AsyncResultSummaryView, receipt: {
  catalogOnly: boolean; outputPath: string; outputAbsPath: string;
}) {
  const reported = summary.reportedOutputPath;
  // A catalog receipt is not proof of a local download.
  const receiptPath = !receipt.catalogOnly && (receipt.outputPath || receipt.outputAbsPath);
  return [summary.technicalDetails,
    reported && `${receipt.catalogOnly ? '远端任务报告目录（未下载）' : '任务报告目录'}：${reported}`,
    receiptPath && receiptPath !== reported && `回执目录：${receiptPath}`,
  ].filter(Boolean).join('\n');
}

type CompletionNoticeEvent = {
  presentation_summary?: string | null;
  status: string;
  message?: string | null;
  target_server?: string | null;
  target_tool?: string | null;
  result_summary?: string | null;
  error_summary?: string | null;
};

// Used for search too. Reading a title must not parse an entire tool result.
export function completionHeading(event: CompletionNoticeEvent, sessionTitle?: string) {
  const software = compactText(event.target_server || '', 80);
  const task = '后台任务';
  const meaningfulTitle = sessionTitle && !/^(new chat|新对话|新会话|当前任务)$/i.test(sessionTitle.trim())
    ? compactText(sessionTitle, 100) : '';
  // The presentation summary is intentionally separate from raw tool output.
  // Never fall back to putting a JSON result or stack trace in the compact list.
  const heading = event.presentation_summary?.trimStart().split(/\r?\n/, 1)[0] || '';
  const displayName = !/^(?:[\[{`<]|Traceback\b)/i.test(heading) && compactText(heading, 96);
  const fallback = software ? `${software} ${task}` : event.target_tool || task;
  return { software, task, meaningfulTitle, rowTitle: hideTargetId(displayName || meaningfulTitle || fallback) };
}

export function completionStatus(event: CompletionNoticeEvent) {
  const failure = event.status === 'failed' && exactRecord(event.error_summary || '');
  const localWaitTimeout = event.status === 'failed' && Boolean(failure && (
    failure.failure_kind === 'local_wait_timeout'
    || (failure.status === 'timed_out' && failure.job_id && failure.process_id)
  ));
  const status = localWaitTimeout ? '本地等待超时' : event.status === 'failed' ? '失败' : event.status === 'cancelled' ? '已取消' : event.status === 'completed' ? '已完成' : '状态待确认';
  return { localWaitTimeout, status, statusLabel: localWaitTimeout ? '超时' : status };
}

export const formatAsyncCompletionNotice = (event: CompletionNoticeEvent, sessionTitle?: string) => {
  const { software, task, meaningfulTitle, rowTitle } = completionHeading(event, sessionTitle);
  const { localWaitTimeout, status, statusLabel } = completionStatus(event);
  const formatted = formatAsyncResultSummary(
    event.status === 'failed' ? event.error_summary || event.result_summary || '' : event.result_summary || '',
    event.error_summary || '',
  );
  const result = localWaitTimeout
    ? '本地等待已超时，远端计算是否结束及结果尚未确认。请先核查原任务，不要直接重提。'
    : event.status === 'failed'
    ? (formatted.text && !formatted.structured ? formatted.text : '运行失败，请查看原会话中的错误详情。')
    : event.status === 'cancelled'
      ? '任务已取消，可打开原会话查看记录。'
      : event.status !== 'completed' ? '请打开原会话核对任务状态。'
      : hasRemoteCatalogOnly(event.message || '')
        ? '已登记远端文件清单，文件尚未自动下载到工作区。'
      : formatted.metrics
        ? formatted.metrics
      : formatted.validated === false
        ? '计算已结束，但返回产物校验未通过，请查看原会话。'
        : formatted.validated === true
          ? '返回产物校验通过，可打开原会话查看结果。'
          : '计算已完成，可打开原会话查看结果与校验状态。';
  return {
    title: hideTargetId(`${software ? `${software} ` : ''}${task}${status}`),
    rowTitle,
    statusLabel,
    summary: hideTargetId([meaningfulTitle || (!software && event.target_tool) || '', result].filter(Boolean).join('\n')),
    body: hideTargetId([`任务：${meaningfulTitle || task}`, software ? `软件：${software}` : '软件：未记录', result].join('\n')),
    details: hideTargetId(formatted.raw),
  };
};

export type AsyncJobCompletionAlert = {
  identifier: string;
  status: 'completed' | 'failed' | 'cancelled' | 'unknown';
  title: string;
  state: string;
  outputPath: string;
  outputAbsPath: string;
  returnedFiles: string[];
  catalogOnly: boolean;
  inlineResult: string;
  summary: string;
};

const stripInlineCode = (value: string) =>
  String(value || '').trim().replace(/^`+|`+$/g, '').trim();

const pickMessageLineValue = (text: string, label: string) => {
  const prefix = `${label}:`;
  const line = text
    .split(/\r?\n/)
    .find((item) => item.trim().startsWith(prefix));
  if (!line) return '';
  return stripInlineCode(line.trim().slice(prefix.length));
};

const pickMessageBlockValue = (text: string, label: string) => {
  const lines = String(text || '').split(/\r?\n/);
  const prefix = `${label}:`;
  const start = lines.findIndex((item) => item.trim().startsWith(prefix));
  if (start < 0) return '';
  const result = [lines[start].trim().slice(prefix.length).trim()];
  for (const line of lines.slice(start + 1)) {
    if (/^(?:下一步|结果目录|结果目录\(绝对路径\)|相关产物|失败原因):/.test(line.trim())) break;
    result.push(line);
  }
  return stripInlineCode(result.join('\n').trim());
};

export const parseAsyncJobCompletionAlert = (content: string): AsyncJobCompletionAlert | null => {
  const text = String(content || '').trim();
  if (!text) return null;

  const idMatch = text.match(/\[Symphony:([A-Za-z0-9_-]+)\]/);
  if (!idMatch || !/异步任务已(?:完成|失败|取消)/.test(text)) return null;

  const titleMatch = text.match(/^(.+?异步任务已(?:完成|失败|取消)。?)$/m);
  const title = titleMatch?.[1]?.trim() || '异步任务状态更新';
  const status: AsyncJobCompletionAlert['status'] =
    title.includes('已失败') ? 'failed' :
    title.includes('已取消') ? 'cancelled' :
    title.includes('已完成') ? 'completed' :
    'unknown';

  return {
    identifier: idMatch[1],
    status,
    // Keep a readable method on a scan receipt, never the opaque plugin ID.
    title: hideTargetId(title.replace(/^plugin-[0-9a-f]{32}\.([\w-]{1,80})(?=\s+异步任务)/i, '$1')),
    returnedFiles: status === 'completed' ? returnedFilePreview(text) : [],
    catalogOnly: status === 'completed' && hasRemoteCatalogOnly(text),
    inlineResult: status === 'completed' ? pickMessageLineValue(text, '已回传结构化结果') : '',
    state: pickMessageLineValue(text, '任务状态'),
    outputPath: pickMessageLineValue(text, '结果目录'),
    outputAbsPath: pickMessageLineValue(text, '结果目录(绝对路径)'),
    summary: pickMessageBlockValue(text, status === 'failed' ? '失败原因' : '结果摘要'),
  };
};
