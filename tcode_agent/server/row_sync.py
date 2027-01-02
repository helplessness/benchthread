"""Compress already authorized projections. Cache only bounded row fingerprints."""
import asyncio
from collections import OrderedDict
import hashlib
import json
from threading import Lock

from fastapi.encoders import jsonable_encoder
from starlette.responses import JSONResponse

_MANIFESTS = OrderedDict()
_LOCK = Lock()


def project(data, field, scope, cursor):
    rows = data[field]
    if len(rows) > 4096:
        return data
    manifest, sizes = [], []
    for row in rows:
        raw = json.dumps(row, separators=(",", ":"), ensure_ascii=False, sort_keys=True).encode()
        manifest.append(hashlib.sha256(raw).digest())
        sizes.append(len(raw))
    token = hashlib.sha256(json.dumps([field, *scope]).encode() + b"".join(manifest)).hexdigest()
    with _LOCK:
        previous = _MANIFESTS.get((scope, field, cursor))
        key = (scope, field, token)
        _MANIFESTS[key] = manifest
        _MANIFESTS.move_to_end(key)
        if len(_MANIFESTS) > 64:
            _MANIFESTS.popitem(last=False)
    result = {**data, "sync": {"cursor": token}}
    if not previous:
        return result
    lookup = {digest:i for i,digest in enumerate(previous)}
    order, changed = [], []
    size = 0
    for i, digest in enumerate(manifest):
        old = lookup.get(digest)
        if old is None:
            changed.append(rows[i])
            size += sizes[i]
            if size > 512 * 1024 or len(changed) > 128:
                return result
        order.append(old)
    if sum(sizes) - size < 128 + 6 * len(order):
        return result
    return {**result, field: changed, "sync": {"cursor":token, "base":cursor, "order":order}}


async def compact(request, data, field, scope, endpoint):
    cursor = getattr(request, "headers", {}).get("x-tcode-row-cursor", "")
    # Search and fork also call the handlers internally and expect normal dictionaries.
    if not cursor or len(cursor) > 64 or request.scope.get('endpoint') is not endpoint:
        return data
    return await asyncio.to_thread(_response, data, field, scope, cursor)


def _response(data, field, scope, cursor):
    value = project(jsonable_encoder(data), field, scope, cursor)
    return JSONResponse(value, headers={"Cache-Control":"private, no-store", "Vary":"X-TCode-Row-Cursor"})
