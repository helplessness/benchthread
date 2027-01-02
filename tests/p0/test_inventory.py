"""P0-3/8. Real local stores; no service keys, agents or providers needed."""

from __future__ import annotations

import io
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from tcode_agent.maintenance.guard import Control
from tcode_agent.maintenance.snapshot import _files, capture, inspect_snapshot, restore_copy


@pytest.fixture
def personal(station, monkeypatch):
    # Only the public in-tree package is used. This is not the isolated C4 install.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "packages/artifact-sdk/src"))
    from tcode_artifacts.server import _Store
    from tcode_artifacts.personal_tokens import PersonalTokens

    root = station.parent / "sdk"
    credentials = PersonalTokens(root)
    identity = _Store(root / ".personal-service", "service-one", 1024, 8192)
    owners = []
    for account in ("active", "revoked", "offline"):
        owner = credentials.owner(credentials.manage("issue", account))
        owners.append(owner)
        store = _Store(root / ".personal-files" / owner, identity.service_id, 1024, 8192)
        store.upload(io.BytesIO(account.encode()), "result", named_path="result")
    credentials.manage("revoke", "revoked")
    return root, credentials, owners


def test_user_databases_and_sdk_objects_keep_exact_bytes(station, personal):
    from tcode_artifacts.server import _Store

    root, _, owners = personal
    folder = root / ".personal-files" / owners[0]
    store = _Store(folder, "service-one", 65536, 131072)
    with Control(station).hold(create=True) as c:
        upload = station / "workdirs/org/a/demo/upload"
        upload.mkdir(parents=True)
        database = upload / "input.sqlite"
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("CREATE TABLE marker(value)")
            db.execute("INSERT INTO marker VALUES ('preserve-the-digest')")
        payload = database.read_bytes()
        store.upload(io.BytesIO(payload), "experiment.sqlite", named_path="folder/experiment.sqlite")
        (upload / "notes.sqlite").write_bytes(b"not a TCode database")
        (upload / "input.sqlite-wal").write_bytes(b"opaque user bytes")
        before = _files(upload)
        sdk = _files(folder / "files")
        capture(c, freeze=True, extra={"sdk": root})
        assert inspect_snapshot(c)["issues"] == []
        copy = restore_copy(c, station.parent / "verified-copy")
        assert _files(copy / "data" / upload.relative_to(station)) == before == _files(upload)
        assert _files(copy / "sdk" / folder.relative_to(root) / "files") == sdk
        assert (copy / "sdk" / folder.relative_to(root) / "files/folder/experiment.sqlite").read_bytes() == payload
