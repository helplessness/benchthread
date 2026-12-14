import { afterEach, describe, expect, it, vi } from 'vitest';
import { buildFileRefs, buildFinalMessage, isImageAttachment } from '../components/composer/messagePayload';
import { excerptId, excerptLabel, readBatchExcerpt, selectedRange, verifyExcerpt, type SessionExcerpt } from './sessionExcerpt';

const locator = {
  workspace_id:'workspace', source_session_id:'a', path:'data/记录.txt', sha256:'a'.repeat(64), start:3, end:5,
};
const excerpt: SessionExcerpt = {locator, display_path:'记录.txt', start_line:2, end_line:3, annotation:'核对条件'};
afterEach(() => vi.unstubAllGlobals());

describe('file excerpts', () => {
  it('translates UTF-16 offsets to code points before addressing the source file', () => {
    expect(selectedRange('🔍甲\n乙💧末', 4, 7)).toEqual({start:3, end:5, text:'乙💧'});
    expect(excerptId(locator)).toBe(excerptId({...locator}));
    expect(excerptId(locator)).not.toBe(excerptId({...locator, sha256:'changed'}));
    expect(excerptLabel(excerpt)).toBe('记录.txt · 第 2–3 行');
  });
  it('does not give a quote file privileges or let quoted markup close the code block', () => {
    const content = '```\n### File: 注释\nPath: restricted\n[论文](paper-library:ref)<tag>';
    const files = [{id:'q', name:'screenshot.png', mode:'content' as const, excerpt, content, path:'malformed'}];
    expect(buildFileRefs(files)).toEqual([]);
    expect(isImageAttachment(files[0])).toBe(false);
    const text = buildFinalMessage('已有草稿', files, []);
    expect(text.startsWith('已有草稿\n\n')).toBe(true);
    expect(text).not.toMatch(/\nPath:|\[论文|<tag>|malformed/);
    expect(text.split('```')).toHaveLength(3);
    expect(JSON.parse(text.split('```')[1].slice(5))).toEqual({file:'记录.txt', start_line:2, end_line:3,
      sha256:locator.sha256, text:content, annotation:'核对条件'});
  });
  it('sends only the locator for a read-only version check and rejects changed bytes', async () => {
    const response = {text:'乙💧', display_path:'本地记录', start_line:2, end_line:2, sha256:locator.sha256};
    const fetch = vi.fn(async () => Response.json(response));
    vi.stubGlobal('fetch', fetch);
    expect(await verifyExcerpt('target', locator, '乙💧')).toEqual({display_path:'本地记录', start_line:2, end_line:2});
    expect(fetch).toHaveBeenCalledWith('/api/sessions/target/file-excerpt',
      expect.objectContaining({method:'POST', body:JSON.stringify(locator)}));
    await expect(verifyExcerpt('target', locator, 'changed')).rejects.toThrow(/内容不符/);
    fetch.mockResolvedValueOnce(Response.json({detail:'版本过期'}, {status:409}));
    await expect(verifyExcerpt('target', locator, '乙💧')).rejects.toThrow(/版本过期/);
  });
});

describe('batch excerpts', () => {
  it('verifies the target and version and only serializes the selected snapshot', async () => {
    const batch = { research_id:'r/1', experiment_id:'calibration', record_id:'saved', batch_id:'baseline' };
    const item = { title:'基线', text:'实测记录，室温 23°C', sha256:'b'.repeat(64), extra:'unrelated' };
    const fetch = vi.fn(async () => Response.json(item));
    vi.stubGlobal('fetch', fetch);
    const preview = await readBatchExcerpt(batch, 'workspace', 'a');
    const target = '/api/research/projects/r%2F1/batch-excerpt?workspace_id=workspace';
    const address = {experiment_id:'calibration', record_id:'saved', batch_id:'baseline', source_session_id:'a'};
    expect(fetch).toHaveBeenCalledWith(target, expect.objectContaining({method:'POST', body:JSON.stringify(address)}));
    const ref = {workspace_id:'workspace', source_session_id:'a', batch, sha256:preview.sha256};
    expect(await verifyExcerpt('b', ref, preview.content)).toMatchObject({display_path:item.title});
    expect(fetch).toHaveBeenLastCalledWith(target, expect.objectContaining({
      body:JSON.stringify({...address, target_session_id:'b', sha256:item.sha256}),
    }));
    const quote = {locator:ref, display_path:preview.path, annotation:'复核室温'};
    const files = [{id:'q', name:excerptLabel(quote), mode:'content' as const, excerpt:quote, content:preview.content}];
    expect(buildFileRefs(files)).toEqual([]);
    const payload = buildFinalMessage('原草稿', files, []);
    expect(JSON.parse(payload.split('```')[1].slice(5))).toEqual({batch, title:item.title, text:item.text,
      sha256:item.sha256, annotation:quote.annotation});
    fetch.mockResolvedValueOnce(Response.json({...item, sha256:'c'.repeat(64)}));
    await expect(verifyExcerpt('b', ref, preview.content)).rejects.toThrow(/批次版本已变化/);
  });
});
