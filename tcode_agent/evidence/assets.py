"""Bounded source-asset inspection; content hashing runs only when requested."""

from __future__ import annotations

import hashlib
import os
import time
from contextlib import ExitStack, contextmanager
from functools import partial
from pathlib import Path
from urllib.parse import urlparse

from .presentation import evidence_image_entries


def asset_paths(record) -> list[str]:
    payload = {"artifact_refs": record.artifact_refs, "metadata": record.metadata, "citations": record.citations}
    paths = [entry['path'] for entry in evidence_image_entries(payload)]
    if record.source_path:
        paths.append(record.source_path)
    for source in [record.metadata, record.artifact_refs, *record.citations, record.metadata.get('paper_anchor', {})]:
        if isinstance(source, dict):
            for key in ('pdf_path', 'source_pdf_path'):
                if source.get(key):
                    paths.append(str(source[key]))
    return list(dict.fromkeys(str(path) for path in paths if path))


def _expected_digest(record, raw: str) -> str:
    values = record.metadata.get('asset_sha256', {})
    if isinstance(values, dict) and values.get(raw):
        return str(values[raw])
    if raw == record.source_path:
        provenance = record.metadata.get('platform_provenance', {})
        if isinstance(provenance, dict):
            return str(provenance.get('source_digest') or '')
    return ''


@contextmanager
def asset_checker(workdir: str, *, verify: bool = False, verified_paths: set[str] | None = None):
    """Reuse one autocommit connection for a workspace's asset checks."""
    from .store import EvidenceStore

    root = Path(workdir).expanduser().resolve()
    with ExitStack() as resources:
        connection = None

        def cache_connection():
            nonlocal connection
            if connection is None:
                connection = resources.enter_context(EvidenceStore._open(workdir))
            return connection

        yield partial(_check_assets, root=root, verify=verify, verified_paths=verified_paths,
                      cache_connection=cache_connection)


def check_assets(record, *, workdir: str, verify: bool = False, verified_paths: set[str] | None = None) -> dict:
    with asset_checker(workdir, verify=verify, verified_paths=verified_paths) as check:
        return check(record)


def _file_version(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _check_assets(record, *, root: Path, verify: bool, verified_paths: set[str] | None, cache_connection) -> dict:
    from ..tools.file_inspection import open_regular_file_no_symlinks

    paths = asset_paths(record)
    try:
        limit = max(1, min(500, int(os.getenv('TCODE_EVIDENCE_ASSET_CHECK_LIMIT', '100'))))
    except ValueError:
        limit = 100
    issues = []
    checked = verified = 0
    for raw in paths[:limit]:
        label = Path(raw).name
        def issue(severity, code):
            issues.append({'severity': severity, 'code': code, 'message': code, 'evidence_id': record.evidence_id, 'metadata': {'file': label}})
        if urlparse(raw).scheme in {'http', 'https', 'data'}:
            issue('info', 'asset_remote_not_checked')
            continue
        target = Path(raw).expanduser()
        from .. import desktop_scope
        try:
            if desktop_scope.managed():
                target = desktop_scope.locator(root, raw)
            else:
                target = (root / target).resolve() if not target.is_absolute() else target.resolve()
            relative = target.relative_to(root).as_posix()
        except ValueError:
            issue('error', 'asset_outside_workspace')
            continue
        checked += 1
        try:
            expected = _expected_digest(record, raw)
            if desktop_scope.managed():
                expected = _expected_digest(record, relative)
                if not expected:
                    issue("error", "asset_hash_mismatch")
                    continue
            try:
                fd, before = open_regular_file_no_symlinks(target, canonical=True)
            except ValueError:
                issue('error', 'asset_missing')
                continue
            with os.fdopen(fd, 'rb') as stream:
                connection = cache_connection()
                cached = connection.execute('SELECT baseline,observed,size,mtime_ns FROM evidence_asset_checks WHERE path=?', (relative,)).fetchone()
                current = bool(cached and cached['size'] == before.st_size and cached['mtime_ns'] == before.st_mtime_ns)
                if verify and (not current or verified_paths is None or relative not in verified_paths):
                    observed = hashlib.file_digest(stream, 'sha256').hexdigest()
                    checked_at = time.time()
                    before_version = _file_version(before)
                    if (before_version != _file_version(os.fstat(fd))
                            or before_version != _file_version(target.stat(follow_symlinks=False))):
                        issue('warn', 'asset_changed_during_check')
                        continue
                    connection.execute('''
                        INSERT INTO evidence_asset_checks(path,baseline,observed,size,mtime_ns,checked_at)
                        VALUES(?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET
                            observed=excluded.observed, size=excluded.size,
                            mtime_ns=excluded.mtime_ns, checked_at=excluded.checked_at
                        WHERE evidence_asset_checks.checked_at <= excluded.checked_at
                    ''', (relative, expected or observed, observed, before.st_size, before.st_mtime_ns, checked_at))
                    baseline = cached['baseline'] if cached else connection.execute(
                        'SELECT baseline FROM evidence_asset_checks WHERE path=?', (relative,),
                    ).fetchone()[0]
                    if verified_paths is not None:
                        verified_paths.add(relative)
                else:
                    stream.read(1)
                    if not current:
                        issue('info', 'asset_verification_pending' if cached or expected else 'asset_baseline_missing')
                        continue
                    observed, baseline = cached['observed'], cached['baseline']
            verified += 1
            if (expected or baseline) != observed:
                issue('error', 'asset_hash_mismatch')
        except FileNotFoundError:
            issue('error', 'asset_missing')
        except PermissionError:
            issue('error', 'asset_unreadable')
        except OSError:
            issue('warn', 'asset_unreadable')
    return {'file_count': len(paths), 'checked_file_count': checked, 'verified_file_count': verified,
            'truncated': len(paths) > limit, 'issues': issues}


def bind_assets(record, workdir):
    """Freeze local file digests before publication. Do not borrow a later baseline."""
    from .. import desktop_scope
    from ..tools.file_inspection import open_regular_file_no_symlinks

    owner = desktop_scope.scope(workdir)
    desktop_scope.require(record.metadata.get("desktop_owner", owner) == owner, "evidence_owner_mismatch")
    found = {}
    for raw in asset_paths(record):
        if urlparse(raw).scheme in ("http", "https", "data"):
            continue
        target = desktop_scope.locator(workdir, raw)
        key = target.relative_to(workdir).as_posix()
        fd, before = open_regular_file_no_symlinks(target, canonical=True)
        with os.fdopen(fd, "rb") as stream:
            checksum = hashlib.file_digest(stream, "sha256").hexdigest()
            desktop_scope.require(_file_version(before) == _file_version(os.fstat(fd)))
        expected = _expected_digest(record, raw) or _expected_digest(record, key)
        desktop_scope.require(not expected or expected == checksum, "evidence_asset_mismatch")
        found[key] = checksum
        if raw == record.source_path:
            record.source_path = key
    record.metadata.update(desktop_owner=owner, asset_sha256=found)
