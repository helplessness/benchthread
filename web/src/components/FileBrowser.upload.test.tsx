import { renderToString } from 'solid-js/web';
import { describe, expect, it } from 'vitest';
import FileBrowser from './FileBrowser';

describe('asset upload entry', () => {
  it('offers a multiple-file picker scoped to the selected workspace', () => {
    const html = renderToString(() => <FileBrowser workspaceId="test1" />);
    expect(html).toContain('上传文件');
    expect(html).not.toContain('任务改动');
    expect(html).toContain('aria-label="选择资产文件"');
    expect(html).toContain('multiple');
    expect(html).toContain('test1/upload/');
  });
  it('uses the project label and keeps opaque workspace IDs out of the upload destination', () => {
    const id = 'ws-0123456789abcdef01234567';
    const resolved = renderToString(() => <FileBrowser workspaceId={id} workspaceLabel="观察记录" />);
    expect(resolved).toContain('观察记录/upload/');
    expect(resolved).not.toContain(id);
    const loading = renderToString(() => <FileBrowser workspaceId={id} />);
    expect(loading).toContain('工作区/upload/');
    expect(loading).not.toContain(id);
  });
  it('keeps job artifacts read-only and missing workspace uploads disabled', () => {
    const artifact = renderToString(() => <FileBrowser workspaceId="test1" jobId="job1" artifactRoot="outputs" />);
    expect(artifact).toContain('任务产物只读');
    expect(artifact).not.toContain('type="file"');
    expect(artifact).not.toContain('任务改动');
    const empty = renderToString(() => <FileBrowser />);
    expect(empty).toContain('disabled');
    expect(empty).toContain('选择工作区后');
    expect(empty).toContain('请先选择工作区');
    expect(empty).not.toContain('当前目录暂无文件');
    expect(empty).not.toContain('点击左侧文件进行预览');
    const jobOnly = renderToString(() => <FileBrowser jobId="job1" artifactRoot="outputs" />);
    expect(jobOnly).toContain('当前目录暂无文件');
  });
});
