"""Measure responses on a loopback server, including a real outage and a cold restart."""
import hashlib
import json
import os

import httpx
import pytest

from tcode_artifacts.personal_tokens import PersonalTokens
from test_space import service


class Traffic(httpx.HTTPTransport):
    def __init__(self):
        super().__init__(trust_env=False, retries=0)
        self.metadata = self.body = 0
        self.reads = []

    def handle_request(self, request):
        response = super().handle_request(request)
        count = int(response.headers['content-length'])
        if response.headers['content-type'] == 'application/octet-stream':
            self.body += count
            self.reads.append(json.loads(request.content)['index'])
        else:
            self.metadata += count + len(request.content)
        return response


@pytest.mark.skipif(os.name == 'nt', reason='managed local delivery requires POSIX exclusive publication')
@pytest.mark.parametrize('sizes', [(1024,), (5 * 1024**2,), (8 * 1024**2, 1025, 8 * 1024**2)])
def test_manifest_traffic_and_select_one(tmp_path, sizes):
    root = tmp_path / 'service'
    credential = PersonalTokens(root).manage('issue', 'owner')
    limit = 32 * 1024**2
    src = tmp_path / 'sample'
    if len(sizes) > 1:
        src.mkdir()
    for n, size in enumerate(sizes):
        file = src / f'{n}.bin' if src.is_dir() else src
        file.write_bytes(bytes([n + 1]) * size)

    def catalog(client):
        page = client.call('list')
        assert len(page['entries']) == 1 and page['entries'][0]['ref'] == ref
        assert client.stat(ref)['size'] == sum(sizes)

    with service(root, limit) as factory:
        with factory(credential).space() as writer:
            ref = writer.upload(src)['ref']
        io = factory(credential)
        io.timeout = 2
        io.transport = initial = Traffic()
        with io.space() as client:
            catalog(client)
        assert initial.metadata > 0 and not initial.reads
    # The original listener is gone. No fallback to a different endpoint or file.
    io.transport = down = Traffic()
    with pytest.raises(httpx.TransportError):
        with io.space() as client:
            catalog(client)
    assert not down.reads
    with service(root, limit) as factory:
        io = factory(credential)
        io.transport = cold = Traffic()
        with io.space() as client:
            catalog(client)
            metadata = cold.metadata
            assert metadata > 0 and not cold.reads
            member = len(sizes) // 2
            dest = tmp_path / 'local' / 'only.bin'
            assert not dest.parent.exists()
            client.save_member(ref, member, dest)
            assert list(dest.parent.iterdir()) == [dest]
            assert set(cold.reads) == {member} and cold.body == sizes[member]
            assert dest.read_bytes() == bytes([member + 1]) * sizes[member]
            print(json.dumps(dict(case='list-only', total=sum(sizes), members=len(sizes),
                                  body=[initial.body, down.body, cold.body - sizes[member]],
                                  control=[initial.metadata, down.metadata, metadata],
                                  selected=member, transferred=cold.body, calls=len(cold.reads),
                                  sha256=hashlib.sha256(dest.read_bytes()).hexdigest())))
