"""One offline owner per installation, with a separate anti-rollback record.

No application imports. A crash leaves a durable dirty flag, not an implied
permission to run another scheduler. The trusted operator must retain both the
private controls and the host's independent approval records across restores.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import threading
import time
import uuid
from contextlib import ExitStack, closing, contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Iterator

from .paths import (
    Blocked, digest, ensure_private, exclusive, identity, overlaps, read_json,
    registry_path, require_root, reservation, sync_dir, targets, uid, write_json,
)

_SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE recovery_guard (
  root_id TEXT PRIMARY KEY NOT NULL,
  instance_id TEXT NOT NULL,
  cycle INTEGER NOT NULL CHECK(cycle >= 0),
  revision INTEGER NOT NULL CHECK(revision >= 1),
  mode TEXT NOT NULL CHECK(mode IN ('OFF','R0','R3','R4')),
  admission TEXT NOT NULL CHECK(admission IN ('closed','probe','review','normal')),
  dispatch_epoch INTEGER NOT NULL CHECK(dispatch_epoch >= 0),
  snapshot_ref TEXT, boundary_ref TEXT, scope_ref TEXT NOT NULL,
  CHECK(mode = 'R4' OR admission = 'closed'),
  CHECK(mode = 'OFF' OR (snapshot_ref IS NOT NULL AND boundary_ref IS NOT NULL)),
  UNIQUE(root_id, instance_id)
);
CREATE TABLE protected_action (
  root_id TEXT NOT NULL, instance_id TEXT NOT NULL,
  scope_id TEXT NOT NULL, action_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN
    ('accept','dispatch','decision','consume','revoke','delete','publish','charge','grant')),
  step INTEGER NOT NULL CHECK(step > 0),
  phase TEXT NOT NULL CHECK(phase IN ('intent','confirmed','rejected','uncertain')),
  epoch INTEGER NOT NULL CHECK(epoch >= 0),
  fact_ref TEXT NOT NULL, recorded_ms INTEGER NOT NULL,
  PRIMARY KEY(root_id, scope_id, action_id, step),
  FOREIGN KEY(root_id, instance_id) REFERENCES recovery_guard(root_id, instance_id)
);
CREATE UNIQUE INDEX protected_one_outcome
  ON protected_action(root_id, scope_id, action_id)
  WHERE phase IN ('confirmed','rejected');
CREATE TRIGGER no_action_update BEFORE UPDATE ON protected_action
BEGIN SELECT RAISE(ABORT, 'append_only'); END;
CREATE TRIGGER no_action_delete BEFORE DELETE ON protected_action
BEGIN SELECT RAISE(ABORT, 'append_only'); END;
"""

def _has_existing_state(root: Path) -> bool:
    # Source checkouts and empty runtime/config folders can be new installations.
    # Never infer that a missing host registration means an existing DB is new.
    def populated(path):
        if path == root / ".tcode" and path.is_symlink():
            return True
        if path == root / ".tcode" and path.is_dir():
            # A checkout ships .tcode/skills. Any other entry (including a
            # link masquerading as the skills folder) still needs approval.
            return any(item.name != "skills" or item.is_symlink() or not item.is_dir()
                       for item in path.iterdir())
        return path.exists() and (not path.is_dir() or any(path.iterdir()))

    return any(populated(root / name) for name in (
        ".tcode", ".tcode-asset-history", ".opencode/evidence", "workdirs",
        "tmp/shared_tracker.sqlite", "tmp/kanban.sqlite", "tmp/agent-gateway.sqlite3",
    )) or any(populated(p) for key, p in targets(root).items()
              if key.endswith(("_DB", "STATE_FILE", "DB_PATH")) or key in {
                  "USER_WORKDIRS_ROOT", "JOB_PROTOCOL_STATE_DIR", "RESEARCH_STORE_ROOT",
                  "RESEARCH_PACK_EXPORT_ROOT", "RESEARCH_PACK_IMPORT_ROOT",
              })


def _control_version(stream, *, moved_site: bool):
    """Only a relocated site requires a reader aware of its new grant boundary.

    Keep the host-wide reservation shape unchanged for other readers. An older
    reader opening this particular root will reject the version before marking
    it dirty or authorizing any schedules.
    """
    hexdigest = hashlib.file_digest(stream, "sha256").hexdigest()
    return {"format": "moved-site-v2", "sha256": hexdigest} if moved_site else hexdigest


def _validate_claim(claim: dict) -> None:
    if (claim.keys() != {"uid", "root", "version", "object", "targets", "lock", "checksum"}
            or claim["checksum"] != digest({k: v for k, v in claim.items() if k != "checksum"})):
        raise Blocked("damaged_approval")


owner_context: ContextVar[Control | None] = ContextVar("maintenance_owner", default=None)


class Control:
    def __init__(self, root: str | Path):
        self._publication_lock = threading.RLock()
        self.root = require_root(root)
        self.key = digest(os.path.normcase(str(self.root)))
        self.registry = registry_path()
        self.approval = self.registry / (self.key + ".json")
        self.directory = Path.home().resolve() / ".tcode-ops" / self.key
        self.db = self.directory / "guard.sqlite"
        self.pending = self.directory / "pending.json"
        self.lock = self.directory / "owner.lock"
        self.fd: int | None = None
        self.lease: object | None = None
        self.claim: dict = {}
        self.state: dict = {}
        self.scope: dict = {}

    def _verify_paths(self) -> dict:
        paths = targets(self.root)
        for control in (self.registry, self.directory.parent):
            if any(control == p or p in control.parents or control in p.parents
                   for p in paths.values()):
                raise Blocked("control_inside_data")
        return reservation(paths)

    def _desktop_stamp(self) -> str:
        # Darwin may renumber a mounted volume at boot. Bind both *objects*
        # (including creation time) independently of that transient number.
        return digest([[s.st_ino, s.st_birthtime] for s in
                       (self.root.lstat(), self.lock.lstat())])

    def _desktop_remounted(self, claim: dict) -> bool:
        if (sys.platform != "darwin" or os.environ.get("TCODE_HOST_REGISTRY")
                or not self.root.is_relative_to(Path.home().resolve())
                or self.root.is_symlink() or not self.root.is_dir()
                or self.lock.is_symlink() or not self.lock.is_file()):
            return False
        root, lock = self.root.lstat(), self.lock.lstat()
        old = claim.get("object")
        if not (isinstance(old, list) and len(old) == 2 and old[0] != root.st_dev
                and old[1] == root.st_ino and claim.get("lock") == [old[0], lock.st_ino]
                and root.st_dev == lock.st_dev == Path.home().stat().st_dev
                and root.st_uid == lock.st_uid == uid() and lock.st_nlink == 1):
            return False
        stamp = claim["targets"].get("desktop_birth")
        if stamp is not None:
            return stamp == self._desktop_stamp()
        # Old installations lack the stamp. Both original inodes must predate
        # the last sealed approval, which must itself still match the guard DB.
        return max(root.st_birthtime, lock.st_birthtime) <= self.approval.stat().st_mtime

    def _load_approval(self, proposed: dict, *, inspect_only=False, desktop=False) -> bool:
        """Called under the host lock, for both preflight and actual acquisition."""
        self.claim = {}
        for path in self.registry.glob("*.json"):
            claim = read_json(path)
            _validate_claim(claim)
            if (path.stem != claim["root"] or (os.name != "nt" and path.stat().st_uid != claim["uid"])):
                raise Blocked("damaged_approval")
            if path == self.approval:
                self.claim = claim
            elif overlaps(proposed, claim["targets"]):
                raise Blocked("reservation_conflict")
        if not self.claim:
            return False
        if self.claim["uid"] != uid() or self.claim["root"] != self.key:
            raise Blocked("identity_mismatch")
        if not inspect_only and self.claim["targets"]["locations"] != proposed["locations"]:
            raise Blocked("configuration_changed")
        remount = desktop and not inspect_only and self._desktop_remounted(self.claim)
        if not self.root.is_dir() or (not remount and self.claim["object"] != identity(self.root)):
            raise Blocked("root_replaced")
        for directory in (self.directory.parent, self.directory):
            if not directory.is_dir():
                raise Blocked("controls_missing")
            ensure_private(directory, create=False)
        if not self.lock.is_file() or (not remount and self.claim["lock"] != identity(self.lock)):
            raise Blocked("controls_missing")
        if self.pending.exists():
            raise Blocked("unconfirmed_control")
        return remount

    def preflight(self) -> dict:
        """An advisory, non-mutating deployment check. The launcher repeats it."""
        proposed = self._verify_paths()
        if self.registry.exists():
            if not os.environ.get("TCODE_HOST_REGISTRY"):
                ensure_private(self.registry, create=False)
            with exclusive(self.registry, directory=True, existing=True):
                remount = self._load_approval(proposed, desktop=True)
                if self.claim:
                    with exclusive(self.lock, existing=True):
                        self._read_sealed(remount=remount)
                        self.require_normal()
                        return {"available": True, "registered": True}
        if self.directory.exists() or _has_existing_state(self.root):
            raise Blocked("approval_missing")
        return {"available": True, "registered": False}

    @contextmanager
    def hold(self, *, create: bool = False, adopt: bool = False, inspect_only: bool = False,
             desktop: bool = False, _receive: Control | None = None) -> Iterator[Control]:
        if self.fd is not None:
            raise Blocked("already_held")
        if desktop and adopt:
            raise Blocked("desktop_adoption_forbidden")
        if inspect_only and create:
            raise Blocked("inspection_cannot_initialize")
        if _receive is not None:
            valid = (_receive.scope.get("desktop") in ("committed", "retired") if desktop else
                     _receive.scope.get("site_auth") and "desktop" not in _receive.scope)
            if not create or not _receive.lease or not valid:
                raise Blocked("desktop_owner_required" if desktop else "site_owner_required")
        proposed = (reservation({"workdir": self.root}) if inspect_only or _receive
                    else self._verify_paths())
        if not os.environ.get("TCODE_HOST_REGISTRY"):
            if not create and not self.registry.is_dir():
                raise Blocked("approval_missing")
            ensure_private(self.registry, create=create)
        with ExitStack() as stack:
            try:
                with exclusive(self.registry, directory=True, existing=not create):
                    remount = self._load_approval(
                        proposed, inspect_only=inspect_only or bool(_receive), desktop=desktop)
                    if self.claim:
                        if not self.db.is_file():
                            raise Blocked("controls_missing")
                    elif (not create or self.directory.exists() or
                          (_has_existing_state(self.root) and not adopt)):
                        raise Blocked("approval_missing")
                    if desktop and not self.claim and self.root.exists() and any(self.root.iterdir()):
                        raise Blocked("desktop_empty_root_required")
                    for directory in (self.directory.parent, self.directory):
                        ensure_private(directory, create=not self.claim)
                    self.fd = stack.enter_context(exclusive(self.lock, existing=bool(self.claim)))
                    if not inspect_only:
                        self.lease = object()
                    if not self.claim:
                        self._create(proposed, desktop=desktop, source=_receive)
                    elif remount:
                        # Under both locks. Read-only inspection never republishes.
                        self._read_sealed(remount=True)
                        self.require_normal()
                        if (not os.path.samestat(os.fstat(self.fd), self.lock.lstat())
                                or self._verify_paths() != proposed):
                            raise Blocked("reservation_changed")
                        self._publish(proposed, identity(self.root))
                    self.read()
                    if not inspect_only and not _receive and self._verify_paths()["locations"] != proposed["locations"]:
                        raise Blocked("reservation_changed")
                context = owner_context.set(self)
                try:
                    yield self
                finally:
                    owner_context.reset(context)
            finally:
                self.fd = None
                self.lease = None
                self.claim = {}

    def _create(self, proposed: dict, *, desktop: bool = False, source: Control | None = None) -> None:
        instance = source.state["instance_id"] if source else uuid.uuid4().hex
        scope = {"initialization": instance, "profile": "full", "dirty": False}
        if desktop:
            scope["desktop"] = "initializing"
        if source:
            scope["desktop" if desktop else "site_move"] = "receiving"
            scope["source"] = source.key
            scope["profile"] = source.scope["profile"]
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executescript(_SCHEMA)
            db.execute(
                "INSERT INTO recovery_guard VALUES (?,?,0,1,'OFF','closed',0,NULL,NULL,?)",
                (self.key, instance, json.dumps(scope)),
            )
            if source:
                for row in source.actions():
                    db.execute("INSERT INTO protected_action VALUES (?,?,?,?,?,?,?,?,?,?)",
                               (self.key, *(row[k] for k in ("instance_id", "scope_id", "action_id", "kind",
                                                            "step", "phase", "epoch", "fact_ref", "recorded_ms"))))
        self.db.chmod(0o600)
        self._publish(proposed, None)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        current = reservation({"workdir": self.root}) if source else self._verify_paths()
        if current["locations"] != proposed["locations"]:
            raise Blocked("reservation_changed")
        self._publish(current, identity(self.root))
        self.read()
        if source:
            return  # OFF until the source releases its right to run.
        baseline = digest([self.key, instance, "enrolled"])
        self.change(mode="R4", admission="normal", snapshot_ref=baseline, boundary_ref=baseline)

    def _publish(self, paths: dict, physical: list[int] | None, *, moved_site=False) -> None:
        if sys.platform == "darwin" and physical and self.scope.get("desktop") == "committed":
            paths = {**paths, "desktop_birth": self._desktop_stamp()}
        with self.db.open("rb") as stream:
            version = _control_version(stream, moved_site=moved_site or isinstance(self.claim.get("version"), dict))
        claim = {"targets": paths, "root": self.key, "object": physical,
                 "uid": uid(), "version": version, "lock": identity(self.lock)}
        claim["checksum"] = digest(claim)
        sync_dir(self.directory)
        write_json(self.approval, claim, shared=True)
        self.claim = claim

    def read(self) -> dict:
        # A request checking this owner's identity must not observe its own
        # concurrent publication halfway through the seal. Other owners still
        # use the independent OS lock and cannot ignore the pending marker.
        with self._publication_lock:
            return self._read_sealed()

    def _read_sealed(self, *, remount=False) -> dict:
        claim = read_json(self.approval)
        _validate_claim(claim)
        if claim["root"] != self.key or claim["uid"] != uid():
            raise Blocked("identity_mismatch")
        if remount and (claim != self.claim or not self._desktop_remounted(claim)):
            raise Blocked("reservation_changed")
        if not remount and claim["object"] != identity(self.root):
            raise Blocked("root_replaced")
        if ("desktop_birth" in claim["targets"] and sys.platform == "darwin"
                and self.lock.is_file() and claim["targets"]["desktop_birth"] != self._desktop_stamp()):
            raise Blocked("root_replaced")
        if (self.pending.exists() or not self.db.is_file() or self.db.is_symlink()
                or self.db.stat().st_nlink != 1 or (not remount and claim["lock"] != identity(self.lock))
                or any(self.directory.glob("guard.sqlite-*"))):
            raise Blocked("control_not_sealed")
        with self.db.open("rb") as stream:
            if _control_version(stream, moved_site=isinstance(claim["version"], dict)) != claim["version"]:
                raise Blocked("control_mismatch")
        with closing(self._readonly()) as db:
            row = db.execute("SELECT * FROM recovery_guard WHERE root_id=?", (self.key,)).fetchone()
            if not row:
                raise Blocked("identity_mismatch")
            self.state = dict(row)
        self.claim = claim
        self.scope = json.loads(self.state["scope_ref"])
        if remount and self.scope.get("desktop") != "committed":
            raise Blocked("root_replaced")
        return self.state

    def _backup_path(self, path: Path) -> Path:
        if not path.is_absolute() or path.is_symlink():
            raise Blocked("invalid_control_backup")
        path = path.resolve()
        if path.is_relative_to(self.registry) or path.is_relative_to(self.directory.parent):
            raise Blocked("invalid_control_backup")
        ensure_private(path.parent, create=False)
        self.check_destination(path)
        return path

    def check_destination(self, path: Path) -> None:
        proposed = reservation({"backup": path})
        for registered in self.registry.glob("*.json"):
            claim = read_json(registered)
            _validate_claim(claim)
            if overlaps(proposed, claim["targets"]):
                raise Blocked("invalid_control_backup")

    def _copy_current(self, source: Path, destination: Path) -> None:
        """Never overwrite a damaged database, a previous export or an existing lock."""
        import shutil
        import tempfile

        if (destination.exists() or destination.is_symlink() or source.is_symlink()
                or not source.is_file() or source.stat().st_nlink != 1):
            raise Blocked("invalid_control_backup")
        fd, temporary = tempfile.mkstemp(dir=destination.parent, prefix=".control-")
        try:
            with os.fdopen(fd, "w+b") as out, source.open("rb") as src:
                shutil.copyfileobj(src, out)
                out.flush()
                os.fsync(out.fileno())
                out.seek(0)
                if _control_version(out, moved_site=isinstance(self.claim["version"], dict)) != self.claim["version"]:
                    raise Blocked("control_mismatch")
            # Publish with exclusive creation, then remove the temporary name.
            os.link(temporary, destination)
        finally:
            os.unlink(temporary)
            sync_dir(destination.parent)

    def export_control(self, path: Path) -> None:
        if self.fd is None or self.lease is None:
            raise Blocked("owner_required")
        self.read()
        self._copy_current(self.db, self._backup_path(path))

    def recover_control(self, path: Path) -> dict:
        """Only restore a missing private copy with the still-current independent digest."""
        if not os.environ.get("TCODE_HOST_REGISTRY"):
            ensure_private(self.registry, create=False)
        with exclusive(self.registry, directory=True, existing=True):
            self._load_approval(self._verify_paths())
            if not self.claim or any(self.directory.glob("guard.sqlite-*")):
                raise Blocked("current_approval_required")
            with exclusive(self.lock, existing=True):
                self._copy_current(self._backup_path(path), self.db)
                self.read()
                return self.status()

    def _readonly(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db.as_uri() + "?mode=ro&immutable=1", uri=True)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        return db

    def change(self, *, action: tuple[str, str, str, str, str] | None = None,
               scope: dict | None = None, **values) -> None:
        with self._publication_lock:
            self._change(action=action, scope=scope, **values)

    def _change(self, *, action, scope, **values):
        if self.fd is None or self.lease is None or not os.path.samestat(os.fstat(self.fd), self.lock.lstat()):
            raise Blocked("owner_required")
        old = self.state
        if self.read() != old:
            raise Blocked("stale_control")
        if self.scope.get("site_move") == "retired":
            raise Blocked("site_root_retired")
        if self.scope.get("desktop") == "retired":
            raise Blocked("desktop_root_retired")
        if values.keys() - {"mode", "admission", "cycle", "dispatch_epoch",
                            "snapshot_ref", "boundary_ref"}:
            raise ValueError("unknown control field")
        if any(values.get(k, old[k]) < old[k] for k in ("cycle", "dispatch_epoch")):
            raise Blocked("stale_epoch")
        values["scope_ref"] = json.dumps({**self.scope, **(scope or {})}, sort_keys=True)
        sets = ", ".join(f"{name}=?" for name in values)
        with closing(sqlite3.connect(self.db.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            if action:
                self._append(db, *action)
            if db.execute(
                f"UPDATE recovery_guard SET {sets}, revision=revision+1 "
                "WHERE root_id=? AND revision=?",
                (*values.values(), self.key, old["revision"]),
            ).rowcount != 1:
                raise Blocked("stale_control")
            # Do not accept an older backup as current if publication is interrupted.
            write_json(self.pending, {"next_revision": old["revision"] + 1})
        # Interruption between the commits is a hard stop, never a retry as new.
        self._publish(self.claim["targets"], self.claim["object"])
        self.pending.unlink()
        sync_dir(self.directory)
        self.read()

    def _append(self, db, subject, action, kind, phase, fact):
        last = db.execute(
            "SELECT step,kind,phase FROM protected_action WHERE root_id=? "
            "AND scope_id=? AND action_id=? ORDER BY step DESC LIMIT 1",
            (self.key, subject, action),
        ).fetchone()
        if not subject or not action or not fact or (last and (
            kind != last[1] or last[2] in {"confirmed", "rejected"} or phase == "intent"
        )):
            raise Blocked("action_conflict")
        db.execute("INSERT INTO protected_action VALUES (?,?,?,?,?,?,?,?,?,?)", (
            self.key, self.state["instance_id"], subject, action, kind,
            last[0] + 1 if last else 1, phase, self.state["dispatch_epoch"],
            fact, time.time_ns() // 1_000_000,
        ))

    def actions(self) -> list[dict]:
        self.read()
        with closing(self._readonly()) as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM protected_action WHERE root_id=? ORDER BY rowid", (self.key,)
            )]

    def require_normal(self) -> None:
        if self.scope.get("site_move") == "retired":
            raise Blocked("site_root_retired")
        if self.scope.get("desktop") == "retired":
            raise Blocked("desktop_root_retired")
        if (self.state["mode"], self.state["admission"]) != ("R4", "normal"):
            raise Blocked("maintenance_active")
        if self.scope["dirty"]:
            raise Blocked("unclean_shutdown")

    def status(self) -> dict:
        return {k: self.state[k] for k in ("mode", "admission", "cycle", "revision",
                                           "dispatch_epoch")} | {"profile": self.scope["profile"]}
