"""Transport primitives for existing Artifact HTTP v1 deployments.

Clients supply an already-authorized route and input handles. These operations
never derive an endpoint from a result, discover other servers or retry writes.
"""
from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import secrets
from contextlib import contextmanager
from urllib.request import Request

from .client import _identifier, _identity, _open_file, _relative


def source(payload, service):
    if not isinstance(payload, dict):
        raise ValueError('Artifact service returned a non-object response')
    ref = payload.get('ref')
    if not isinstance(ref, dict) and service:
        if payload.get('bundle_id'):
            ref = {'kind': 'artifact_bundle', 'bundle_id': payload['bundle_id']}
        elif payload.get('artifact_id'):
            ref = {'kind': 'artifact', 'artifact_id': payload['artifact_id']}
    if isinstance(ref, dict) and service:
        if ref.get('service_id') and ref['service_id'] != service:
            raise ValueError('Artifact service identity mismatch')
        for field in ('bundle_id', 'artifact_id'):
            if field in ref and field in payload and ref[field] != payload[field]:
                raise ValueError('Artifact object identity mismatch')
        payload = {**payload, 'ref': {**ref, 'service_id': service}}
    return payload


@contextmanager
def destination(target):
    if os.name != 'nt':
        from .transfers import staged_file
        with staged_file(target) as stream:
            yield stream
        return
    # Preserve the original direct Windows route. os.rename on Windows
    # fails when a destination already exists.
    from .client import _new_file
    tmp = target.with_name('.artifact-' + secrets.token_hex(20))
    with _new_file(tmp) as stream:
        yield stream
        stream.flush()
        os.fsync(stream.fileno())
    try:
        os.rename(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def _get(url, headers, timeout, opener):
    request = Request(url, headers=headers, method='GET')
    credential = request.headers.pop('X-artifact-token', None)
    if credential:
        request.add_unredirected_header('X-Artifact-Token', credential)
    return opener(request, timeout=timeout)


def metadata(url, *, headers, timeout, opener, limit):
    with _get(url, headers, timeout, opener) as response:
        raw = response.read(limit + 1)
        if len(raw) > limit:
            raise ValueError('Artifact manifest exceeds the configured size limit')
        data = json.loads(raw.decode('utf-8'))
        if not isinstance(data, dict):
            raise ValueError('Artifact service returned a non-object response')
        return data


def copy_content(base, identifier, stream, *, size, digest, limit, headers, timeout, opener):
    url = base + '/api/v1/artifacts/' + _identifier(identifier) + '/content'
    h, total = hashlib.sha256(), 0
    with _get(url, headers, timeout, opener) as response:
        while chunk := response.read(min(1024 * 1024, size - total + 1)):
            total += len(chunk)
            if total > min(size, limit):
                raise ValueError('Artifact exceeded its declared size')
            h.update(chunk)
            stream.write(chunk)
    if total != size:
        raise ValueError('Artifact size mismatch')
    if h.hexdigest() != digest:
        raise ValueError('Artifact sha256 mismatch')


async def named_content(client, base, service, path, identifier, limit):
    params = {'path': path}
    if identifier:
        params['artifact_id'] = identifier
    result = await client.get(base + '/api/v1/files/by-path', params=params)
    result.raise_for_status()
    data = source(result.json(), service)
    found = _identifier(data.get('artifact_id'))
    size, digest = data.get('size'), data.get('sha256')
    if (len(found) < 8 or (identifier and found != identifier)
            or type(size) is not int or not 0 <= size <= limit
            or not isinstance(digest, str) or not re.fullmatch(r'[0-9A-Fa-f]{64}', digest)):
        raise ValueError('invalid file metadata')
    content = bytearray()
    async with client.stream('GET', f'{base}/api/v1/artifacts/{found}/content') as response:
        response.raise_for_status()
        async for chunk in response.aiter_bytes(chunk_size=65536):
            if len(content) + len(chunk) > size:
                raise ValueError('invalid file length')
            content.extend(chunk)
    if len(content) != size or hashlib.sha256(content).hexdigest() != digest.lower():
        raise ValueError('invalid file digest')
    return content


class _Member:
    """Expose at most the authorized bytes even when a file grows mid-upload."""
    def __init__(self, stream, size):
        self.stream = stream
        self.remaining = size

    def fileno(self):
        return self.stream.fileno()

    def read(self, size=-1):
        n = self.remaining + 1 if size < 0 else min(size, self.remaining + 1)
        block = self.stream.read(n)
        if len(block) > self.remaining or (n and not block and self.remaining):
            raise ValueError('upload source size changed')
        self.remaining -= len(block)
        return block


def _check(stream, expected):
    info = os.fstat(stream.fileno())
    if _identity(info) != _identity(expected) or info.st_ctime_ns != expected.st_ctime_ns or info.st_nlink != 1:
        raise ValueError('upload source changed')


async def send_file(client, base, headers, path, workspace_id, opener=None):
    media_type = mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
    with (opener or _open_file)(path) as stream:
        expected = os.fstat(stream.fileno())
        _check(stream, expected)
        body = _Member(stream, expected.st_size)
        result = await client.post(base + '/api/v1/artifacts', data={'workspace_id': workspace_id},
                                   files={'file': (path.name, body, media_type)}, headers=headers)
        _check(stream, expected)
        if not result.is_error and body.remaining:
            raise ValueError('incomplete upload')
        return result


async def send_directory(client, base, service, root, files, workspace_id, opener=None, check=None):
    if check:
        check()
    response = await client.post(base + '/api/v1/bundles', json={'name': root.name, 'workspace_id': workspace_id})
    response.raise_for_status()
    identifier = _identifier(source(response.json(), service)['bundle_id'])
    for item, expected in files.items():
        if check:
            check()
        rel = _relative(item.relative_to(root).as_posix())
        with (opener or _open_file)(item) as stream:
            _check(stream, expected)
            body = _Member(stream, expected.st_size)
            response = await client.put(f'{base}/api/v1/bundles/{identifier}/files',
                                        params={'relative_path': rel.as_posix()}, files={'file': (item.name, body)})
            response.raise_for_status()
            _check(stream, expected)
            if body.remaining:
                raise ValueError('incomplete bundle upload')
    if check:
        check()
    response = await client.post(f'{base}/api/v1/bundles/{identifier}/complete', json={'expected_files': len(files)})
    response.raise_for_status()
    final = source(response.json(), service)
    if final.get('bundle_id', identifier) != identifier:
        raise ValueError('bundle changed')
    return {'kind': 'artifact_bundle', 'bundle_id': identifier, **({'service_id': service} if service else {})}
