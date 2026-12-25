import { expect, it, vi } from 'vitest';
import { attachResult } from './ResultConversation';
import { composerDrafts, composerKey } from '../stores/composer';

vi.mock('../stores/session', () => ({sessionStore:{}}));
const project = {workspace_id:'project', name:'demo', generation:1};
const ref = {kind:'artifact_bundle', service_id:'lab', space_id:'owner', bundle_id:'result', version:'one'};

it('references only the selected version, never rewriting the source or an edited draft on retry', () => {
  const prior = composerKey('original');
  composerDrafts.update(prior, {text:'还没发'});
  const item = {...project, session_id:'new-file', attachment:{name:'结果目录',ref}};
  const key = composerKey(item.session_id);
  expect(() => attachResult(item, {...ref, version:'two'})).toThrow();
  expect(composerDrafts.get(key).files).toEqual([]);
  expect(attachResult(item, ref)).toBe(true);
  expect(composerDrafts.get(key).files).toEqual([expect.objectContaining({name:'结果目录', siteRef:ref})]);
  composerDrafts.update(key, {text:'新草稿', files:[]});
  expect(attachResult(item, ref)).toBe(false);
  expect(composerDrafts.get(key)).toMatchObject({text:'新草稿', files:[]});
  expect(composerDrafts.get(prior)).toMatchObject({text:'还没发', files:[]});
});

it('adds an explicitly selected inline result as data only', () => {
  const item = {...project, session_id:'new-json', attachment:{name:'统计结果',result:{sum:27}}};
  expect(attachResult(item)).toBe(true);
  const entry = composerDrafts.get(composerKey(item.session_id));
  expect(entry.text).toBe('');
  expect(entry.files).toEqual([expect.objectContaining({source:'smart',content:'{"sum":27}'})]);
});
