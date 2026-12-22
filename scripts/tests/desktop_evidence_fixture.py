"""Bind synthetic evidence to its isolated desktop workspace before the first insert."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

from tcode_agent import desktop_scope
from tcode_agent.evidence import EvidenceStore
from tcode_agent.evidence.assets import asset_paths


@contextmanager
def synthetic_evidence(workdir):
    # This standalone seeder has no live Desktop lease. Only the fixture
    # writer gets the pre-verified marker. Nothing changes in the app process.
    workdir = Path(workdir).resolve(strict=True)
    runtime = workdir.parents[3]
    profile = runtime.parent
    if (not profile.name.startswith("tcode-isolated-") or runtime.name != "runtime"
            or json.loads((profile / "test-instance.json").read_text()).get("isolated") is not True):
        raise ValueError("An isolated test profile is required")
    marker = desktop_scope.checked(workdir / ".tcode/desktop-workspace.json")
    owner = json.loads(marker.read_text())
    if (owner["tenant_id"] != "local" or owner["user_id"] != "local-" + owner["instance"]
            or runtime / "workdirs/local" / owner["user_id"] / owner["workspace_id"] != workdir):
        raise ValueError("Fixture owner mismatch")
    path = desktop_scope.checked(EvidenceStore.evidence_path(str(workdir)))
    path.parent.mkdir(exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(path)) as db:
        desktop_scope.verify_evidence(db, owner, initialize=True)
    original = EvidenceStore._normalize_record

    def bind(record):
        if record.metadata.get("desktop_owner", owner) != owner:
            raise ValueError("Foreign fixture evidence")
        values = {}
        for raw in asset_paths(record):
            target = desktop_scope.checked(workdir / raw)
            key = target.relative_to(workdir).as_posix()
            values[key] = hashlib.sha256(target.read_bytes()).hexdigest()
            if record.source_path == raw:
                record.source_path = key
        record.metadata.update(desktop_owner=owner, asset_sha256=values)
        return original(record)

    with patch.object(EvidenceStore, "_normalize_record", staticmethod(bind)):
        yield
