import { describe, expect, it } from 'vitest';
import { asyncFinalForIssue, continuationLabel, localJobJson } from './asyncResultSummary';

it('labels only a continuation with a matching task, without rewriting free text', () => {
  const rows = [{identifier: 'RUN-219'}];
  expect(continuationLabel('继续异步任务 RUN-219。', rows)).toBe('继续分析这次任务的结果');
  for (const text of ['继续异步任务 RUN-220。', '继续异步任务 RUN-219。请解释。', '普通提问']) {
    expect(continuationLabel(text, rows)).toBe(text);
  }
});

it('reads completed local JSON from its exact job, including an older clipped board preview', () => {
  const target = {parts: Array(550).fill(0), values: [false, [], null, 0], score: 34};
  const receipt = {status: 'completed', validated: true, job_id: 'j', result_type: 'generic', target_result: target};
  const result_summary = JSON.stringify({structuredContent: receipt});
  const w = {job_id: 'j', job_ref: {job_id: 'j', broker: 'tcode-local'}, result_summary, lifecycle_status: 'completed'};
  expect(JSON.parse(localJobJson(w))).toEqual(target);
  for (const changed of [
    {job_id: 'other'}, {job_ref: {job_id: 'other', broker: 'tcode-local'}},
    {job_ref: {job_id: 'j', broker: 'tcode-site'}}, {lifecycle_status: 'failed'},
    {result_summary: result_summary.slice(0, 500)},
    ...[{job_id:'x'}, {validated:false}, {result_type:'file'}, {status:'failed'}].map(delta =>
      ({result_summary: JSON.stringify({...receipt, ...delta})})),
  ]) expect(localJobJson({...w, ...changed})).toBe('');
});

import { chatTechnicalDetails, completionHeading, formatAsyncCompletionNotice, formatAsyncResultSummary, hasRemoteCatalogOnly, hideTargetId, parseAsyncResultSummary, returnedFilePreview } from './asyncResultSummary';

describe('async result summary', () => {
  it('displays standalone site numbers without inventing validation status or copying arbitrary data', () => {
    const raw = '{"sum":394}';
    expect(formatAsyncResultSummary(raw)).toMatchObject({text:'合计 394', chatText:'合计 394', raw});
    expect(formatAsyncCompletionNotice({status:'completed', result_summary:raw}).body).toContain('合计 394');
    expect(formatAsyncCompletionNotice({status:'failed', result_summary:raw}).body).not.toContain('394');
    expect(formatAsyncResultSummary('{"count":0,"mean":-1.5}').text).toBe('数量 0 · 平均值 -1.5');
    for (const invalid of ['{"sum":"394"}', '{"sum":394,"secret":"test"}', 'prefix '+raw, raw+' extra',
      '{"sum":394,"status":"failed"}', '{"sum":394,"validated":false}', '{"sum":394,"count":"2"}']) {
      expect(formatAsyncResultSummary(invalid).metrics).toBeFalsy();
    }
  });

  it('shows verified scalar results in the board, message and notification without raw fields', () => {
    const raw = JSON.stringify({status: 'completed', validated: true, result_type: 'generic',
      target_result: {sum: 1164, min: 0, max: 'missing', value: {sum: 45}, secret: 'no'}});
    const formatted = formatAsyncResultSummary(raw);
    const notice = formatAsyncCompletionNotice({status: 'completed', result_summary: raw});
    for (const message of [formatted.text, formatted.chatText, notice.body, notice.summary]) {
      expect(message).toContain('合计 1164');
      expect(message).toContain('最小值 0');
      expect(message).not.toMatch(/missing|secret|45/);
    }
    expect(formatAsyncCompletionNotice({status: 'failed', result_summary: raw}).body).not.toContain('1164');
  });

  it('does not claim numeric results on failed, unverified, unsafe or domain-specific responses', () => {
    const valid = {status: 'completed', validated: true, result_type: 'generic', target_result: {sum: 1164}};
    for (const patch of [{status: 'failed'}, {validated: false}, {validated: undefined}, {result_type: 'custom'},
      {target_result: {sum: '1164'}}, {target_result: {sum: 2 ** 54}}, {target_result: {status: 'failed', sum: 1164}}]) {
      expect(formatAsyncResultSummary(JSON.stringify({...valid, ...patch})).text).not.toContain('合计');
    }
  });

  it('never attaches an adjacent workflow or another job to a completion card', () => {
    const role = 'assistant' as const;
    const messages = [
      {id:'first',role,content:'ordinary answer'},
      {id:'final',role,content:'result',presentation:'async_final',metadata:{async_completion_identifier:'A'}},
      {id:'card',role,content:'[Symphony:B]',presentation:'async_completion'},
      {id:'other',role,content:'workflow failed',presentation:'workflow_progress'},
    ];
    expect(asyncFinalForIssue(messages,'A')).toBe('result');
    expect(asyncFinalForIssue(messages,'B')).toBe('');
    expect(asyncFinalForIssue([{id:'msg-async-final-B',role,content:'legacy'}],'B')).toBe('legacy');
    expect(asyncFinalForIssue([{...messages[1],id:'msg-async-final-B'}],'B')).toBe('');
  });
  it('separates remote catalog paths from receipt paths without duplicating a directory', () => {
    const summary = formatAsyncResultSummary('{"output_path":"/remote/results"}');
    const receipt = { catalogOnly: true, outputPath: 'work/results', outputAbsPath: '/host/work/results' };
    expect(chatTechnicalDetails(summary, receipt)).toBe('远端任务报告目录（未下载）：/remote/results');
    expect(chatTechnicalDetails(formatAsyncResultSummary(''), receipt)).toBe('');
    expect(chatTechnicalDetails(summary, {...receipt, catalogOnly: false})).toContain('回执目录：work/results');
    expect(chatTechnicalDetails(summary, {...receipt, catalogOnly: false, outputPath: '/remote/results'}))
      .toBe('任务报告目录：/remote/results');
  });
  it('uses the host file receipt even if the following JSON summary is truncated', () => {
    const path = 'artifacts/jobs/abc/bundle-123/results/echo.dat';
    const id = 'plugin-' + 'a'.repeat(32);
    const title = id + '.echo_file 异步任务已完成。';
    const header = '[Symphony:LOCAL-1]\n' + title + '\n任务编号: LOCAL-1\n任务状态: Done\n';
    const preview = '已回传的工作区文件: ' + JSON.stringify([path, '/tmp/private', 'artifacts/jobs/../outside']);
    expect(returnedFilePreview(header + preview + '\n结果摘要: {"content":[')).toEqual([path]);
    expect(returnedFilePreview(header + '结果摘要: \n' + preview)).toEqual([]);
    expect(returnedFilePreview(header.replace('已完成', '已失败') + preview)).toEqual([]);
    expect(returnedFilePreview(header.replace('已完成', '已取消') + preview)).toEqual([]);
    const legacy = header + '结果目录: /legacy\n相关产物: mcp_result.json';
    expect(returnedFilePreview(legacy)).toEqual([]);
    expect(hasRemoteCatalogOnly(legacy)).toBe(false);
    const catalog = '远端产物清单已登记：2 个文件，共 128 字节；文件内容未自动下载。';
    expect(hasRemoteCatalogOnly(header + catalog)).toBe(true);
    expect(formatAsyncCompletionNotice({status: 'completed', message: header + catalog,
      result_summary: '{"validated":true}'}).body).toContain('尚未自动下载');
    expect(returnedFilePreview(header + catalog)).toEqual([]);
    expect(hasRemoteCatalogOnly(legacy + '\n结果摘要: ' + catalog)).toBe(false);
    expect(hideTargetId(title)).toBe('计算工具 异步任务已完成。');
    const notice = formatAsyncCompletionNotice({ status: 'completed', target_server: id, result_summary: id });
    expect(JSON.stringify(notice)).not.toContain(id);
  });
  it('formats a collected job payload into a concise scientific task summary', () => {
    const raw = JSON.stringify({
      job_id: 'job_gnina-mcp_75d600bda21a',
      status: 'completed',
      validated: true,
      summary: { validated_count: 1, rejected_count: 0 },
      target_result: {
        structuredContent: {
          result_code: true,
          run_id: 'local-4a899b0006',
          output_bundle: {
            kind: 'artifact_bundle',
            bundle_id: 'bundle_24170815d1034f6c94818b25b5851832',
          },
          output_manifest: { total_files: 5, total_size: 510626 },
        },
      },
    });

    const result = formatAsyncResultSummary(raw);

    expect(result.structured).toBe(true);
    expect(result.text).toContain('状态：已完成 · 结果校验通过');
    expect(result.text).toContain('job_gnina-mcp_75d600bda21a');
    expect(result.text).toContain('local-4a899b0006');
    expect(result.text).toContain('5 个文件');
    expect(result.chatText).toContain('5 个文件');
    expect(result.chatText).not.toMatch(/job_gnina|local-4a899|bundle_2417/);
    expect(result.technicalDetails).toContain('job_gnina-mcp_75d600bda21a');
    expect(result.text).toContain('498.7 KB');
    expect(result.text).not.toContain('structuredContent');
  });

  it('parses JSON embedded in surrounding result text', () => {
    expect(parseAsyncResultSummary('result: {"result_code":true,"run_id":"run-1"} done'))
      .toMatchObject({ result_code: true, run_id: 'run-1' });
  });

  it('keeps plain summaries readable and bounded', () => {
    const result = formatAsyncResultSummary('plain result');
    expect(result).toMatchObject({ text: 'plain result', structured: false });
  });

  it('unwraps MCP text envelopes while retaining the original detail', () => {
    const raw = JSON.stringify({ content: [{ type: 'text', text: JSON.stringify({
      job_id: 'job-gnina', status: 'completed', validated: true,
      target_result: { content: [{ type: 'text', text: JSON.stringify({run_id: 'run-1'}) }] },
    }) }] });
    const formatted = formatAsyncResultSummary(raw);
    expect(formatted.text).toContain('结果校验通过');
    expect(formatted.text).toContain('Run：run-1');
    const notice = formatAsyncCompletionNotice({
      status: 'completed', target_server: 'gnina-mcp', result_summary: raw,
    }, '受体与 PQQ 对接');
    expect(notice.title).toBe('gnina-mcp 后台任务已完成');
    expect(notice.body).toContain('任务：受体与 PQQ 对接\n软件：gnina-mcp');
    expect(notice.body).toContain('返回产物校验通过');
    expect(notice.body).not.toContain('job-gnina');
    expect(notice.details).toBe(raw);
  });

  it('uses a human-facing first line for receipts and does not parse results while searching', () => {
    const event = {
      status: 'completed', target_tool:'list_files', presentation_summary: '  核对文档索引\r\n其他说明',
      get result_summary(): string { throw new Error('search must not read the full payload'); },
    };
    expect(completionHeading(event, '文档检查').rowTitle).toBe('核对文档索引');
    for (const heading of ['{"result":', '[1,2]', '```json', '<html>', 'Traceback (most recent call last):', '']) {
      event.presentation_summary = heading;
      expect(completionHeading(event, '文档检查').rowTitle).toBe('文档检查');
      expect(completionHeading(event, '新会话').rowTitle).toBe('list_files');
    }
    expect(formatAsyncCompletionNotice({status:'cancelled'})).toMatchObject({rowTitle:'后台任务',statusLabel:'已取消'});
  });

  it('never infers validation from prose, a tool result code or a conflicting envelope', () => {
    for (const raw of ['结果校验通过', '结果校验未通过', 'note: {"validated":true}',
      '{"result_code":true}', '{"run_id":"结果校验通过"}',
      '{"validated":true,"target_result":{"isError":true}}',
      '{"content":[{"type":"text","text":"prefix {\\"validated\\":true}"}]}']) {
      const summary = formatAsyncCompletionNotice({status:'completed', target_server:'my-index', result_summary:raw});
      expect(summary.body).not.toMatch(/产物校验(未)?通过/);
      expect(summary.details).toBe(raw);
    }
    const notice = formatAsyncCompletionNotice({status:'pending', target_server:'my-index', result_summary:'{"validated":true}'});
    expect(notice.title).not.toContain('已完成');
    expect(notice.body).not.toContain('通过');
    expect(formatAsyncResultSummary('{"structuredContent":{"validated":true}}').validated).toBe(true);
    expect(formatAsyncResultSummary(JSON.stringify({validated:false, content:[{type:'text', text:'{"validated":true}'}]})).validated).toBe(false);
  });

  it('does not leak truncated JSON or invent validation success', () => {
    const raw = '{"content":[{"type":"text","text":"{\\"job_id\\":\\"job_gnina-mcp_1';
    const notice = formatAsyncCompletionNotice({status: 'completed', target_server: 'gnina-mcp', result_summary: raw}, 'New Chat');
    expect(notice.body).toContain('任务：后台任务');
    expect(notice.body).not.toContain('校验通过');
    expect(notice.body).not.toContain('job_id');
    expect(formatAsyncResultSummary(raw).text).not.toContain('content');
    expect(notice.details).toBe(raw);
  });

  it('keeps failure, cancellation and validation failure distinct', () => {
    expect(formatAsyncCompletionNotice({status: 'failed', target_server: 'gnina-mcp', result_summary: '{"validated":true}', error_summary: '受体文件缺失'}).body).toContain('受体文件缺失');
    expect(formatAsyncCompletionNotice({status: 'cancelled', target_server: 'gnina-mcp'}).title).toBe('gnina-mcp 后台任务已取消');
    expect(formatAsyncCompletionNotice({status: 'completed', result_summary: '{"validated":false}'}).body).toContain('产物校验未通过');
    expect(formatAsyncCompletionNotice({status: 'completed'}).body).toContain('软件：未记录');
  });

  it('labels broker timeouts without treating them as remote calculation failure or success', () => {
    for (const failure of [
      { status: 'timed_out', job_id: 'job-test', process_id: 'process-test' },
      { failure_kind: 'local_wait_timeout', remote_outcome: 'unknown' },
    ]) {
      const notice = formatAsyncCompletionNotice({
        status: 'failed', target_server: 'homology-mcp', error_summary: JSON.stringify(failure),
      });
      expect(notice.title).toContain('本地等待超时');
      expect(notice.statusLabel).toBe('超时');
      expect(notice.body).toContain('远端计算是否结束及结果尚未确认');
      expect(notice.body).toContain('不要直接重提');
      expect(notice.body).not.toContain('计算已完成');
    }
    expect(formatAsyncCompletionNotice({
      status: 'failed', error_summary: JSON.stringify({ status: 'timed_out', message: 'remote computation exceeded its timeout' }),
    }).title).not.toContain('本地等待超时');
  });
});
