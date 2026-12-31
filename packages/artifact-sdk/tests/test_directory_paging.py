"""Regression coverage for the v1 file browser, including old flat uploads."""
from io import BytesIO

import pytest
from fastapi.testclient import TestClient

from tcode_artifacts.server import _Problem, _Store, _artifact_app


def test_directory_paging_preserves_order_scope_and_duplicate_names(tmp_path):
    store = _Store(tmp_path / 'store', 'files', 100, 100000)
    for name in ['same', 'same', 'my_note.txt', 'my-note.txt', '中文.pdf', 'a']:
        store.upload(BytesIO(b'x'), name)
    store.upload(BytesIO(b'n'), 'doc.txt', named_path='same/doc.txt')
    store.upload(BytesIO(b'n'), 'one.txt', named_path='top/one.txt')
    bundle = store.create_bundle()['bundle_id']
    for rel in ['same/paper.pdf', 'same/nest/part', 'top/two.txt', 'alpha', 'Ω.txt']:
        store.upload(BytesIO(b'b'), rel, bundle, rel)
    assert not store.list_files('same', 0, 5, 'p')['entries']  # draft members are invisible
    store.complete_bundle(bundle, 5)
    token = 'test-only-' * 4
    with TestClient(_artifact_app(store.root, 'files', token, 100, 100000, store=store)) as client:
        def listing(**args):
            return client.get('/api/v1/files', params=args, headers={'X-Artifact-Token':token})

        def walk(directory='', prefix=''):
            offset, rows = 0, []
            while offset is not None:
                response = listing(directory=directory, name_prefix=prefix, limit=2, offset=offset)
                assert response.status_code == 200, response.text
                result = response.json()
                assert result.get('name_prefix', '') == prefix and len(result['entries']) <= 2
                rows.extend(result['entries'])
                offset = result['next_offset']
                assert offset is None or offset == len(rows) < 100
            return rows

        root = walk()
        assert [e['path'] for e in root] == ['same', 'top', 'a', 'alpha', 'my-note.txt', 'my_note.txt', 'same', 'same', 'Ω.txt', '中文.pdf']
        assert [e['kind'] for e in walk('', 'same')] == ['directory', 'file', 'file']
        assert root[6]['artifact_id'] < root[7]['artifact_id']
        assert [e['path'] for e in walk('same')] == ['same/nest', 'same/doc.txt', 'same/paper.pdf']
        assert [e['path'] for e in walk('same', 'n')] == ['same/nest']
        assert [e['path'] for e in walk('top')] == ['top/one.txt', 'top/two.txt']
        assert [e['path'] for e in walk('', 'my_')] == ['my_note.txt']
        assert [e['path'] for e in walk('', '中')] == ['中文.pdf']
        assert not walk('', '%') and not walk('missing')
        assert listing(name_prefix='../other').status_code == 400
        assert listing(limit=101).status_code == 422
        assert not listing(offset=10000).json()['entries']
        chosen = root[6]
        assert store.file_by_path('same', chosen['artifact_id'])['size'] == 1
        with pytest.raises(_Problem, match='ambiguous'):
            store.file_by_path('same')


def test_initial_page_and_filename_prefix_do_not_walk_the_flat_library(tmp_path, monkeypatch):
    from contextlib import contextmanager
    store = _Store(tmp_path / 'store', 'large', 100, 100000)
    with store._connection(write=True) as db:
        db.executemany('INSERT INTO files VALUES (?,?,0,?,NULL,NULL)',
                       ((f'art-{i:032x}', f'file-{i:05d}.pdf', '0' * 64) for i in range(10000)))
    executed = []
    connection = store._connection

    @contextmanager
    def measured():
        with connection() as db:
            # Abort a full scan, including one hidden inside an SQL sort.
            def progress():
                executed.append(100)
                return len(executed) > 150
            db.set_progress_handler(progress, 100)
            yield db
    monkeypatch.setattr(store, '_connection', measured)
    first = store.list_files('', 0, 10)
    assert len(first['entries']) == 10 and first['next_offset'] == 10
    last = store.list_files('', 0, 10, 'file-0999')
    assert len(last['entries']) == 10 and last['next_offset'] is None
    assert last['entries'][-1]['path'] == 'file-09999.pdf'
    assert len(executed) < 150
