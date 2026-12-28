"""Provider-local personal credentials; store only digests, never bearer tokens."""
import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from contextvars import ContextVar
from pathlib import Path
from uuid import uuid4


# Bound by the authenticated request middleware, never process-wide credentials.
request_identity = ContextVar('tcode_personal_request', default=None)


def current_owner():
    identity = request_identity.get()
    if not identity or not identity[0]:
        raise PermissionError('personal file token required for private files or job records')
    return identity[0]


def service_data_dir(name: str, *, create: bool = False) -> Path:
    """Resolve a named personal service for the current OS user, independent of cwd."""
    # Lowercase names are unambiguous on both case-sensitive and case-insensitive filesystems.
    if not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', name):
        raise ValueError('service name must be 1–64 lowercase letters, digits, hyphens or underscores')
    base = Path.home() / '.tcode-artifact'
    parent = base / 'services'
    root = parent / name
    for directory in (base, parent, root):
        if directory.is_symlink():
            raise ValueError('named service directory must not be a symlink')
        if create:
            directory.mkdir(mode=0o700, exist_ok=True)
        if not directory.is_dir():
            raise ValueError(f"personal service '{name}' is not initialized; start it first")
        if os.name == 'posix':
            info = directory.stat()
            if info.st_mode & 0o077 or info.st_uid != os.geteuid():
                raise ValueError('named service directory must be private and owned by this OS user')
    if not create and not (root / '.auth' / 'users.sqlite3').is_file():
        raise ValueError(f"personal service '{name}' is not initialized; start it first")
    return root


class PersonalTokens:
    @staticmethod
    def _path(data_dir, *, create):
        root = Path(data_dir).expanduser()
        private = root / '.auth'
        for directory in (root, private):
            if create:
                directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not directory.is_dir():
                raise ValueError('personal credential directory is not initialized')
            if directory.is_symlink() or (os.name == 'posix' and directory.stat().st_mode & 0o077):
                raise ValueError('personal credential directory must be private and not a symlink')
        path = private / 'users.sqlite3'
        if path.is_symlink():
            raise ValueError('personal credential database must not be a symlink')
        if not create and not path.is_file():
            raise ValueError('personal credential database is not initialized')
        return path

    def __init__(self, data_dir):
        from .integrity import personal_root
        personal_root(data_dir)
        self.db = self._path(data_dir, create=True)
        self._uri = self.db.absolute().as_uri() + '?mode=rw'
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS users '
                       '(name TEXT PRIMARY KEY, owner TEXT UNIQUE NOT NULL, digest TEXT UNIQUE)')
            db.execute('CREATE TABLE IF NOT EXISTS job_grants '
                       '(digest TEXT PRIMARY KEY, owner TEXT NOT NULL, permissions TEXT NOT NULL, output TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS compute_accounts (owner TEXT PRIMARY KEY)')
            # Only a deliberate revocation changes this stamp. Rotating a
            # live credential keeps the owner's accepted jobs intact.
            db.execute('CREATE TABLE IF NOT EXISTS compute_revocations (owner TEXT PRIMARY KEY, stamp TEXT NOT NULL)')

    def compute_grant(self, owner):
        """Current server-side authority for a durable owner, including pending JSON jobs."""
        with closing(sqlite3.connect(self._uri, uri=True)) as db:
            row = db.execute("""SELECT COALESCE(r.stamp, 'initial') FROM users u
                JOIN compute_accounts c ON c.owner=u.owner
                LEFT JOIN compute_revocations r ON r.owner=u.owner
                WHERE u.owner=? AND u.digest IS NOT NULL""", (owner,)).fetchone()
            return row[0] if row else None

    def can_submit(self):
        """Provider-side account permission; never take an owner from tool arguments."""
        return self.compute_grant(current_owner()) is not None

    @classmethod
    def list_access(cls, data_dir):
        path = cls._path(data_dir, create=False).absolute()
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            return db.execute('SELECT u.name, u.digest IS NOT NULL, c.owner IS NOT NULL FROM users u '
                              'LEFT JOIN compute_accounts c ON c.owner=u.owner ORDER BY u.name').fetchall()

    def delegate_files(self, permissions, output, *, credential=None):
        """Called locally on authenticated submit, never an HTTP or model-facing tool."""
        owner = current_owner()
        # Expiry is covered by the stored digest, so a caller cannot extend it.
        token = f'job.{int(time.time()) + 86400}.' + secrets.token_urlsafe(32)
        with closing(sqlite3.connect(self._uri, uri=True)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if credential is not None and not db.execute('SELECT 1 FROM users WHERE owner=? AND digest=?',
                    (owner, hashlib.sha256(credential.encode()).hexdigest())).fetchone():
                raise PermissionError('personal file authorization changed')
            db.execute('INSERT INTO job_grants VALUES (?,?,?,?)', (
                hashlib.sha256(token.encode()).hexdigest(), owner, json.dumps(sorted(permissions)), output))
        return token

    def job_grant(self, token):
        if not token.startswith('job.') or len(token) > 100:
            return None
        parts = token.split('.')
        if len(parts) != 3 or not parts[1].isascii() or not parts[1].isdecimal() or int(parts[1]) <= time.time():
            return None
        with closing(sqlite3.connect(self._uri, uri=True)) as db:
            row = db.execute('SELECT owner,permissions,output FROM job_grants WHERE digest=?',
                             (hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
            return (row[0], set(json.loads(row[1])), row[2]) if row else None

    def finish_grant(self, token):
        with closing(sqlite3.connect(self._uri, uri=True)) as db, db:
            db.execute('DELETE FROM job_grants WHERE digest=?',(hashlib.sha256(token.encode()).hexdigest(),))

    def manage(self, action, name=None):
        with closing(sqlite3.connect(self._uri, uri=True)) as db, db:
            if action == 'list':
                return db.execute('SELECT name, digest IS NOT NULL FROM users ORDER BY name').fetchall()
            if not name or len(name) > 128 or not name.isprintable() or name.strip() != name:
                raise ValueError('invalid user name')
            if action in ('grant-compute', 'revoke-compute'):
                row = db.execute('SELECT owner, digest IS NOT NULL FROM users WHERE name=?', (name,)).fetchone()
                if not row:
                    raise ValueError('unknown user')
                if action == 'grant-compute' and not row[1]:
                    raise ValueError('active personal user required to grant compute')
                db.execute('INSERT OR IGNORE INTO compute_accounts(owner) VALUES (?)' if action == 'grant-compute'
                           else 'DELETE FROM compute_accounts WHERE owner=?', (row[0],))
                if action == 'revoke-compute':
                    db.execute('INSERT OR REPLACE INTO compute_revocations VALUES (?,?)', (row[0], uuid4().hex))
                return
            token = secrets.token_urlsafe(32)
            digest = hashlib.sha256(token.encode()).hexdigest()
            if action == 'issue':
                try:
                    db.execute('INSERT INTO users VALUES (?, ?, ?)', (name, uuid4().hex, digest))
                except sqlite3.IntegrityError as exc:
                    raise ValueError('user already exists; rotate instead') from exc
            elif action in ('rotate', 'revoke'):
                if not db.execute('UPDATE users SET digest=? WHERE name=?',
                                  (digest if action == 'rotate' else None, name)).rowcount:
                    raise ValueError('unknown user')
                db.execute('DELETE FROM job_grants WHERE owner=(SELECT owner FROM users WHERE name=?)', (name,))
                if action == 'revoke':
                    db.execute('INSERT OR REPLACE INTO compute_revocations SELECT owner,? FROM users WHERE name=?',
                               (uuid4().hex, name))
            else:
                raise ValueError('unknown operation')
            return token if action != 'revoke' else None

    def identity(self, token):
        if not token or len(token) > 512:
            return None
        with closing(sqlite3.connect(self._uri, uri=True)) as db:
            return db.execute('SELECT owner,name FROM users WHERE digest=?',
                              (hashlib.sha256(token.encode()).hexdigest(),)).fetchone()

    def owner(self, token, *, readers=None):
        row = self.identity(token)
        return row[0] if row and (readers is None or row[1] in readers) else None
