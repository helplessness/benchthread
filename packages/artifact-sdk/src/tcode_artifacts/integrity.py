"""Open an existing store only after a read-only inventory. No repair on boot."""
import hashlib
import os
import re
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

from .client import _open_file


def check(ok):
    if not ok:
        raise ValueError('Artifact storage needs offline verification')


def regular(file, *, private=False):
    info = file.lstat()
    check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    if os.name == 'posix':
        check(info.st_uid == os.geteuid() and (not private or not info.st_mode & 0o222))
    return info


def check_file(path, size, digest, *, private=False):
    info = regular(path, private=private)
    check(info.st_size == size)
    with _open_file(path) as f:
        check(os.path.samestat(info, os.fstat(f.fileno())))
        h = hashlib.sha256()
        while data := f.read(1024 * 1024):
            h.update(data)
        check(h.hexdigest() == digest)


def existing(path, tables, *, auth=False):
    """A file with missing identity cannot be bootstrapped by CREATE IF NOT EXISTS."""
    try:
        if auth:
            # The administrator's credential database can have a backup link.
            # The public directory scanner independently excludes every linked file.
            info = path.lstat()
            check(stat.S_ISREG(info.st_mode) and (os.name != "posix" or info.st_uid == os.geteuid()))
        else:
            regular(path)
        for suffix in ('-wal', '-journal', '-shm'):
            side = Path(str(path) + suffix)
            if os.path.lexists(side):
                check(regular(side).st_size == 0)
        # Call before making the store available. Do not use immutable on a live WAL.
        with closing(sqlite3.connect(path.absolute().as_uri() + '?mode=ro', uri=True)) as db:
            check(db.execute('PRAGMA quick_check').fetchall() == [('ok',)])
            check(not db.execute('PRAGMA foreign_key_check').fetchone())
            found = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            check(set(tables) <= found)
            return found
    except (sqlite3.Error, OSError) as exc:
        raise ValueError('Artifact database unavailable') from exc


def inspect_store(root, path, service, owner):
    if not os.path.lexists(path):
        check(not any(p.name.startswith(('art-', '.upload-', '.named-', 'files', 'artifacts.sqlite3-', '.initialized'))
                      for p in root.iterdir()))
        return False
    found = existing(path, ('identity', 'files', 'bundles', 'bundle_owners', 'named_files'))
    try:
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            ids = db.execute('SELECT id FROM identity').fetchall()
            check(len(ids) == 1 and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}', ids[0][0]))
            if service and ids[0][0] != service:
                raise ValueError('Artifact service ID differs from the existing data directory')
            marker = root / '.initialized'
            if 'storage_namespace' in found:
                check(regular(marker).st_size <= 64 and marker.read_text('ascii') == ids[0][0])
                check(db.execute('SELECT owner FROM storage_namespace').fetchall() == [(owner,)])
            else:
                check(not os.path.lexists(marker))
            blobs = {}
            for key, size, digest in db.execute('SELECT artifact_id,size,sha256 FROM files'):
                check(re.fullmatch(r'art-[a-f0-9]{32}', key))
                check_file(root / key, size, digest)
                blobs[key] = (size, digest)
            copies = set()
            for rel, key in db.execute('SELECT path,artifact_id FROM named_files'):
                check(key in blobs and not Path(rel).is_absolute() and
                      not any(x in {'', '.', '..'} for x in rel.split('/')) and '\\' not in rel)
                copies.add(rel)
                if os.name == 'posix':
                    check_file(root / 'files' / rel, *blobs[key], private=True)
            for path in (root / 'files').rglob('*'):
                check(not path.is_symlink() and
                      (path.is_dir() or path.relative_to(root / 'files').as_posix() in copies))
            staged = set()
            if 'space_transfers' in found:
                from .space_store import inspect_transfers
                staged = inspect_transfers(db, root, blobs)
            for p in root.iterdir():
                check(not p.name.startswith(('.upload-', '.named-')))
                if p.name == 'files':
                    check(p.is_dir() and not p.is_symlink())
                if p.name.startswith('art-'):
                    check(p.name in blobs or p.name in staged)
            return True
    except (sqlite3.Error, OSError, TypeError, KeyError, IndexError) as exc:
        raise ValueError('Artifact storage unavailable') from exc


def personal_root(root):
    """A personal identity outlives the LRU of currently opened stores."""
    root = Path(root).expanduser()
    service = root / '.personal-service'
    people = root / '.personal-files'
    credentials = root / '.auth/users.sqlite3'
    check(not service.is_symlink() and not people.is_symlink() and not (root / '.auth').is_symlink())
    if people.exists() or service.exists() or (root / '.file-service').exists():
        check(credentials.is_file() and (service / 'artifacts.sqlite3').is_file())
    if credentials.exists():
        existing(credentials, ('users', 'job_grants', 'compute_accounts'), auth=True)
    else:
        check(not (root / '.auth').exists())


def stamp(path):
    info = regular(path)
    return info.st_dev, info.st_ino
