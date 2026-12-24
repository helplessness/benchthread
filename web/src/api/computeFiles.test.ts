import { expect, it } from 'vitest';
import { inputTypes } from './computeFiles';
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
