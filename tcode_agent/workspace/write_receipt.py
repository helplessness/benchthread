"""Private, bounded preimages for successful, attributable local text writes."""
from contextlib import closing, contextmanager, nullcontext
import difflib
import hashlib
import logging
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import unicodedata
from .file_transfer import preview_diff
from ..atomic_storage import apply_reviewed_file
from ..workspace_lifecycle import workspace_mutation_lock

LIMIT = 1024 * 1024


def _db_path():
    from ..session.store_sqlite import SessionSQLiteStore
    return SessionSQLiteStore.db_path().with_name("file-undo.sqlite")


def database():
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.close(fd)
    db = sqlite3.connect(path, timeout=2)
    schema = """CREATE TABLE IF NOT EXISTS writes (
        id INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT, user TEXT, workspace TEXT, session TEXT,
        root TEXT, path TEXT, before BLOB, after TEXT, grant_id TEXT)"""
    def existing_schema():
        row = db.execute("SELECT sql FROM sqlite_master WHERE name='writes'").fetchone()
        return row[0].upper() if row else ""
    current = existing_schema()
    if "TARGET_KEY" in current and "AUTOINCREMENT" in current and "TURN_USER" in current:
        return db
    with db:
        db.execute("BEGIN IMMEDIATE")
        old = existing_schema()
        if old and "AUTOINCREMENT" not in old:
            db.execute("ALTER TABLE writes RENAME TO writes_legacy")
            db.execute(schema)
            db.execute("INSERT INTO writes SELECT * FROM writes_legacy")
            db.execute("DROP TABLE writes_legacy")
        else:
            db.execute(schema)
        if "TARGET_KEY" not in existing_schema():
            db.execute("ALTER TABLE writes ADD COLUMN target_key TEXT")
        if "TURN_USER" not in existing_schema():
            db.execute("ALTER TABLE writes ADD COLUMN turn_user TEXT")
        db.execute("CREATE INDEX IF NOT EXISTS writes_target ON writes(target_key,id)")
        db.execute("CREATE INDEX IF NOT EXISTS writes_owner ON writes(tenant,user,id)")
    return db


def scope(extra, session):
    values = tuple(extra.get(key) for key in ("tenant_id", "user_id", "workspace_id")) + (session,)
    return values if all(isinstance(v, str) and v for v in values) else None


def version(path):
    if path.resolve(strict=False) != path:
        raise ValueError("链接不支持撤销")
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > LIMIT:
        raise ValueError("未记录此类文件")
    with path.open("rb") as stream:
        data = stream.read(LIMIT + 1)
        end = os.fstat(stream.fileno())
    if len(data) != st.st_size or (end.st_ino, end.st_mtime_ns) != (st.st_ino, st.st_mtime_ns):
        raise ValueError("文件在读取时变化")
    return data


def _restore(path, before, expected, *, before_apply=None):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        tmp = Path(output.name)
        try:
            output.write(before)
            output.flush()
            os.fsync(output.fileno())
            output.close()
            tmp.chmod(stat.S_IMODE(path.stat().st_mode) & 0o777)
            if before_apply is not None:
                before_apply()
            apply_reviewed_file(path, lambda p: version(p) == expected, tmp)
        finally:
            tmp.unlink(missing_ok=True)


@contextmanager
def capture(context, decision, content):
    with workspace_mutation_lock, _capture(context, decision, content):
        yield


@contextmanager
def _capture(context, decision, content):
    """Never fail or repeat the business write if optional journaling is unavailable."""
    # Each character takes at least one byte in UTF-8, including after newline conversion.
    if len(content) > LIMIT:
        yield
        return
    extra = context.extra or {}
    owner = scope(extra, context.session_id)
    try:
        root = Path(extra["workdir"]).resolve()
        path = decision.host_path
        rel = path.relative_to(root)
        if not owner or any(p.startswith(".") or p == "node_modules" for p in rel.parts) or decision.metadata.get("desktop_root_id"):
            raise ValueError
        expected = content.replace("\n", os.linesep).encode()
        if len(expected) > LIMIT:
            raise ValueError
        before = version(path)
    except (KeyError, ValueError, OSError):
        yield
        return
    yield
    try:
        if before == expected or version(path) != expected:
            return
        _save(owner, root, rel.as_posix(), before, expected, "", turn_user=_turn_user(context))
    except (ValueError, OSError, sqlite3.Error):
        logging.getLogger(__name__).warning("File undo receipt unavailable")


def _path_hash(path):
    return hashlib.sha256(os.fsencode(os.path.normcase(path))).hexdigest()


def _target_key(root, relative):
    path = Path(root) / relative
    if sys.platform != "darwin":
        return _path_hash(path)
    # APFS can be case-sensitive or insensitive. Ask the filesystem for the
    # stored spelling; a file inode alone would change on atomic replacement.
    import fcntl
    try:
        fd = os.open(path, os.O_EVTONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None  # No live file to undo.
    try:
        canonical = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0]
        parent = os.stat(os.path.dirname(canonical))
        name = os.path.basename(canonical)
        # Darwin sys/unistd.h: _PC_CASE_SENSITIVE = 11 (not named in Python).
        if os.fpathconf(fd, 11) == 0:
            name = name.lower()
        return "mac:" + _path_hash(f"{parent.st_dev}:{parent.st_ino}:".encode() + name)
    finally:
        os.close(fd)


def _legacy_mac_conflict(db, receipt, key, physical_root, name):
    # Old receipts hashed the spelling supplied by the caller. If a later
    # legacy write might be an alias, don't authorize undo based on equal bytes.
    if key is not None and key != _path_hash(Path(physical_root) / name):
        return True
    def folded(path):
        return unicodedata.normalize("NFD", str(path)).casefold()
    for root, path, grant in db.execute("""SELECT root,path,grant_id FROM writes WHERE id>?
            AND (target_key IS NULL OR target_key NOT LIKE 'mac:%')""", (receipt,)):
        if grant:  # Legacy grant receipts don't store the physical root.
            if folded(Path(path).name) == folded(Path(name).name):
                return True
        elif folded(Path(root) / path) == folded(Path(physical_root) / name):
            try:
                if not (Path(root) / path).samefile(Path(physical_root) / name):
                    continue  # Two distinct names on a case-sensitive volume.
            except OSError:
                pass
            return True
    return False


def _forget(db, where, params):
    # Removing history is not an undo. Invalidate older matching receipts in
    # the same transaction; an empty digest can never authorize a file write.
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    removed = db.execute(f"SELECT id,target_key,path,root,grant_id FROM writes WHERE {where}", params).fetchall()
    if not removed:
        return
    db.execute(f"DELETE FROM writes WHERE {where}", params)
    def folded(path):
        return unicodedata.normalize("NFD", str(path)).casefold()
    for n, key, path, root, grant in removed:
        if key:
            db.execute("UPDATE writes SET after='' WHERE target_key=? AND id<?", (key, n))
        # Old keys can lack physical identity. Do not resolve revoked grants:
        # conservatively protect earlier legacy receipts with the same filename.
        legacy_sql = "target_key IS NULL"
        if sys.platform == "darwin":
            legacy_sql += " OR target_key NOT LIKE 'mac:%'"
        unknown = key is None or (sys.platform == "darwin" and not key.startswith("mac:"))
        rows = db.execute("SELECT id,path,root,grant_id FROM writes WHERE id<? AND after!=''" +
                          ("" if unknown else f" AND ({legacy_sql})"), (n,))
        db.executemany("UPDATE writes SET after='' WHERE id=?", [
            (i,) for i,p,r,g in rows if folded(Path(p).name) == folded(Path(path).name)
            and (g or grant or folded(Path(r)/p) == folded(Path(root)/path))
        ])


def _turn_user(context):
    # A provider call ID can repeat across turns. Anchor to the persisted question.
    for message in reversed(getattr(context, "messages", None) or ()):
        if getattr(message, "role", "") == "user":
            metadata = getattr(message, "metadata", None) or {}
            if isinstance(metadata.get("guidance"), dict) and metadata["guidance"].get("mode") == "steer":
                continue
            return str(metadata.get("model_call_user_id") or getattr(message, "id", "") or "") or None
    return None


def _save(owner, root, relative, before, data, grant, physical_root=None, turn_user=None):
    with closing(database()) as db, db:
        db.execute("INSERT INTO writes VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?)",
                   (*owner, str(root), relative, before, hashlib.sha256(data).hexdigest(), grant,
                    _target_key(physical_root or root, relative), turn_user))
        _forget(db, """tenant=? AND user=? AND id NOT IN (
            SELECT id FROM writes WHERE tenant=? AND user=? ORDER BY id DESC LIMIT 256)""", owner[:2] * 2)


def purge_workspace_receipts(context):
    if _db_path().is_file():
        with closing(database()) as db, db:
            _forget(db, "tenant=? AND user=? AND workspace=?",
                       (context.tenant_id, context.user_id, context.workspace_id))


@contextmanager
def native_capture(context, state, relative, data, previous):
    receipt = _native_capture(context, state, relative, data, previous) if data is not None else nullcontext()
    with workspace_mutation_lock, receipt:
        yield


@contextmanager
def _native_capture(context, state, relative, data, previous):
    """Bind the preimage to the same hash the native publisher must verify."""
    from fastapi import HTTPException
    from ..server.project_files import opened
    owner = scope(context.extra or {}, context.session_id)
    grant = state.get("bound")
    try:
        if not owner or len(data) > LIMIT or any(p.startswith(".") for p in Path(relative).parts):
            raise ValueError
        before = None
        if previous is not None:
            if grant:
                with opened(grant, relative) as fd, os.fdopen(fd, "rb", closefd=False) as stream:
                    before = stream.read(LIMIT + 1)
            else:
                before = version(state["workspace"] / relative)
            if before is None or len(before) > LIMIT or hashlib.sha256(before).hexdigest() != previous:
                raise ValueError
    except (ValueError, OSError, HTTPException):
        yield
        return
    yield
    if before != data:
        try:
            _save(owner, state["workspace"], relative, before, data, grant["grant_id"] if grant else "",
                  grant["path"] if grant else None, _turn_user(context))
        except (ValueError, OSError, sqlite3.Error):
            logging.getLogger(__name__).warning("Native file undo receipt unavailable")


def _review_stats(before, current, recorded):
    # A later manual edit is not part of this task. Do not attribute it to the Agent.
    if current is None or hashlib.sha256(current).hexdigest() != recorded:
        return {}
    if b"\0" in current or (before and b"\0" in before):
        return {"binary": True}
    old, new = (before or b"").splitlines(keepends=True), current.splitlines(keepends=True)
    if len(old) + len(new) > 5000:
        return {}
    same = sum(block.size for block in difflib.SequenceMatcher(None, old, new).get_matching_blocks())
    return {"added": len(new) - same, "removed": len(old) - same}


def direct_changes(owner, root, *, receipt=None, confirmation=None, desktop_scope=None, turn_user=None, review=False):
    """Only the latest recorded edit for a given path may be undone."""
    root = Path(root).resolve(strict=True)
    keys = (*owner, str(root))
    where = "tenant=? AND user=? AND workspace=? AND session=? AND root=?"
    if receipt is None and not _db_path().exists():
        return []
    applying = receipt is not None and confirmation is not None
    with (workspace_mutation_lock if applying else nullcontext()), closing(database()) as db, db:
        grants = {}
        if desktop_scope and os.environ.get("TCODE_DESKTOP_MANAGED") == "1":
            from ..server import project_files, project_roots
            runtime = os.environ["TCODE_WORKDIR"]
            def writable_grants():
                return {g["grant_id"]:g for g in project_roots.list_roots(runtime, desktop_scope) if g["access"] == "rw"}
            grants = writable_grants()
        if turn_user:
            where += " AND turn_user=?"
            keys = (*keys, turn_user)
        if receipt is None and turn_user:
            return [{"receipt": n, "path": p, "folder": Path(grants[g]["path"]).name if g else "",
                     "status": "A" if added else "M"} for n, p, g, added in db.execute(
                f"SELECT id,path,grant_id,before IS NULL FROM writes WHERE {where} ORDER BY id DESC", keys)
                    if not g or g in grants]
        def read_current(name, grant_id):
            path = root / name
            if not path.is_relative_to(root) or any(p.startswith(".") for p in Path(name).parts):
                raise ValueError("路径不在允许的范围内")
            if not grant_id:
                return version(path)
            with project_files.opened(grants[grant_id], name) as fd, os.fdopen(os.dup(fd), "rb") as stream:
                return stream.read(LIMIT + 1)

        if receipt is None:
            from fastapi import HTTPException
            items = []
            budget = 2 * LIMIT
            for n, p, g, size in db.execute(
                f"SELECT max(id),path,grant_id,length(before) FROM writes WHERE {where} "
                "GROUP BY grant_id,path ORDER BY max(id) DESC", keys
            ):
                if g and g not in grants:
                    continue
                item = {"receipt": n, "path": p, "folder": Path(grants[g]["path"]).name if g else ""}
                if review:
                    item["status"] = "A" if size is None else "M"
                    if len(items) < 64 and budget > 0 and (size or 0) <= budget:
                        try:
                            current = read_current(p, g)
                            budget -= (size or 0) + len(current or b"")
                            before, recorded = db.execute("SELECT before,after FROM writes WHERE id=?", (n,)).fetchone()
                            item.update(_review_stats(before, current, recorded))
                        except (OSError, ValueError, HTTPException):
                            pass  # The user can still open the individual entry to see the error.
                items.append(item)
            return items
        if applying:
            db.execute("BEGIN IMMEDIATE")
        row = db.execute(f"SELECT path,before,after,grant_id,target_key FROM writes WHERE {where} AND id=?",
                         (*keys, receipt)).fetchone()
        if not row:
            raise ValueError("未找到此任务的文件写入记录")
        name, before, after_hash, grant_id, recorded_key = row
        if grant_id and grant_id not in grants:
            raise ValueError("原目录授权已变化，未执行撤销")
        path = root / name
        data = read_current(name, grant_id)
        physical_root = grants[grant_id]["path"] if grant_id else root
        physical_key = _target_key(physical_root, name)
        latest = db.execute("""SELECT max(id) FROM writes WHERE target_key=? OR
            (target_key IS NULL AND root=? AND path=? AND grant_id=?)""",
            (physical_key, str(root), name, grant_id)).fetchone()[0]
        if sys.platform == "darwin" and not (recorded_key or "").startswith("mac:"):
            stale = (latest or 0) > receipt or _legacy_mac_conflict(db, receipt, recorded_key, physical_root, name)
        else:
            stale = latest != receipt
        conflict = stale or data is None or hashlib.sha256(data).hexdigest() != after_hash
        token = hashlib.sha256("\0".join((*keys, grant_id, name, str(receipt), after_hash)).encode()).hexdigest()
        if confirmation is None:
            decode = lambda b: (b or b"").decode("utf-8", errors="replace")
            if turn_user or review:
                # A later write may have replaced this version. Reuse its preimage only
                # if it belongs to this session and matches the recorded postimage.
                matching = data is not None and hashlib.sha256(data).hexdigest() == after_hash
                if not matching:
                    following = db.execute("""SELECT before FROM writes WHERE tenant=? AND user=?
                        AND workspace=? AND session=? AND root=? AND path=? AND grant_id=? AND id>?
                        ORDER BY id LIMIT 1""", (*keys[:5], name, grant_id, receipt)).fetchone()
                    data = following[0] if following else None
                    matching = data is not None and hashlib.sha256(data).hexdigest() == after_hash
                diff = preview_diff(decode(before), decode(data), "写入前", "写入后") if matching else ""
            else:
                diff = preview_diff(decode(data), decode(before), "当前版本", "撤销后")
            if grant_id and grant_id not in writable_grants():
                raise ValueError("原目录授权已变化，不能预览")
            return {"action": "删除" if before is None else "恢复", "diff":diff, "conflict": conflict,
                    "confirmation": token}
        if conflict or confirmation != token:
            raise ValueError("文件已变化，未执行撤销")
        if grant_id:
            grant = grants[grant_id]
            if before is None:
                project_files.trash_bound(runtime, desktop_scope, grant, name, expected=data)
            else:
                parent, _, filename = name.rpartition("/")
                with (
                    project_files.publication_guard(runtime, desktop_scope, grant) as before_publish,
                    project_files.opened(grant, parent, directory=True) as fd,
                ):
                    directory = os.fstat(fd)

                    def validate_destination():
                        before_publish()
                        with project_files.opened(grant, parent, directory=True) as fresh:
                            if not os.path.samestat(directory, os.fstat(fresh)):
                                raise ValueError("写回位置已变更，未执行撤销")

                    path = project_files.darwin_directory_path(directory) / filename
                    _restore(path, before, data, before_apply=validate_destination)
        elif before is None:
            apply_reviewed_file(path, lambda p: version(p) == data)
        else:
            _restore(path, before, data)
        db.execute("DELETE FROM writes WHERE id=?", (receipt,))
        return {"applied":True}
