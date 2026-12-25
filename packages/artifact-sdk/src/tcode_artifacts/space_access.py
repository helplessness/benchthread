"""Current personal authority, fixed-version task leases and idempotent publication."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import secrets
import time

from . import integrity, space_store as objects
from .space import (ACTIONS, PERSONAL, WORKER, Problem, digest, encode, fingerprint, key, manifest,
                    name, number, object_ref, require)


def token_hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _legacy_input(store, db, ref, scope):
    """Pin a pre-existing v1 input only within the current personal namespace."""
    require(isinstance(ref, dict) and ref.get('service_id') == store.service_id, 403, 'wrong_binding')
    single = ref.get('kind') == 'artifact'
    field = 'artifact_id' if single else 'bundle_id'
    require(single or ref.get('kind') == 'artifact_bundle')
    oid = key(ref.get(field))
    require(ref.keys() == {'service_id', 'kind', field})
    # A managed input always needs its scope and exact version.
    require(not db.execute('SELECT 1 FROM space_parts p JOIN space_transfers t ON p.transfer=t.id '
                           'WHERE p.artifact=? OR t.object_id=?', (oid, oid)).fetchone(), 403, 'version_required')
    if single:
        items = db.execute('SELECT artifact_id,filename AS relative_path,size,sha256 FROM files '
                           'WHERE artifact_id=? AND bundle_id IS NULL', (oid,)).fetchall()
    else:
        items = db.execute('SELECT f.artifact_id,f.relative_path,f.size,f.sha256 FROM files f '
                           'JOIN bundles b ON b.id=f.bundle_id WHERE b.id=? AND b.ready=1 '
                           'ORDER BY f.relative_path', (oid,)).fetchall()
    require(items, 404, 'object_unavailable')
    data = dict(kind=ref['kind'], name=items[0]['relative_path'] if single else oid,
                files=[dict(relative_path=x[1], size=x[2], sha256=x[3]) for x in items])
    total = manifest(data, max_file=store.max_file_bytes)
    return dict(ref=object_ref(store.service_id, scope, data, oid), manifest=data,
                count=len(items), size=total, object_id=oid, state='sealed'), items


class Access:
    """An authenticated request, not a persistent client or process-wide selection."""

    def __init__(self, store, *, scope, authority, channel, check, permissions=ACTIONS, worker='', check_job=None,
                 check_object=None, check_publication=None):
        self.store, self.scope = store, digest(scope)
        self.authority = digest(authority)
        self.check, self.worker, self.permissions = check, worker, permissions
        self.binding = fingerprint(scope, authority, channel)
        self.grant = None
        self.check_job = check_job
        self.check_object = check_object
        self.check_publication = check_publication

    def _job(self, db, jid):
        row = db.execute('SELECT * FROM space_jobs WHERE id=? AND binding=?',
                         (digest(jid), self.authority)).fetchone()
        require(row, 403, 'grant_revoked')
        return row

    def _check_worker(self, db, action):
        self.check()
        if self.worker:
            row = db.execute('SELECT * FROM space_jobs WHERE credential=? AND binding=?',
                             (token_hash(self.worker), self.authority)).fetchone()
            readable = ('reading', 'computed', 'publishing', 'published', 'completed') if action in ('open', 'job') else ('reading', 'computed', 'publishing')
            require(row and row['state'] in readable
                    and row['expires'] > time.time(), 403, 'grant_revoked')
            if self.check_job:
                self.check_job(json.loads(row['request'])['execution'], row['id'])
            self.grant = row

    def _issue(self, db, row):
        require(row['state'] in ('reading', 'computed', 'publishing'), 409, 'grant_closed')
        credential = 'work.' + self.store.owner + '.' + secrets.token_urlsafe(32)
        expiry = int(time.time()) + 900
        db.execute('UPDATE space_jobs SET credential=?,expires=? WHERE id=?',
                   (token_hash(credential), expiry, row['id']))
        return {'id': row['id'], 'credential': credential, 'expires': expiry, 'state': row['state']}

    def _authorize(self, db, row):
        if self.check_object:
            self.check_object(row, self.binding)
        if row['job'] and self.check_publication:
            job = db.execute("SELECT request,publication,state,binding FROM space_jobs WHERE id=?",
                             (row['job'],)).fetchone()
            require(job and job['state'] == 'published' and job['publication'] == row['id']
                    and job['binding'] == row['channel'], 404, 'object_unavailable')
            self.check_publication(json.loads(job['request'])['execution'], row, objects.reference(self.store, row))

    def _visible(self, db, row):
        try:
            self._authorize(db, row)
            return True
        except Problem as exc:
            if exc.status not in (403, 404):
                raise
            return False

    def _input(self, db, ref):
        if isinstance(ref, dict) and 'space_id' not in ref:
            require(not self.check_object, 403, "input_denied")
            return _legacy_input(self.store, db, ref, self.scope)[0]
        row = objects.find(self.store, db, self.scope, ref)
        self._authorize(db, row)
        return objects.receipt(self.store, db, row)

    def _delegate(self, db, body):
        inputs, output = body.get('inputs'), body.get('output')
        require(isinstance(inputs, list) and len(inputs) <= 64 and (inputs or output))
        execution, attempt = key(body.get('execution')), number(body.get('attempt'), 2**31-1)
        require(attempt > 0 and set(body) == {'execution', 'attempt', 'inputs', 'output'})
        if output is not None:
            require(isinstance(output, dict) and set(output) == {'name', 'version', 'kind'})
            name(output['name'], leaf=True)
            key(output['version'])
            require(output['kind'] in ('artifact', 'artifact_bundle'))
        jid = fingerprint(self.scope, execution, attempt)
        # Scope the original operation before issuing any credential.
        previous = db.execute('SELECT * FROM space_jobs WHERE id=?', (jid,)).fetchone()
        pinned = [self._input(db, ref) for ref in inputs]
        request = encode({**body, 'versions': [x['ref']['version'] for x in pinned]})
        if previous:
            require(previous['binding'] == self.authority and previous['request'] == request,
                    409, 'grant_conflict')
            # A replay cannot silently rotate a worker out from under an active run.
            return self._status(db, previous)
        publication = fingerprint(self.scope, execution, attempt, output['name'], output['version']) if output else None
        db.execute("INSERT INTO space_jobs VALUES (?,?,?,'reading',NULL,0,?,NULL)",
                   (jid, self.authority, request, publication))
        for record in pinned:
            db.execute('INSERT OR IGNORE INTO space_pins VALUES (?,?)', ('task:' + jid, record['object_id']))
        return self._issue(db, self._job(db, jid))

    def _join_job(self, db):
        """Participate in a trusted local owner's open SQLite transaction.

        Only on one filesystem with rollback journals and full sync. Nothing
        passed over HTTP can choose either database or perform an attachment.
        """
        require(not self.worker and 'delegate' in self.permissions, 403, 'permission_denied')
        self.check()
        roots = list(db.execute('PRAGMA database_list'))
        require(db.in_transaction and len(roots) == 1 and roots[0][1] == 'main'
                and roots[0][2], 503, 'storage_unavailable')
        file = self.store.db
        require(file.resolve() == file and integrity.stamp(file) == self.store._inode and
                Path(roots[0][2]).stat().st_dev == file.stat().st_dev, 503, 'storage_unavailable')
        db.execute('ATTACH DATABASE ? AS task_files', (file.as_uri() + '?mode=rw',))
        for schema in ('main', 'task_files'):
            require(db.execute(f'PRAGMA {schema}.journal_mode').fetchone()[0] in ('delete', 'truncate', 'persist')
                    and db.execute(f'PRAGMA {schema}.synchronous').fetchone()[0] >= 2,
                    503, 'unsafe_transaction')
        # Reuse existing SDK statements only with disjoint table namespaces.
        require(not db.execute("""SELECT 1 FROM main.sqlite_schema a JOIN task_files.sqlite_schema b
                     ON a.name=b.name COLLATE NOCASE WHERE a.type IN ('table','view')
                      AND b.type IN ('table','view') AND a.name NOT LIKE 'sqlite_%'""").fetchone(),
                503, 'unsafe_transaction')

    def reserve_job(self, db, *, execution, inputs, output, max_bytes, max_objects):
        """Reserve inputs and publication space atomically with site acceptance."""
        self._join_job(db)
        job = self._delegate(db, dict(execution=execution, attempt=1, inputs=inputs, output=output))
        jid = job['id']
        if output is None:
            # An input-only job pins its inputs, but cannot allocate a publication.
            require(max_bytes == max_objects == 0 and job['state'] == 'reading',
                    409, 'reservation_changed')
            if 'credential' in job:
                db.execute('UPDATE space_jobs SET credential=NULL,expires=0 WHERE id=?', (jid,))
        elif 'credential' in job:
            free, slots = objects.capacity(self.store, db, managed=True)
            require(0 < max_bytes <= free and 0 < max_objects <= slots, 507, 'quota_exceeded')
            db.execute('INSERT INTO space_reservations VALUES (?,?,?)', (jid, max_bytes, max_objects))
            db.execute('UPDATE space_jobs SET credential=NULL,expires=0 WHERE id=?', (jid,))
        else:
            held = db.execute('SELECT bytes,slots FROM space_reservations WHERE job=?', (jid,)).fetchone()
            require(held and tuple(held)==(max_bytes,max_objects) and job['state']=='reading',
                    409, 'reservation_changed')
        self.check()
        return jid

    def release_job(self, db, jid):
        """Release only a verified cancelled/failed job with the local final decision."""
        self._join_job(db)
        self._revoke(db, self._job(db, jid))
        self.check()

    def _status(self, db, row):
        result = dict(id=row['id'], state=row['state'], publication=row['publication'])
        if row['publication'] and row['state'] in ('publishing', 'published'):
            result['transfer'] = objects.receipt(self.store, db, self._transfer(db, row['publication'], row))
        return result

    def _transfer(self, db, tid, job=None):
        row = db.execute('SELECT * FROM space_transfers WHERE id=? AND binding=?',
                         (digest(tid), self.scope)).fetchone()
        require(row, 404, 'transfer_not_found')
        grant = job or self.grant
        if grant:
            require(grant['publication'] == tid and row['job'] == grant['id']
                    and row['channel'] == self.authority, 403, 'wrong_grant')
        else:
            require(not row['job'] and row['channel'] == self.binding, 403, 'wrong_binding')
        return row

    def _end(self, db, data, *, finish=False):
        row = self.grant
        request = json.loads(row['request'])
        out = request['output']
        if out is None:
            require(data is None)
            db.execute("UPDATE space_jobs SET state='completed' WHERE id=?", (row['id'],))
        else:
            manifest(data, max_file=self.store.max_file_bytes)
            require(data['name'] == out['name'] and data['kind'] == out['kind'], 403, 'output_denied')
            if row['result'] and row['result'] != encode(data):
                raise Problem(409, 'manifest_changed')
            if finish:
                if row['state'] == 'reading':
                    db.execute("UPDATE space_jobs SET state='computed',result=? WHERE id=?", (encode(data), row['id']))
            else:
                held = db.execute('SELECT bytes,slots FROM space_reservations WHERE job=?', (row['id'],)).fetchone()
                if held:
                    require(sum(x['size'] for x in data['files']) <= held[0] and
                            len(data['files']) + int(data['kind']=='artifact_bundle') <= held[1], 507, 'quota_exceeded')
                    db.execute('DELETE FROM space_reservations WHERE job=?', (row['id'],))
                objects.reserve(self.store, db, self.scope, self.authority, row['publication'], data, job=row['id'])
                db.execute("UPDATE space_jobs SET state='publishing',result=? WHERE id=?", (encode(data), row['id']))
        db.execute('DELETE FROM space_pins WHERE holder=?', ('task:' + row['id'],))
        return self._status(db, self._job(db, row['id']))

    def _revoke(self, db, job):
        if job['state'] in ('reading', 'computed', 'publishing'):
            db.execute('DELETE FROM space_reservations WHERE job=?', (job['id'],))
            db.execute("UPDATE space_jobs SET state='revoked',credential=NULL WHERE id=?", (job['id'],))
            db.execute("UPDATE space_transfers SET state='quarantined' WHERE job=? AND state='receiving'", (job['id'],))
            db.execute('DELETE FROM space_pins WHERE holder=?', ('task:' + job['id'],))
        return self._status(db, self._job(db, job['id']))

    def _read(self, db, action, payload):
        ref = payload.get('ref')
        if self.grant:
            job = self.grant
            req = json.loads(job['request'])
            require(job['state'] == 'reading' and ref in req['inputs'], 403, 'input_denied')
            if 'space_id' not in ref:
                info, rows = _legacy_input(self.store, db, ref, self.scope)
                require(info['ref']['version'] == req['versions'][req['inputs'].index(ref)], 409, 'input_changed')
                if action in ('stat', 'verify'):
                    return info
                i = number(payload.get('index'))
                require(i < len(rows))
                return objects.read_bytes(self.store, rows[i]['artifact_id'], rows[i], payload)
        row = objects.find(self.store, db, self.scope, ref)
        self._authorize(db, row)
        if action in ('stat', 'verify'):
            return objects.receipt(self.store, db, row)
        segment = objects.read_segment(self.store, db, row, payload)
        if row['job'] and self.check_publication:
            # The source tool can be revoked independently during file I/O.
            self._authorize(db, row)
        return segment

    def _run(self, db, action, body, chunk):
        if action == 'open':
            return {'service_id': self.store.service_id, 'space_id': self.scope,
                    'binding': self.binding, 'limit': self.store.max_file_bytes,
                    'actions': sorted(WORKER if self.worker else self.permissions)}
        if action == 'list':
            offset = number(body.get('offset', 0))
            if 'name' in body:
                # Same list permission, owner scope and visibility as the paged
                # list. An unsealed reservation is never a reusable attachment.
                title = name(body['name'], leaf=True).casefold()
                require(offset == 0)
                row = db.execute("SELECT * FROM space_transfers WHERE binding=? AND state='sealed' "
                                 "AND title=?", (self.scope, title)).fetchone()
                return {'entries': [objects.summary(self.store, row)] if row and self._visible(db, row) else [], 'next': None}
            rows = db.execute("SELECT * FROM space_transfers WHERE binding=? AND state='sealed' "
                              'ORDER BY rowid DESC LIMIT 51 OFFSET ?', (self.scope, offset)).fetchall()
            return {'entries': [objects.summary(self.store, row) for row in rows[:50] if self._visible(db, row)],
                    'next': offset + 50 if len(rows) > 50 else None}
        if action in ('stat', 'read', 'verify'):
            info = self._read(db, action, body)
            return {'valid': True} if action == 'verify' else info
        if action == 'delegate':
            return self._delegate(db, body)
        if action in ('finish', 'complete'):
            require(self.grant and set(body) == {'manifest'}, 403, 'worker_required')
            return self._end(db, body['manifest'], finish=action == 'finish')
        if action in ('job', 'rotate', 'revoke'):
            job = self.grant or self._job(db, body.get('id'))
            require(not self.grant or body.get('id', job['id']) == job['id'], 403)
            if action == 'job':
                return self._status(db, job)
            if action == 'rotate':
                return self._issue(db, job)
            if body.get('only_uncomputed'):
                # Check and release within the same transaction. A racing publish
                # must never be revoked by a stale negative receipt.
                require(job['state'] in ('reading', 'revoked'), 409, 'grant_not_reading')
            return self._revoke(db, job)
        if action in ('pin', 'release', 'delete'):
            row = objects.find(self.store, db, self.scope, body.get('ref'))
            self._authorize(db, row)
            oid = row['object_id']
            if action in ('pin', 'release'):
                holder = 'ref:' + key(body.get('holder'))
                db.execute('INSERT OR IGNORE INTO space_pins VALUES (?,?)' if action == 'pin' else
                           'DELETE FROM space_pins WHERE holder=? AND object_id=?', (holder, oid))
                return {'pinned': action == 'pin'}
            require(not db.execute('SELECT 1 FROM space_pins WHERE object_id=?', (oid,)).fetchone(),
                    409, 'object_in_use')
            # Logical deletion also withdraws v1 access. No automatic physical cleanup.
            db.execute('DELETE FROM files WHERE artifact_id=? OR bundle_id=?', (oid, oid))
            db.execute('DELETE FROM bundles WHERE id=?', (oid,))
            db.execute("UPDATE space_transfers SET state='deleted' WHERE id=?", (row['id'],))
            return {'state': 'deleted'}
        if action == 'reserve':
            return objects.reserve(self.store, db, self.scope, self.binding, body.get('id'), body.get('manifest'))
        row = self._transfer(db, body.get('id'))
        if action == 'receipt':
            return objects.receipt(self.store, db, row)
        if action == 'abandon':
            require(row['state'] == 'receiving', 409, 'transfer_closed')
            db.execute("UPDATE space_transfers SET state='abandoned' WHERE id=?", (row['id'],))
            return {'state': 'abandoned'}
        if action == 'part':
            return objects.append(self.store, db, row, body, chunk, self.check)
        if action == 'seal':
            result = objects.seal(self.store, db, row, self.check)
            if self.grant:
                status = 'published' if result['state'] == 'sealed' else 'quarantined'
                db.execute('UPDATE space_jobs SET state=? WHERE id=?', (status, self.grant['id']))
            return result
        raise Problem(404, 'unsupported_action')

    def invoke(self, action, payload, chunk=b'', *, preview=False):
        require(action in ACTIONS and isinstance(payload, dict))
        require(action in (WORKER if self.worker else self.permissions), 403, 'permission_denied')
        require(action == 'open' or payload.get('binding') == self.binding, 409, 'binding_changed')
        params = {k: v for k, v in payload.items() if k != 'binding'}
        write = action not in ('open', 'stat', 'list', 'receipt', 'job', 'read', 'verify')
        with self.store._connection(write=write and not preview) as db:
            self._check_worker(db, action)
            if preview:
                row = self._transfer(db, params.get('id'))
                require(action == 'part' and row['state'] == 'receiving', 409, 'transfer_closed')
                part, desc = objects.part(db, row, params.get('index'))
                require(part['received'] == params.get('offset') < desc['size'], 409, 'offset_changed')
                return
            result = self._run(db, action, params, chunk)
            self.check()
            if self.grant:
                require(self.grant['expires'] > time.time(), 403, 'grant_revoked')
        return result
