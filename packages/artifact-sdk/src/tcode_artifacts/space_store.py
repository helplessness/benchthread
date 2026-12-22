"""Private staging and atomic publication inside the existing per-owner Artifact store."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from uuid import uuid4

from . import integrity
from .client import _open_file
from .space import (MAX_MEMBERS, SEGMENT, Problem, digest, encode, fingerprint, key, manifest,
                    name, number, object_ref, require)

# One SQLite commit makes all members visible to both the SDK and the v1 reader.
# Unpublished files are never registered in 'files'. Retired bytes remain charged
# and inventoried until an operator can prove they can be collected.
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS space_transfers (
       id TEXT PRIMARY KEY, binding TEXT NOT NULL, channel TEXT NOT NULL, job TEXT NOT NULL,
       object_id TEXT UNIQUE NOT NULL, title TEXT NOT NULL, size INTEGER NOT NULL,
       manifest TEXT NOT NULL, state TEXT NOT NULL, created INTEGER NOT NULL)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS space_name ON space_transfers(title)
       WHERE state IN ('receiving','sealed')""",
    """CREATE TABLE IF NOT EXISTS space_parts (
       transfer TEXT REFERENCES space_transfers(id), idx INTEGER NOT NULL,
       artifact TEXT UNIQUE NOT NULL, received INTEGER NOT NULL, PRIMARY KEY(transfer,idx))""",
    """CREATE TABLE IF NOT EXISTS space_pins (
       holder TEXT NOT NULL, object_id TEXT NOT NULL, PRIMARY KEY(holder,object_id))""",
    """CREATE TABLE IF NOT EXISTS space_reservations (
       job TEXT PRIMARY KEY, bytes INTEGER NOT NULL, slots INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS space_jobs (
       id TEXT PRIMARY KEY, binding TEXT NOT NULL, request TEXT NOT NULL, state TEXT NOT NULL,
       credential TEXT UNIQUE, expires INTEGER NOT NULL, publication TEXT, result TEXT)""",
)


def prepare(store):
    with store._connection(write=True) as db:
        for ddl in SCHEMA:
            db.execute(ddl)


def inspect_transfers(db, root, blobs):
    """Read-only restart guard. Known interrupted transfers are resumable, unknown blobs are not."""
    staged = set()
    for tid, state, raw, size in db.execute('SELECT id,state,manifest,size FROM space_transfers'):
        integrity.check(state in {'sealed', 'deleted', 'receiving', 'quarantined', 'abandoned'})
        data = json.loads(raw)
        try:
            integrity.check(manifest(data) == size and digest(tid))
        except Problem as exc:
            raise ValueError('invalid transfer manifest') from exc
        items = data['files']
        parts = db.execute('SELECT idx,artifact,received FROM space_parts WHERE transfer=? ORDER BY idx',
                           (tid,)).fetchall()
        integrity.check(len(parts) == len(items))
        for n, (idx, aid, received) in enumerate(parts):
            item = items[n]
            integrity.check(idx == n and re.fullmatch('art-[0-9a-f]{32}', aid)
                            and 0 <= received <= item['size'])
            if state == 'sealed':
                integrity.check(blobs.get(aid) == (item['size'], item['sha256']) and received == item['size'])
                continue
            integrity.check(aid not in blobs)
            path = root / aid
            if not os.path.lexists(path):
                integrity.check(not received)
                continue
            staged.add(aid)
            size = integrity.regular(path).st_size
            integrity.check(received <= size <= item['size'])
            # A complete but unsealed upload is still untrusted input. Its
            # checksum is decided by seal(), never by restarting the owner.
            if state == 'deleted' and received == item['size']:
                integrity.check_file(path, size, item['sha256'])
    return staged


def reference(store, row):
    data = json.loads(row['manifest'])
    return object_ref(store.service_id, row['binding'], data, row['object_id'])


def find(store, db, binding, ref):
    require(isinstance(ref, dict))
    identifier = key(ref.get('artifact_id') or ref.get('bundle_id'))
    row = db.execute("SELECT * FROM space_transfers WHERE object_id=? AND binding=? AND state='sealed'",
                     (identifier, binding)).fetchone()
    require(row and ref == reference(store, row), 404, 'object_unavailable')
    return row


def summary(store, row):
    data = json.loads(row['manifest'])
    return dict(object_id=row['object_id'], name=data['name'], size=row['size'],
                count=len(data['files']), ref=reference(store, row), state=row['state'])


def receipt(store, db, row):
    if row['state'] == 'sealed':
        members = [r[0] for r in db.execute(
            'SELECT artifact FROM space_parts WHERE transfer=? ORDER BY idx', (row['id'],))]
        return {**summary(store, row), 'manifest': json.loads(row['manifest']), 'id': row['id'],
                'member_ids': members}
    result = dict(id=row['id'], state=row['state'])
    if row['state'] == 'receiving':
        result['received'] = [r[0] for r in db.execute(
            'SELECT received FROM space_parts WHERE transfer=? ORDER BY idx', (row['id'],))]
    return result


def reserve(store, db, binding, channel, tid, data, *, job=''):
    size = manifest(data, max_file=store.max_file_bytes)
    raw = encode(data)
    prior = db.execute('SELECT * FROM space_transfers WHERE id=?', (digest(tid),)).fetchone()
    if prior:
        require((prior['binding'], prior['channel'], prior['job']) == (binding, channel, job), 403, 'wrong_binding')
        require(prior['manifest'] == raw, 409, 'manifest_changed')
        return receipt(store, db, prior)
    count = len(data['files'])
    # All writes run under the same BEGIN IMMEDIATE, including legacy uploads.
    free, slots = capacity(store, db)
    require(size <= free and count + int(data['kind'] == 'artifact_bundle') <= slots, 507, 'quota_exceeded')
    title = data['name'].casefold()
    require(not store._legacy_path_matches(db, data['name'])
            and not db.execute('SELECT 1 FROM named_files WHERE path=?', (data['name'],)).fetchone(),
            409, 'name_conflict')
    single = data['kind'] == 'artifact'
    oid = ('art-' if single else 'bundle-') + uuid4().hex
    try:
        db.execute("INSERT INTO space_transfers VALUES (?,?,?,?,?,?,?,?,'receiving',?)",
                   (tid, binding, channel, job, oid, title, size, raw, int(time.time())))
    except sqlite3.IntegrityError as exc:
        raise Problem(409, 'name_conflict') from exc
    for i in range(count):
        aid = oid if single else 'art-' + uuid4().hex
        db.execute('INSERT INTO space_parts VALUES (?,?,?,0)', (tid, i, aid))
    return dict(id=tid, state='receiving', received=[0] * count)


def capacity(store, db, *, managed=False):
    from .server import OBJECT_LIMIT
    size, count = db.execute('SELECT coalesce(sum(size),0),count(*) FROM files').fetchone()
    count += db.execute('SELECT count(*) FROM bundles').fetchone()[0]
    if managed or db.execute("SELECT 1 FROM sqlite_master WHERE name='space_transfers'").fetchone():
        for extra, raw, state, tid in db.execute("SELECT size,manifest,state,id FROM space_transfers WHERE state<>'sealed'"):
            data = json.loads(raw)
            if state == 'receiving':
                size += extra
                count += len(data['files']) + int(data['kind'] == 'artifact_bundle')
            else:
                # Quarantine/cancellation releases unused space, never hides bytes already on disk.
                for (aid,) in db.execute('SELECT artifact FROM space_parts WHERE transfer=?', (tid,)):
                    path = store.root / aid
                    if os.path.lexists(path):
                        size += integrity.regular(path).st_size
                count += 1
    if managed or db.execute("SELECT 1 FROM sqlite_master WHERE name='space_reservations'").fetchone():
        held, reserved = db.execute('SELECT coalesce(sum(bytes),0),coalesce(sum(slots),0) FROM space_reservations').fetchone()
        size += held
        count += reserved
    return store.max_store_bytes - size, OBJECT_LIMIT - count


def part(db, row, index):
    item = db.execute('SELECT * FROM space_parts WHERE transfer=? AND idx=?',
                      (row['id'], number(index, MAX_MEMBERS-1))).fetchone()
    require(item, 404, 'missing_member')
    return item, json.loads(row['manifest'])['files'][index]


def append(store, db, row, payload, chunk, check):
    require(row['state'] == 'receiving', 409, 'transfer_closed')
    item, descriptor = part(db, row, payload.get('index'))
    offset = number(payload.get('offset'))
    require(offset == item['received'], 409, 'offset_changed')
    require(0 < len(chunk) <= SEGMENT and offset + len(chunk) <= descriptor['size'], 413, 'too_large')
    path = store.root / item['artifact']
    flags = os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    present = os.path.lexists(path)
    if present:
        previous = integrity.regular(path)
        require(offset <= previous.st_size <= descriptor['size'], 409, 'size_changed')
    else:
        require(not offset, 409, 'missing_part')
        flags |= os.O_CREAT | os.O_EXCL
    check()
    with os.fdopen(os.open(path, flags, 0o600), 'wb') as out:
        actual = os.fstat(out.fileno())
        require(stat.S_ISREG(actual.st_mode) and actual.st_nlink == 1 and
                (not present or os.path.samestat(previous, actual)), 409, 'invalid_object')
        # A crash between fsync and COMMIT can leave an unacknowledged tail.
        out.seek(offset)
        out.write(chunk)
        out.truncate()
        out.flush()
        os.fsync(out.fileno())
    if not present:
        sync_root(store.root)
    new = offset + len(chunk)
    db.execute('UPDATE space_parts SET received=? WHERE transfer=? AND idx=?',
               (new, row['id'], item['idx']))
    return {'id': row['id'], 'received': new}


def sync_root(path):
    if os.name == 'posix':
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def seal(store, db, row, check):
    if row['state'] == 'sealed':
        return receipt(store, db, row)
    require(row['state'] == 'receiving', 409, 'transfer_closed')
    tid = row['id']
    data = json.loads(row['manifest'])
    parts = db.execute('SELECT * FROM space_parts WHERE transfer=? ORDER BY idx', (tid,)).fetchall()
    require(len(parts) == len(data['files']) and all(p['received'] == f['size']
            for p, f in zip(parts, data['files'])), 409, 'incomplete')
    bundle = row['object_id'] if data['kind'] == 'artifact_bundle' else None
    for item, desc in zip(parts, data['files']):
        path = store.root / item['artifact']
        if desc['size'] == 0 and not os.path.lexists(path):
            with path.open('xb') as f:
                os.fsync(f.fileno())
        try:
            integrity.check_file(path, desc['size'], desc['sha256'])
        except (OSError, ValueError):
            db.execute("UPDATE space_transfers SET state='quarantined' WHERE id=?", (tid,))
            return {'id': tid, 'state': 'quarantined', 'reason': 'digest_mismatch'}
    require(not store._legacy_path_matches(db, data['name']) and not db.execute(
        'SELECT 1 FROM named_files WHERE path=?', (data['name'],)).fetchone(), 409, 'name_conflict')
    sync_root(store.root)
    check()
    if bundle:
        db.execute('INSERT INTO bundles VALUES (?,1)', (bundle,))
    for item, desc in zip(parts, data['files']):
        rel = desc['relative_path']
        db.execute('INSERT INTO files VALUES (?,?,?,?,?,?)',
                   (item['artifact'], rel.split('/')[-1], desc['size'], desc['sha256'], bundle,
                    rel if bundle else None))
    db.execute("UPDATE space_transfers SET state='sealed' WHERE id=?", (tid,))
    return receipt(store, db, db.execute('SELECT * FROM space_transfers WHERE id=?', (tid,)).fetchone())


def read_segment(store, db, row, payload):
    member, spec = part(db, row, payload.get('index'))
    return read_bytes(store, member['artifact'], spec, payload)


def read_bytes(store, aid, spec, payload):
    offset = number(payload.get('offset'))
    require(offset < spec['size'] or not offset and not spec['size'])
    path = store.root / aid
    info = integrity.regular(path)
    require(info.st_size == spec['size'], 409, 'size_changed')
    with _open_file(path) as source:
        require(os.path.samestat(info, os.fstat(source.fileno())), 409, 'invalid_object')
        source.seek(offset)
        result = source.read(SEGMENT)
        require(len(result) == min(SEGMENT, spec['size'] - offset), 409, 'size_changed')
        return result
