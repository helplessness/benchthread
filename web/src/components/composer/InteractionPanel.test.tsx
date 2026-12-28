import { renderToString } from 'solid-js/web';
import { expect, it, vi } from 'vitest';
import InteractionPanel from './InteractionPanel';

const args = vi.hoisted(() => ({ value: {} as Record<string, unknown> }));
vi.mock('../../stores/session', () => ({ sessionStore: {
  currentSessionId: () => 'test',
  questionRequest: () => null,
  questionHistory: () => [],
  getSessionRuntimeState: () => ({
    permissionRequest: { request_id: 'p', tool_name: 'write', arguments: args.value },
  }),
} }));
vi.mock('../../stores/composer', () => ({ composerKey: () => 'tester', composerIdentity: () => 'user' }));
vi.mock('../../api/client', () => ({ respondPermission: vi.fn() }));
vi.mock('../QuestionPager', () => ({ default: () => null }));

it('identifies a one-time workspace decision without obscuring the actual path or tool id', () => {
  args.value = { path: '/tmp/notes.txt', sandbox_escalation: true };
  const html = renderToString(() => <InteractionPanel mode="permissions" />);
  expect(html).toContain('写入文件');
  expect(html).toContain('/tmp/notes.txt');
  expect(html).toContain('write');
  expect(html).toContain('允许一次');
  expect(html).toContain('拒绝');
  expect(html).not.toContain('始终允许');
});

it('keeps the precise text and destination visible for a site-suggested report', () => {
  args.value = { filePath: 'out.md', workspace: 'demo', origin: 'https://s1.example',
    model: 'sample', content: 'only this content', site_suggestion: true };
  const html = renderToString(() => <InteractionPanel mode="permissions" />);
  expect(html).toContain('only this content');
  expect(html).toContain('out.md');
  expect(html).toContain('允许写入一次');
  expect(html).not.toContain('始终允许');
});
