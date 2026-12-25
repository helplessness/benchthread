import { expect, it } from 'vitest';
import { copyName, inputTypes, noteResultSaved, onResultSaved } from './computeFiles';

it('只把本站已交付的原版本成员通知本机看板，不转发文件路径或账号资料', () => {
  const station = {site:'site1', binding:'one', origin:'https://s1.test', tenant:'lab', label:'S1', account:'a'};
  const ref = {kind:'artifact_bundle', bundle_id:'out', service_id:'svc', space_id:'space', version:'sealed'};
  const item = {object_id:'out', ref, name:'exec-' + '1'.repeat(32), size:40, count:2};
  const saved: unknown[] = [];
  const stop = onResultSaved(e => saved.push(e));
  const response = {ref, state:'delivered'};
  noteResultSaved(station, item, 0, {...response, state:'interrupted'});
  noteResultSaved(station, item, 0, {...response, ref:{...ref, version:'other'}});
  noteResultSaved(station, item, 2, response);
  noteResultSaved(station, {...item, name:'regular folder'}, 0, response);
  noteResultSaved(station, item, 1, response);
  stop();
  noteResultSaved(station, item, 0, response);
  expect(saved).toEqual([{site:'site1', binding:'one', origin:'https://s1.test',
    job:item.name, version:'sealed', member:1}]);
});

it('另存时保留复合扩展名并避开已选名称', () => {
  expect(copyName('input.csv.gz',['Input-2.csv.gz'])).toBe('input-3.csv.gz');
  expect(copyName('文件-2.sdf',[])).toBe('文件-3.sdf');
  expect(copyName('notes',[])).toBe('notes-2');
  const name = copyName('文'.repeat(83) + '.pdb', []);
  expect(new TextEncoder().encode(name).length).toBeLessThanOrEqual(255);
  expect(name).toMatch(/-2\.pdb$/);
});
import type { Target } from './compute';

function target(fields: Record<string, string>, required: string[] = []): Target {
  return {
    target_id: 'target',
    target_version: '1',
    label: '文件核对',
    tool: 'measure',
    contract_digest: '1',
    output: { contract: 'artifact-bundle-v1' },
    files: Object.entries(fields).map(([key, kind]) => ({ pointer: '/' + key, kind })),
    input_schema: {
      required,
      properties: Object.fromEntries(Object.keys(fields).map((key) => [key, { type: 'object' }])),
    },
  };
}

it('只按本站声明的文件类型提示保存位置，不从文件名猜测输入角色', () => {
  const t = target({ left: 'file', right: 'file', path: 'folder' });
  t.input_schema.properties = {
    left: { 'x-file-extensions': ['.AAA', '.a.b', '*', '.b/'] },
    right: { 'x-file-extensions': ['.bbb', '.aaa'] },
    path: { 'x-file-extensions': ['.txt'] },
  };
  expect(inputTypes([t])).toEqual(['.aaa', '.a.b', '.bbb']);
  expect(inputTypes([])).toEqual([]);
});
