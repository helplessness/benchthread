import { renderToString } from 'solid-js/web';
import { describe, expect, it } from 'vitest';
import SiteToolSettings, { toolChanges } from './SiteToolSettings';

const base = { paused: false, integrations: false, output_budget: null };
const server = { policy_version: 'original', tool_policies: {
  report: { ...base, file_output: true }, sum: { ...base, file_output: false },
} };

describe('station MCP tool editor', () => {
  it('starts collapsed, scopes output limits to file tools and keeps edits visible', () => {
    const edits = { sum: { ...base, paused: true }, report: { ...base, output_budget: { bytes: 1572864, members: 4 } } };
    const html = renderToString(() => <SiteToolSettings server={server} edits={edits} onEdit={() => {}} />);
    expect(html.match(/<details/g)).toHaveLength(2);
    expect(html).not.toContain(' open');
    expect(html.match(/自定义结果文件上限/g)).toHaveLength(1);
    expect(html).toContain('已暂停接单');
    expect(html).toContain('1.5');
  });
  it('sends only changed methods and never echoes the declaration or a credential', () => {
    expect(toolChanges(undefined, {})).toEqual({});
    expect(toolChanges(server, { report: base })).toEqual({});
    const changed = { ...base, integrations: true };
    expect(toolChanges(server, { report: base, sum: changed })).toEqual({
      policy_version: 'original', tool_policies: { sum: changed },
    });
    expect(() => toolChanges(undefined, { report: changed })).toThrow();
  });
  it('does not replace a missing or excessive limit with a default', () => {
    for (const [bytes, members] of [[0, 2], [1, 0], [1, 1.2], [1, 1025], [524288001, 2]]) {
      expect(() => toolChanges(server, { report: { ...base, output_budget: { bytes, members } } })).toThrow();
    }
  });
});
