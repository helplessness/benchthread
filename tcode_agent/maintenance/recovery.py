"""P0 local recovery decisions. No queue consumer or remote submission API.

Production recovery can reopen a checked chat site. Dispatch tests inject a
counting executor. Old computation is always held outside that rehearsal.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path

from .guard import Control
from .paths import Blocked, digest, read_json, sync_dir
from .snapshot import _files, inspect_snapshot, verified


def repair_event(copy: Path, session_id: str, *, committed: bytes, control: Control) -> None:
    """Apply independently confirmed bytes to an offline candidate only."""
    from ..session.events import SessionEventStore

    sealed, data = verified(control)
    if (not control.lease or control.state["mode"] != "R0"
            or data["snapshot"] != control.state["snapshot_ref"]):
        raise Blocked("repair_requires_freeze")
    original = SessionEventStore.path_for(session_id, sealed / "data", create=False)
    path = SessionEventStore.path_for(session_id, copy / "data", create=False)
    if not copy.is_dir() or copy.is_symlink() or any(
        copy.resolve().is_relative_to(base)
        for base in (*map(Path, data["sources"].values()), control.directory.parent, control.registry)
    ):
        raise Blocked("repair_requires_copy")
    control.check_destination(copy.resolve())
    relative = original.relative_to(sealed)
    journal = original.with_suffix(".jsonl.txn")
    target = path.with_suffix(".jsonl.txn")
    source = read_json(journal)
    batch = base64.b64decode(source["batch_base64"], validate=True)
    prior = original.read_bytes() if original.is_file() else b""
    size = int(source["base_size"])
    checksum = lambda value: hashlib.sha256(value).hexdigest()
    if (size < 0 or size > len(prior) or not batch or source["session_id"] != session_id
            or source["schema_version"] != 1 or checksum(batch) != source["batch_checksum"]
            or checksum(prior[:size]) != source["base_checksum"]
            or not batch.startswith(prior[size:]) or committed != prior[:size] + batch):
        raise Blocked("batch_conflict")
    events = [json.loads(line) for line in committed.splitlines()]
    SessionEventStore.verify(events, expected_session_id=session_id)
    if not events or events[-1].get("transaction_id") != source["transaction_id"]:
        raise Blocked("batch_conflict")
    proof = digest([control.key, session_id, source["transaction_id"], checksum(committed)])
    if not any(row["kind"] == "decision" and row["phase"] == "confirmed"
               and row["fact_ref"] == proof for row in control.actions()):
        raise Blocked("missing_commit_evidence")
    before = _files(copy)
    expected = data["files"]
    other = lambda entries: {k: v for k, v in entries.items()
                             if k not in {str(relative), str(relative) + ".txn"}}
    if other(before) != other(expected):
        raise Blocked("copy_mismatch")
    current = path.read_bytes() if path.exists() else b""
    if current == committed and not target.exists():
        return
    if current not in (prior, committed) or target.read_bytes() != journal.read_bytes():
        raise Blocked("copy_mismatch")
    if current != committed:
        import tempfile
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            tmp.write(committed)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, path)
        sync_dir(path.parent)
    target.unlink()
    sync_dir(path.parent)


class Recovery:
    """All mutating calls require the same exclusive Control.hold scope."""

    def __init__(self, control: Control):
        self.control = control
        self.epoch = None
        self.lease = None

    def check_copy(self, copy: Path) -> dict:
        control = self.control
        sealed, data = verified(control)
        if (control.state["mode"] not in {"R0", "R3", "R4"} or control.scope["dirty"]
                or digest(data) != control.state["boundary_ref"]
                or data["cycle"] != control.state["cycle"]
                or data["inventory"]["issues"]):
            raise Blocked("unverified_boundary")
        if (copy.resolve() == sealed or _files(copy) != data["files"]):
            raise Blocked("copy_mismatch")
        if not inspect_snapshot(control)["boundary_match"]:
            raise Blocked("stale_snapshot")
        return data

    def acquire(self, copy: Path, *, probe: str, subject: str, limit: int,
                frozen: dict[str, str], reviewer: str) -> int:
        """T6 takes no slots and cannot start work. Preserve partial T7 on restart."""
        control = self.control
        data = self.check_copy(copy)
        approved = {"id": probe, "subject": subject, "limit": limit, "reviewer": reviewer,
                    "frozen": frozen, "boundary": digest(data)}
        prior = control.scope.get("recovery")
        if (type(limit) is not int or limit < 1 or not isinstance(frozen, dict)
                or not all(isinstance(k, str) and k.strip() for k in (probe, subject, reviewer, *frozen))
                or probe in frozen):
            raise Blocked("invalid_approval")
        if prior and prior["boundary"] == approved["boundary"]:
            if prior != approved:
                raise Blocked("probe_conflict")
            if control.state["admission"] == "normal":
                raise Blocked("already_open")
        elif control.state["mode"] != "R0":
            raise Blocked("freeze_required")
        else:
            # A declaration that a request was never sent cannot supersede an
            # independent execution intent, even if a different reviewer signs it.
            eligible = [probe, *(k for k, v in frozen.items() if v == "proven_unsent")]
            if self._prior_dispatch(*eligible):
                raise Blocked("prior_dispatch")
        self.epoch = control.state["dispatch_epoch"] + 1
        self.lease = control.lease
        control.change(dispatch_epoch=self.epoch, mode="R3", admission="closed",
                       scope={"recovery": approved})
        return self.epoch

    def _owner(self):
        c = self.control
        if (self.epoch is None or c.fd is None or c.lease is not self.lease
                or self.epoch != c.read()["dispatch_epoch"]):
            raise Blocked("stale_epoch")
        return c.scope["recovery"]

    def _last(self, request_id, kind):
        action = self._id(request_id, kind)
        return next((r for r in reversed(self.control.actions()) if r["action_id"] == action
                     and r["scope_id"] == self.control.scope["recovery"]["subject"]), None)

    def settle_frozen(self, request_id: str, receipt: dict) -> str:
        """T3 counter fixture. Only a terminal, independently settled original frees a slot."""
        c = self.control
        c.read()
        approved = c.scope.get("recovery") or {}
        if (c.state["mode"] != "R0" or not approved or approved["boundary"] != c.state["boundary_ref"]
                or approved["frozen"].get(request_id) != "uncertain"
                or receipt.get("id") != request_id or receipt.get("terminal") is not True
                or receipt.get("settled") is not True or not receipt.get("execution_id")):
            raise Blocked("unconfirmed_outcome")
        fact = digest(receipt)
        last = self._last(request_id, "consume")
        if last:
            if last["phase"] != "confirmed" or last["fact_ref"] != fact:
                raise Blocked("receipt_conflict")
            return "lookup_only"
        c.change(action=(approved["subject"], self._id(request_id, "consume"),
                         "consume", "confirmed", fact))
        return "confirmed"

    def _id(self, request_id, kind):
        if kind == "dispatch" and request_id in self.control.scope["recovery"]["frozen"]:
            return digest(["original", request_id, kind])
        return digest([self.control.state["cycle"], request_id, kind])

    def _prior_dispatch(self, *request_ids):
        identifiers = set(request_ids) | {digest(["original", key, "dispatch"]) for key in request_ids}
        return any(row["kind"] == "dispatch" and row["action_id"] in identifiers
                   for row in self.control.actions())

    def _record(self, request_id, kind, phase, evidence, **changes):
        approved = self._owner()
        self.control.change(
            action=(approved["subject"], self._id(request_id, kind), kind, phase, evidence),
            **changes,
        )

    def accept_probe(self, *, request_id: str, subject: str, payload: dict,
                     storage_available: bool, additional_used: int = 0) -> str:
        approved = self._owner()
        if request_id != approved["id"] or subject != approved["subject"]:
            raise Blocked("probe_not_authorized")
        existing = self._last(request_id, "accept")
        fact = digest([subject, request_id, payload])
        if existing and existing["fact_ref"] != fact:
            raise Blocked("request_conflict")
        if self.control.state["admission"] == "normal":
            raise Blocked("probe_expired")
        if self._last(request_id, "dispatch"):
            return "lookup_only"
        occupied = sum(not self._last(key, "consume") for key in approved["frozen"])
        used = occupied + additional_used + int(bool(existing))
        if (type(additional_used) is not int or additional_used < 0 or storage_available is not True
                or used + int(not existing) > approved["limit"]):
            self.control.change(mode="R0", admission="closed")
            self.epoch = None
            raise Blocked("capacity_unavailable")
        if not existing:
            self._record(request_id, "accept", "confirmed", fact, mode="R4", admission="probe")
        elif self.control.state["admission"] == "closed":
            self.control.change(mode="R4", admission="probe")
        return "reserved"

    def execute_probe(self, request_id: str, execute) -> str:
        approved = self._owner()
        if (request_id != approved["id"] or self.control.state["admission"] != "probe"
                or not self._last(request_id, "accept")):
            raise Blocked("probe_not_authorized")
        if self._last(request_id, "dispatch"):
            return "lookup_only"
        self._record(request_id, "dispatch", "intent", digest([request_id, self.epoch]))
        # Failure after this point is uncertain, never an invitation to resubmit.
        receipt = execute(request_id)
        return self.confirm_probe(request_id, receipt)

    def confirm_probe(self, request_id: str, receipt: dict) -> str:
        approved = self._owner()
        dispatch = self._last(request_id, "dispatch")
        if (request_id != approved["id"] or not dispatch or not receipt
                or receipt.get("id") != request_id or receipt.get("terminal") is not True
                or receipt.get("settled") is not True):
            raise Blocked("unconfirmed_outcome")
        fact = digest(receipt)
        if dispatch["phase"] != "confirmed":
            self._record(request_id, "dispatch", "confirmed", fact, mode="R4", admission="review")
        elif dispatch["fact_ref"] != fact:
            raise Blocked("receipt_conflict")
        elif self.control.state["mode"] == "R3":
            self.control.change(mode="R4", admission="review")
        return "confirmed"

    def open_chat(self, copy: Path) -> None:
        approved = self._owner()
        if self.control.state["admission"] != "review":
            raise Blocked("review_required")
        data = self.check_copy(copy)
        # Opening the original instance is possible only at the frozen boundary.
        # A restored copy at a different mount remains an offline candidate.
        original = read_json(copy_manifest_dir(self.control) / "original.json")
        for key, source in data["sources"].items():
            if _files(Path(source)) != {
                str(Path(n).relative_to(key)): item for n, item in original.items()
                if Path(n).is_relative_to(key)
            }:
                raise Blocked("live_root_changed")
        self._record(approved["id"], "decision", "confirmed", digest(data),
                     mode="R4", admission="normal", scope={"profile": "chat"})

    def release_once(self, request_id: str, *, current_authorization: bool, execute) -> str:
        """T8 counter fixture only. This never changes the deployment's compute policy."""
        approved = self._owner()
        if (self.control.state["admission"] != "normal" or current_authorization is not True
                or approved["frozen"].get(request_id) != "proven_unsent"):
            raise Blocked("old_request_frozen")
        if self._last(request_id, "dispatch"):
            return "lookup_only"
        if self._prior_dispatch(request_id):
            raise Blocked("prior_dispatch")
        self._record(request_id, "dispatch", "intent", digest([approved["reviewer"], request_id]))
        receipt = execute(request_id)
        if (not receipt or receipt.get("id") != request_id or receipt.get("terminal") is not True
                or receipt.get("settled") is not True):
            raise Blocked("unconfirmed_outcome")
        self._record(request_id, "dispatch", "confirmed", digest(receipt))
        return "confirmed"


def copy_manifest_dir(control: Control) -> Path:
    return control.directory / "snapshots" / control.state["snapshot_ref"]
