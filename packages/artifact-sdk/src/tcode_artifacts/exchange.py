"""Optional local exchange between *trusted* worker and storage front ends.

Only a short-lived per-segment buffer is shared. Neither the object store nor this
mount belongs in a tool sandbox. No pathname is accepted on the wire.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import errno
import hashlib
import os
from pathlib import Path
import secrets
import stat

from .client import _identifier, _parent
from .space import Problem, SEGMENT, digest, fingerprint, require


def _checksum(block):
    return hashlib.sha256(block).hexdigest()


def _read(stream, checksum):
    data = stream.read(SEGMENT + 1)
    require(len(data) <= SEGMENT and _checksum(data) == digest(checksum), 409, 'segment_changed')
    return data


def _write(stream, data):
    require(len(data) <= SEGMENT and stream.write(data) == len(data), 503, 'segment_write')
    stream.flush()
    return _checksum(data)


@dataclass(frozen=True)
class Exchange:
    """Both operators must register the same storage ID and a dedicated private root."""
    service: str
    storage: str
    root: Path

    def __post_init__(self):
        _identifier(self.service)
        _identifier(self.storage)
        path = Path(self.root)
        require(os.name == 'posix' and path.is_absolute() and '..' not in path.parts and path.name,
                403, 'invalid_exchange')
        object.__setattr__(self, 'root', path)

    @contextmanager
    def _buffer(self, token, nonce, create):
        leaf = fingerprint(self.storage, self.service, token, digest(nonce))
        try:
            with _parent(self.root / leaf) as (directory, name):
                info = os.fstat(directory)
                require(info.st_uid == os.geteuid() and not info.st_mode & 0o077, 403, 'unsafe_exchange')
                flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
                if create:
                    flags |= os.O_CREAT | os.O_EXCL
                else:
                    _check(os.stat(name, dir_fd=directory, follow_symlinks=False))
                fd = os.open(name, flags, 0o600, dir_fd=directory)
                with os.fdopen(fd, 'r+b') as stream:
                    original = os.fstat(fd)
                    _check(original)
                    try:
                        yield stream
                    finally:
                        current = os.stat(name, dir_fd=directory, follow_symlinks=False)
                        _check(current)
                        require(os.path.samestat(original, current), 409, 'segment_changed')
                        if create:
                            os.unlink(name, dir_fd=directory)
        except OSError as exc:
            # A missing mount is a transport fault. Unsafe paths and permission
            # errors are security faults and must not trigger a route change.
            if exc.errno in (errno.ENOENT, errno.ESTALE, errno.ENOSPC, errno.EROFS):
                raise Problem(503, 'exchange_unavailable') from None
            raise Problem(403, 'unsafe_exchange') from None

    def transfer(self, client, action, params, block):
        nonce = secrets.token_hex(32)
        body = dict(op=action, params=params, nonce=nonce, storage=self.storage)
        with self._buffer(client.io.token, nonce, True) as stream:
            if action == 'part':
                body['sha256'] = _write(stream, block)
            reply = client._request('exchange', body)
            return _read(stream, reply['sha256']) if action == 'read' else reply

    def handle(self, access, body):
        require(access.worker and self.service == access.store.service_id and isinstance(body, dict)
                and body.get('storage') == self.storage, 403, 'wrong_exchange')
        action, params = body.get('op'), body.get('params')
        require(action in ('read', 'part') and isinstance(params, dict))
        require(set(body) == {'op', 'params', 'nonce', 'storage'} | ({'sha256'} if action == 'part' else set()))
        if action == 'read':
            data = access.invoke('read', params)
            with self._buffer(access.worker, body['nonce'], False) as stream:
                require(os.fstat(stream.fileno()).st_size == 0, 409, 'segment_changed')
                return {'sha256': _write(stream, data)}
        access.invoke('part', params, preview=True)
        with self._buffer(access.worker, body['nonce'], False) as stream:
            data = _read(stream, body['sha256'])
        return access.invoke('part', params, data)


def _check(info):
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.geteuid()
            and stat.S_IMODE(info.st_mode) == 0o600 and info.st_size <= SEGMENT, 403, 'unsafe_exchange')
