import { expect, it } from 'vitest';
import { parameters, supportedForm, type Target } from './compute';
import { fileForm, inputTypes, resolveField } from './computeFiles';
import type { Receipt } from './space';

const item = (id: string, folder = false, space = 'station'): Receipt => ({
  name: id,
  object_id: id,
  count: 1,
  size: 4,
  ref: {
    kind: folder ? 'artifact_bundle' : 'artifact',
    [folder ? 'bundle_id' : 'artifact_id']: id,
    version: 'v1',
    service_id: 'files',
    space_id: space,
  },
  manifest: { files: [{ relative_path: 'sample.txt', size: 4, sha256: 'a'.repeat(64) }] },
});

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

it('单件和列表共用一个选择区，按照选择顺序构造引用', async () => {
  const t = target({ one: 'file', many: 'file' });
  t.input_schema.oneOf = [{ required: ['one'] }, { required: ['many'] }];
  t.input_schema.properties!.many = { type: 'array', maxItems: 2 };
  const fields = fileForm(t);
  expect(fields).toHaveLength(1);
  expect(() => resolveField(fields[0], [])).toThrow('选择');
  const a = item('a'),
    b = item('b');
  const one = await parameters(t, '', { '/one': [a] });
  expect(one.parameters).toEqual({ one: { kind: 'artifact', artifact_id: 'a' } });
  const several = await parameters(t, '', { '/one': [b, a] });
  expect(several.inputs.map((i) => i.pointer)).toEqual(['/many/0', '/many/1']);
  expect(several.inputs.map((i) => i.ref.artifact_id)).toEqual(['b', 'a']);
  await expect(parameters(t, '', { '/one': [a, b, b] })).rejects.toThrow('数量');
  await expect(parameters(t, '', { '/one': [a], '/many': [b] })).rejects.toThrow('变化');
});

it('文件与目录二选一，拒绝混入别的站点或未声明的选择项', async () => {
  const t = target({ input: 'file_or_directory', extra: 'file' }, ['input']);
  for (const dir of [false, true]) {
    const selected = await parameters(t, '', { '/input': [item('x', dir)] });
    expect(selected.inputs).toHaveLength(1);
    expect(selected.inputs[0].sha256).toMatch(/^sha256:[a-f0-9]{64}$/);
    expect(Object.keys(selected.parameters)).toEqual(['input']);
  }
  await expect(parameters(t, '', { '/extra': [item('x')] })).rejects.toThrow('选择');
  await expect(parameters(t, '', { '/input': [item('x')], '/extra': [item('b', true)] })).rejects.toThrow(
    '类型'
  );
  await expect(
    parameters(t, '', { '/input': [item('x')], '/extra': [item('z', false, 'other')] })
  ).rejects.toThrow('同一');
  await expect(parameters(t, '', { '/input': [item('x')], '/other': [item('z')] })).rejects.toThrow('变化');
  expect(supportedForm(target({ input: 'file' }, ['name']))).toBe(false);
  expect(supportedForm(target({ 'a/b': 'file' }))).toBe(false);
});

it('同一引用可填入多个必选项，可选项初始折叠', async () => {
  const t = target({ left: 'file', right: 'file', option: 'file' }, ['left', 'right']);
  const a = item('a');
  expect(fileForm(t).map((f) => f.optional)).toEqual([false, false, true]);
  const done = await parameters(t, '', { '/right': [a], '/left': [a] });
  expect(done.inputs.map((i) => i.pointer)).toEqual(['/left', '/right']);
  expect(done.inputs.every((i) => i.ref === a.ref)).toBe(true);
  expect(JSON.stringify(done.parameters)).not.toContain('station');
});
