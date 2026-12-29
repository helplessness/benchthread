"""The public SDK must work without any private client, server or registry."""
from copy import deepcopy
from pathlib import Path

import pytest

from tcode_artifacts.space import Problem
from tcode_artifacts.workspace import input_layout, prepare


def field(key, kind='file'):
    return {'pointer': '/' + key, 'kind': kind, 'transport': 'artifact'}


class Files:
    def __init__(self):
        self.operations = []

    def stat(self, ref):
        self.operations.append(('stat', ref))
        return {'manifest': {'name': 'same.txt', 'files': [{'relative_path': 'member.txt'}]}}

    def materialize(self, ref, dest):
        self.operations.append(('get', ref))
        if ref['kind'] == 'artifact_bundle':
            dest = dest / 'member.txt'
        dest.parent.mkdir(parents=True)
        dest.write_text(ref['version'])


def test_strict_manifest_checks_all_roles_and_members_before_materializing(tmp_path):
    a = dict(kind='artifact', artifact_id='a', version='one')
    b = dict(kind='artifact_bundle', bundle_id='b', version='three')
    fields = [field('items'), field('last'), field('folder', 'directory')]
    args = dict(items=[a, a], last=a, folder=b)
    for role in ['last', 'items', 'folder']:
        files = Files()
        with pytest.raises(Problem) as problem:
            prepare(files, fields, args, tmp_path / role, required_formats={role: ('.log',)})
        assert problem.value.status == 400 and str(problem.value) == 'wrong_file_format'
        assert all(op == 'stat' for op, _ in files.operations)
    files = Files()
    prepare(files, fields, args, tmp_path / 'ok', required_formats={k: ('.TXT',) for k in args})
    assert [r for op, r in files.operations if op == 'stat'] == [a, b]
    assert [r for op, r in files.operations if op == 'get'] == [a, b]


def test_layout_before_materialization_order_versions_and_directory(tmp_path):
    a = dict(kind='artifact', artifact_id='a', version='one')
    b = dict(a, version='two')
    folder = dict(kind='artifact_bundle', bundle_id='b', version='three')
    params = dict(label='same.txt', ordinary={'kind': 'artifact'}, folder=folder, items=[b, a, b], last=a)
    original = deepcopy(params)
    fields = [field('optional'), field('items'), field('folder', 'file_or_directory'), field('last')]
    refs, slots = input_layout(fields, params)
    assert refs == [b, a, folder] and slots == {'items': [0, 1, 0], 'folder': 2, 'last': 1}
    files = Files()
    root = tmp_path / 'inputs'
    result = prepare(files, fields, params, root)
    assert files.operations == [(op, ref) for ref in refs for op in ('stat', 'get')]
    assert [Path(path).read_text() for path in result['items']] == ['two', 'one', 'two']
    assert result['last'] == result['items'][1] and result['items'][0] == result['items'][2]
    assert (Path(result['folder']) / 'member.txt').read_text() == 'three'
    assert not any(p.stat().st_mode & 0o222 for p in root.rglob('*') if p.is_file())
    assert params == original and result['label'] == params['label'] and result['ordinary'] == params['ordinary']


@pytest.mark.parametrize('bad', [field('first'), field('more/inner'), field('more', 'directory'),
                                 field('more', 'unknown'), dict(field('more'), transport='path')])
def test_invalid_later_binding_never_reads_an_earlier_file(bad, tmp_path):
    files = Files()
    root = tmp_path / 'missing'
    ref = {'kind': 'artifact', 'artifact_id': 'a'}
    with pytest.raises(Problem):
        prepare(files, [field('first'), bad], {'first': ref, 'more': [ref]}, root)
    assert not root.exists() and not files.operations
