"""Shared, dependency-light file-space contract (no FastAPI import)."""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata

from .client import _identifier, _relative
from .windows_paths import bundle_paths

PREFIX = '/api/v1/space/'
SEGMENT = 512 * 1024
MAX_CONTROL = 2 * 1024 * 1024
MAX_MEMBERS = 1024
MAX_BYTES = 500 * 1024**2
MAX_DEPTH = 32
ACTIONS = frozenset({
    'open', 'list', 'stat', 'read', 'verify', 'reserve', 'part', 'seal', 'receipt', 'abandon', 'delete',
    'delegate', 'rotate', 'revoke', 'finish', 'complete', 'job', 'pin', 'release',
})
PERSONAL = frozenset({'open', 'list', 'stat', 'read', 'verify', 'reserve', 'part', 'seal', 'receipt', 'abandon', 'delete'})
WORKER = frozenset({'open', 'job', 'stat', 'read', 'verify', 'finish', 'complete', 'part', 'seal', 'receipt', 'revoke'})


class Problem(Exception):
    def __init__(self, status, reason):
        super().__init__(reason)
        self.status = status


def require(test, status=400, reason='invalid_request'):
    if not test:
        raise Problem(status, reason)


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def fingerprint(*fields):
    return hashlib.sha256(encode(fields).encode()).hexdigest()


def number(value, maximum=MAX_BYTES):
    require(type(value) is int and 0 <= value <= maximum)
    return value


def name(value, *, leaf=False):
    try:
        parts = _relative(value).parts
        if (len(parts) > (1 if leaf else MAX_DEPTH) or len(value.encode()) > 1024
                or not value.isprintable() or unicodedata.normalize('NFC', value) != value
                or any(x.startswith('.') or len(x.encode()) > 255 for x in parts)):
            raise ValueError
        bundle_paths([value])
        return value
    except (ValueError, TypeError) as exc:
        raise Problem(400, 'invalid_path') from exc


def key(value):
    try:
        return _identifier(value)
    except ValueError as exc:
        raise Problem(400, 'invalid_identifier') from exc


def digest(value):
    require(isinstance(value, str) and re.fullmatch('[a-f0-9]{64}', value))
    return value


def manifest(payload, *, max_file=MAX_BYTES):
    require(isinstance(payload, dict) and payload.keys() == {'name', 'kind', 'files'})
    title, kind, files = name(payload['name'], leaf=True), payload['kind'], payload['files']
    require(kind in ('artifact', 'artifact_bundle') and isinstance(files, list)
            and 1 <= len(files) <= MAX_MEMBERS, 400, 'invalid_manifest')
    require(kind != 'artifact' or len(files) == 1 and isinstance(files[0], dict)
            and files[0].get('relative_path') == title)
    total = 0
    for f in files:
        require(isinstance(f, dict) and f.keys() == {'relative_path', 'size', 'sha256'})
        name(f['relative_path'])
        digest(f['sha256'])
        total += number(f['size'])
        require(f['size'] <= max_file and total <= MAX_BYTES, 413, 'too_large')
    try:
        bundle_paths([f['relative_path'] for f in files])
    except ValueError as exc:
        raise Problem(409, 'name_conflict') from exc
    return total


def version(service, binding, info, object_id):
    return fingerprint(service, binding, object_id, info)


def object_ref(service, binding, info, object_id):
    kind = info['kind']
    field = 'artifact_id' if kind == 'artifact' else 'bundle_id'
    return {'kind': kind, 'service_id': service, field: key(object_id),
            'space_id': digest(binding), 'version': version(service, binding, info, object_id)}


def inspect_receipt(record, service, binding):
    """Reject a changed route, extra/missing members, unsafe names and inconsistent totals."""
    require(isinstance(record, dict) and record.get('state') == 'sealed')
    data = record.get('manifest')
    total = manifest(data)
    ref = object_ref(service, binding, data, record.get('object_id'))
    require(record.get('ref') == ref and record.get('size') == total
            and len(data['files']) == record.get('count'), 409, 'receipt_mismatch')
    return record


def part_header(data):
    return '.'.join((digest(data['binding']), digest(data['id']),
                     str(number(data['index'], MAX_MEMBERS - 1)), str(number(data['offset']))))


def parse_header(value):
    raw = value.split('.')
    require(len(raw) == 4 and all(re.fullmatch('[0-9]{1,10}', s) for s in raw[2:]))
    data = dict(binding=raw[0], id=raw[1], index=int(raw[2]), offset=int(raw[3]))
    require(part_header(data) == value)
    return data
