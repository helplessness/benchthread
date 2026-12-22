"""The same bounded HTTP protocol for independent and embedded deployments."""
import asyncio
import functools
import json
import os
import re
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

from . import integrity, space_store
from .space import ACTIONS, MAX_CONTROL, SEGMENT, Problem, fingerprint, parse_header, require
from .space_access import Access


def worker_owner(token):
    match = re.fullmatch(r'work\.([a-f0-9]{32,64})\.[a-zA-Z0-9_-]{43}', token)
    return match[1] if match else None


def observed_publication(root, service, owner, context, scope, job, authority, publication):
    """Read a previously sealed receipt. Never bootstrap a repository or open its databases writable."""
    from types import SimpleNamespace
    from .space import inspect_receipt
    root=Path(root)
    integrity.check(root.resolve()==root and re.fullmatch('[0-9a-f]{64}',owner))
    marker=root/'.file-service'
    integrity.check(integrity.regular(marker).st_size<=64 and marker.read_text('ascii')==service)
    def inspect(directory, namespace, read):
        path=directory/'artifacts.sqlite3'
        integrity.check(path.resolve()==path)
        stamp=integrity.stamp(path)
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
            db.row_factory=sqlite3.Row
            db.execute('BEGIN')
            integrity.check([r[0] for r in db.execute('SELECT id FROM identity')]==[service]
                            and [r[0] for r in db.execute('SELECT owner FROM storage_namespace')]==[namespace])
            data=read(db)
            integrity.check(stamp==integrity.stamp(path))
            return data

    def identity(db):
        found=db.execute('SELECT context FROM file_owners WHERE id=?',(owner,)).fetchone()
        integrity.check(found and found[0]==context)

    def receipt(db):
        row=db.execute("""SELECT t.* FROM space_transfers t JOIN space_jobs j ON t.job=j.id
                           WHERE t.id=? AND t.binding=? AND t.state='sealed' AND j.id=?
                           AND j.publication=t.id AND j.binding=? AND j.state='published'""",
                       (publication,scope,job,authority)).fetchone()
        integrity.check(row)
        value=space_store.receipt(SimpleNamespace(service_id=service),db,row)
        return inspect_receipt(value,service,scope)

    inspect(root/'service','',identity)
    return inspect(root/'owners'/owner,owner,receipt)


class Repository:
    """One service identity. Load and check an owner on demand; never run repair here."""

    def __init__(self, root, service_id, max_file, max_store, *, personal=False):
        from .server import _Store
        self.root = Path(root).expanduser()
        self.root.mkdir(mode=0o700, exist_ok=True, parents=True)
        integrity.check(not self.root.is_symlink() and (os.name != 'posix' or
                        self.root.stat().st_uid == os.geteuid() and not self.root.stat().st_mode & 0o077))
        server = self.root / ('.personal-service' if personal else 'service')
        self.people = self.root / ('.personal-files' if personal else 'owners')
        integrity.check(not self.people.is_symlink())
        marker = self.root / '.file-service'
        if os.path.lexists(marker):
            integrity.check(integrity.regular(marker).st_size <= 64)
        if server.exists() or self.people.exists() or marker.exists():
            integrity.check((server / 'artifacts.sqlite3').is_file())
        self.identity = _Store(server, service_id, max_file, max_store)
        self.service_id = self.identity.service_id
        if marker.exists():
            integrity.check(marker.read_text('ascii') == self.service_id)
        else:
            with marker.open('x', encoding='ascii') as out:
                out.write(self.service_id)
                out.flush()
                os.fsync(out.fileno())
        with self.identity._connection(write=True) as db:
            db.execute('CREATE TABLE IF NOT EXISTS file_owners (id TEXT PRIMARY KEY, context TEXT NOT NULL)')
        self._lock = threading.Lock()
        self._lookup = functools.lru_cache(maxsize=64)(self._load)

    def _load(self, owner, context):
        from .server import _Store
        path = self.people / owner
        integrity.check(not self.people.is_symlink() and not path.is_symlink())
        with self.identity._connection(write=True) as db:
            known = db.execute('SELECT context FROM file_owners WHERE id=?', (owner,)).fetchone()
            if known or path.exists():
                integrity.check((path / 'artifacts.sqlite3').is_file())
            if known:
                integrity.check(known[0] == context)
            store = _Store(path, self.service_id, self.identity.max_file_bytes,
                           self.identity.max_store_bytes, owner=owner)
            space_store.prepare(store)
            if not known:
                db.execute('INSERT INTO file_owners VALUES (?,?)', (owner, context))
        return store

    def store(self, owner, context='', *, create=True):
        require(isinstance(owner, str) and re.fullmatch('[a-f0-9]{32,64}', owner), 403)
        with self._lock:
            integrity.check(integrity.stamp(self.identity.db) == self.identity._inode)
            if not create:
                require(self.context(owner) == context, 403, 'unknown_owner')
            # Owner and delegate must share the same checked handle, including
            # when the first worker arrives during a write transaction.
            return self._lookup(owner, context)

    def context(self, owner):
        with self.identity._connection() as db:
            row = db.execute('SELECT context FROM file_owners WHERE id=?', (owner,)).fetchone()
            require(row, 403, 'unknown_owner')
            return row[0]


def personal_access(repo, tokens, credential):
    delegated = worker_owner(credential)
    owner = delegated or tokens.owner(credential)
    require(owner, 401, 'credential_expired')

    return _owner_access(repo, tokens, owner, credential=credential, delegated=bool(delegated))


def _owner_access(repo, tokens, owner, *, credential=None, delegated=False):
    # An embedded scheduler may resume an existing grant by owner/id after
    # restart. The grant must still match this exact account generation.
    from .space_access import token_hash

    def credential_hash():
        with closing(sqlite3.connect(tokens._uri, uri=True)) as db:
            row = db.execute('SELECT digest FROM users WHERE owner=?', (owner,)).fetchone()
        require(row and row[0], 403, 'authorization_revoked')
        return row[0]

    auth = credential_hash()
    require(credential is None or delegated or token_hash(credential) == auth, 403, 'authorization_revoked')
    scope = fingerprint(repo.service_id, owner)
    def check():
        require(credential_hash() == auth, 403, 'authorization_revoked')
    return Access(repo.store(owner, create=credential is not None and not delegated), scope=scope, authority=fingerprint(scope, auth),
                  channel=auth, worker=credential if delegated else '', check=check)


def error(problem):
    from starlette.responses import JSONResponse
    return JSONResponse({'detail': str(problem)}, problem.status, headers={'Cache-Control': 'no-store'})


async def respond(request, action, resolve, *, exchange=None):
    """Authenticate before consuming a segment and again inside the commit."""
    from starlette.responses import JSONResponse, Response
    try:
        require(request.method == 'POST' and not request.url.query
                and (action in ACTIONS or action == 'exchange' and exchange is not None), 404)
        access = await asyncio.to_thread(resolve)
        headers = request.headers
        part = action == 'part'
        expected = 'application/octet-stream' if part else 'application/json'
        require(headers.get('content-type', '').split(';')[0].strip() == expected, 415, 'unsupported_type')
        limit = SEGMENT if part else MAX_CONTROL
        length = headers.get('content-length', '')
        require(len(headers.getlist('content-length')) == 1 and re.fullmatch('[0-9]{1,8}', length)
                and 0 < int(length) <= limit and 'content-encoding' not in headers, 413, 'too_large')
        if part:
            require(len(headers.getlist('x-artifact-part')) == 1)
            meta = parse_header(headers['x-artifact-part'])
            await asyncio.to_thread(access.invoke, action, meta, preview=True)
        buf = bytearray()
        async for block in request.stream():
            require(len(block) + len(buf) <= int(length), 413, 'too_large')
            buf.extend(block)
        require(len(buf) == int(length))
        if not part:
            try:
                meta = json.loads(buf.decode('utf-8'))
            except (ValueError, RecursionError):
                raise Problem(400, 'invalid_request') from None
        if action == 'exchange':
            result = await asyncio.to_thread(exchange.handle, access, meta)
        else:
            result = await asyncio.to_thread(access.invoke, action, meta, buf if part else b'')
            if action == 'open' and exchange and access.worker and exchange.service == access.store.service_id:
                result['exchange'] = exchange.storage
        guard = {'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'}
        if action == 'read':
            guard['Content-Disposition'] = 'attachment; filename="member.bin"'
            return Response(result, headers=guard, media_type='application/octet-stream')
        return JSONResponse(result, headers=guard)
    except Problem as exc:
        return error(exc)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, OverflowError):
        return error(Problem(503, 'storage_unavailable'))
