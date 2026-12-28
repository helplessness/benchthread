"""Bounded SDK client. Metadata reads never create a destination or fetch a body."""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from contextlib import contextmanager
from pathlib import Path

import httpx

from .client import _identity, _local_path, _open_file, _parent, _scan_files, direct_tls
from .space import (ACTIONS, MAX_CONTROL, MAX_MEMBERS, PREFIX, SEGMENT, Problem, digest,
                    encode, inspect_receipt, manifest, name, number, part_header, require)


def describe_file(path, relative, limit, expected=None):
    name(relative)
    with _open_file(_local_path(path)) as f:
        info = os.fstat(f.fileno())
        require(info.st_size <= limit, 413, 'too_large')
        require(not expected or _identity(info) == _identity(expected), 409, 'input_changed')
        h = hashlib.sha256()
        size = 0
        while data := f.read(SEGMENT):
            size += len(data)
            require(size <= info.st_size, 409, 'input_changed')
            h.update(data)
        require(size == info.st_size and _identity(info) == _identity(os.fstat(f.fileno())), 409, 'input_changed')
    return {'relative_path': relative, 'size': size, 'sha256': h.hexdigest()}


def describe(source, *, title=None, limit=500 * 1024**2):
    path = _local_path(source)
    label = name(title or path.name, leaf=True)
    require(not path.is_symlink(), 400, 'invalid_path')
    if path.is_dir():
        kind, items, total = 'artifact_bundle', [], 0
        for rel, meta in _scan_files(path, max_files=MAX_MEMBERS):
            require(len(items) < MAX_MEMBERS, 413, 'too_many_members')
            item = describe_file(path / rel, rel, limit - total, meta)
            total += item['size']
            items.append(item)
        items.sort(key=lambda x: x['relative_path'])
    else:
        kind, items = 'artifact', [describe_file(path, label, limit)]
    info = {'kind': kind, 'name': label, 'files': items}
    manifest(info)
    return info


@contextmanager
def staged_file(destination, *, guard=lambda: None):
    """Publish a verified file exclusively, with the parent anchored throughout."""
    target = _local_path(destination)
    if os.name == 'nt':
        # No new Windows publication mode until native exclusive rename is tested.
        raise Problem(501, 'atomic_publish_unavailable')
    with _parent(target, create=True) as (parent, leaf):
        try:
            os.stat(leaf, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise FileExistsError(leaf)
        tmp = '.artifact-' + secrets.token_hex(20)
        fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, 'wb') as output:
                expected = os.fstat(fd)
                yield output
                output.flush()
                os.fsync(fd)
                os.fchmod(fd, 0o400)
                require(os.fstat(fd).st_nlink == 1, 409, 'target_changed')
                with _parent(target) as (current, _):
                    require(os.path.samestat(os.fstat(current), os.fstat(parent)), 409, 'target_changed')
                    guard()
                    require(os.path.samestat(expected, os.stat(tmp, dir_fd=parent, follow_symlinks=False)),
                            409, 'target_changed')
                    # Link without replacement while read-only. Restore owner editing
                    # only after removing the staging name and checking link count.
                    os.link(tmp, leaf, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
                    os.unlink(tmp, dir_fd=parent)
                    require(os.fstat(fd).st_nlink == 1, 409, 'target_changed')
                    os.fchmod(fd, 0o600)
                    os.fsync(parent)
        finally:
            try:
                if os.path.samestat(expected, os.stat(tmp, dir_fd=parent, follow_symlinks=False)):
                    os.unlink(tmp, dir_fd=parent)
            except FileNotFoundError:
                pass


class SpaceClient:
    """Short-lived client for one authenticated route. Never follows a reference to another host."""

    def __init__(self, io, *, exchange=None, _site_token=None):
        require(bool(io.service_id), 400, 'service_required')
        url, headers = io._endpoint(io.service_id)
        if _site_token is not None:
            require(not exchange and not headers and not io.token and url.startswith("https://"), 403, 'wrong_service')
            headers = {'Authorization': 'Bearer ' + _site_token}
        self.io = io
        self.exchange = None
        self.fallback = None
        self._renewal = None
        self.traffic = {route: {'read': 0, 'part': 0} for route in ('http', 'shared')}
        self._http = httpx.Client(base_url=url + '/', headers=headers, timeout=io.timeout,
                                  transport=io.transport, follow_redirects=False, trust_env=False,
                                  **(direct_tls(url) if io.transport is None else {}))
        try:
            meta = self._request('open', {})
            require(meta.get('service_id') == io.service_id, 403, 'wrong_service')
            self.service = io.service_id
            if exchange is not None:
                require(exchange.service == self.service and io.token.startswith('work.'), 403, 'wrong_service')
                if meta.get('exchange') == exchange.storage:
                    self.exchange = exchange
                else:
                    self.fallback = 'no_matching_mount'
            self.binding, self.scope = digest(meta['binding']), digest(meta['space_id'])
        except BaseException:
            self.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        self._http.close()

    def _request(self, action, data, chunk=None):
        require(action in ACTIONS or action == 'exchange' and self.exchange is not None)
        headers = {'Accept-Encoding': 'identity'}
        if action == 'part':
            headers.update({'Content-Type': 'application/octet-stream', 'X-Artifact-Part': part_header(data)})
            body = chunk
        else:
            headers['Content-Type'] = 'application/json'
            body = encode(data).encode()
        with self._http.stream('POST', PREFIX[1:] + action, headers=headers, content=body) as res:
            binary = action == 'read' and res.is_success
            bound = SEGMENT if binary else MAX_CONTROL
            buf = bytearray()
            require(res.headers.get('content-encoding', 'identity') == 'identity', 502, 'invalid_encoding')
            for piece in res.iter_bytes():
                require(len(buf) + len(piece) <= bound, 502, 'response_too_large')
                buf.extend(piece)
            if not res.is_success:
                try:
                    reason = json.loads(buf)['detail']
                except (ValueError, TypeError, KeyError):
                    reason = None
                raise Problem(res.status_code, reason if isinstance(reason, str) and len(reason) < 72
                              and reason.replace('_', '').isalpha() else 'file_service_error')
            if binary:
                require(res.headers.get('content-type') == 'application/octet-stream', 502, 'invalid_content')
                return bytes(buf)
            result = json.loads(buf)
            require(isinstance(result, dict), 502, 'invalid_response')
            return result

    def _renew_before(self, ticket, renew):
        # Only administrator-created job clients can renew. Do not retry an
        # authorization denial or change a route in response to one.
        expiry = ticket['expires']
        require(type(expiry) is int and expiry > time.time(), 403, 'grant_expired')
        self._renewal = (ticket['id'], expiry - 60, renew)
        return self

    def _replace_ticket(self, credential):
        require(self.io.token.startswith('work.') and credential.startswith('work.'), 403, 'wrong_grant')
        self.io.token = credential
        self._http.headers['X-Artifact-Token'] = credential
        return self._request('open', {})

    def _renew_if_due(self):
        previous, renew_at, renew = self._renewal
        if time.time() < renew_at:
            return
        ticket = renew()
        require(ticket.get('id') == previous and ticket.get('state') in ('reading', 'computed', 'publishing'),
                403, 'wrong_grant')
        meta = self._replace_ticket(ticket['credential'])
        require((meta.get('binding'), meta.get('space_id'), meta.get('service_id')) ==
                (self.binding, self.scope, self.service), 403, 'wrong_grant')
        if self.exchange and meta.get('exchange') != self.exchange.storage:
            self.fallback, self.exchange = 'no_matching_mount', None
        self._renew_before(ticket, renew)

    def call(self, action, *, chunk=None, **data):
        if self._renewal is not None:
            self._renew_if_due()
        params = {**data, 'binding': self.binding}
        if action not in ('read', 'part'):
            return self._request(action, params, chunk)
        if self.exchange:
            try:
                result = self.exchange.transfer(self, action, params, chunk)
            except Problem as error:
                if error.status != 503 or str(error) != 'exchange_unavailable':
                    raise
                self.fallback, self.exchange = str(error), None
                state = self.call('job')
                if action == 'part':
                    # Never write a credited prefix a second time, even if the
                    # shared directory disappeared while returning the ACK.
                    receipt = state.get('transfer', {})
                    require(state['state'] == 'publishing' and receipt.get('id') == data['id'],
                            409, 'transfer_closed')
                    received = receipt['received'][data['index']]
                    if received == data['offset'] + len(chunk):
                        self.traffic['shared']['part'] += len(chunk)
                        return {'received': received}
                    require(received == data['offset'], 409, 'offset_changed')
                else:
                    require(state['state'] == 'reading', 403, 'input_denied')
            else:
                self.traffic['shared'][action] += len(result if action == 'read' else chunk)
                return result
        result = self._request(action, params, chunk)
        self.traffic['http'][action] += len(result if action == 'read' else chunk)
        return result

    def stat(self, ref):
        info = inspect_receipt(self.call('stat', ref=ref), self.service, self.scope)
        require(all(info['ref'].get(k) == v for k, v in ref.items()), 409, 'version_mismatch')
        require(info['size'] <= self.io.limit and info['count'] <= self.io.max_files, 413, 'too_large')
        return info

    def send(self, source, plan, receipt, *, guard=lambda: None):
        if receipt['state'] == 'sealed':
            result = receipt
        else:
            require(receipt['state'] == 'receiving', 409, 'transfer_closed')
            tid = digest(receipt['id'])
            path = _local_path(source)
            require(len(plan['files']) == len(receipt['received']), 409, 'manifest_changed')
            for idx, item in enumerate(plan['files']):
                offset = number(receipt['received'][idx], item['size'])
                if offset == item['size']:
                    continue
                part_path = path / item['relative_path'] if plan['kind'] == 'artifact_bundle' else path
                with _open_file(part_path) as stream:
                    fixed = _identity(os.fstat(stream.fileno()))
                    stream.seek(offset)
                    while offset < item['size']:
                        guard()
                        block = stream.read(min(SEGMENT, item['size'] - offset))
                        require(block and _identity(os.fstat(stream.fileno())) == fixed, 409, 'input_changed')
                        reply = self.call('part', id=tid, index=idx, offset=offset, chunk=block)
                        offset += len(block)
                        require(reply['received'] == offset, 409, 'offset_changed')
            guard()
            result = self.call('seal', id=tid)
        require(result['state'] == 'sealed' and result['manifest'] == plan, 409, 'digest_mismatch')
        return inspect_receipt(result, self.service, self.scope)

    def upload(self, source, *, title=None, transfer_id=None, guard=lambda: None):
        plan = describe(source, title=title, limit=self.io.limit)
        guard()
        reservation = self.call('reserve', id=transfer_id or secrets.token_hex(32), manifest=plan)
        return self.send(source, plan, reservation, guard=guard)

    def save_member(self, ref, index, destination, *, guard=lambda: None):
        info = self.stat(ref)
        require(number(index) < info['count'])
        item = info['manifest']['files'][index]
        guard()
        with staged_file(destination, guard=guard) as target:
            total, h = 0, hashlib.sha256()
            while total < item['size'] or total == 0:
                guard()
                block = self.call('read', ref=ref, index=index, offset=total)
                require(len(block) == min(SEGMENT, item['size'] - total), 409, 'size_changed')
                target.write(block)
                h.update(block)
                total += len(block)
                if total == item['size']:
                    break
            require(h.hexdigest() == item['sha256'], 409, 'digest_mismatch')
            self.call('verify', ref=ref)
        return Path(destination)

    def materialize(self, ref, destination):
        info = self.stat(ref)
        if info['manifest']['kind'] == 'artifact':
            return self.save_member(ref, 0, destination)
        for idx, member in enumerate(info['manifest']['files']):
            self.save_member(ref, idx, Path(destination) / member['relative_path'])
        return Path(destination)

    def publish(self, source, plan):
        """Resume only this output. A sealed grant can look up its receipt, never write again."""
        state = self.call('job')
        if state['state'] == 'reading':
            # Commit input closure separately. A quota failure during reservation
            # must never restore read access after the worker finished.
            state = self.call('finish', manifest=plan)
        if state['state'] in ('computed', 'publishing'):
            # Reassert the exact plan before relying on any credited prefix.
            state = self.call('complete', manifest=plan)
        require(state['state'] in ('publishing', 'published'), 409, 'publication_unavailable')
        return self.send(source, plan, state['transfer'])
