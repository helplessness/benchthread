import hashlib
import os

from tcode_agent.evidence import EvidenceRecord
from tcode_agent.evidence import assets, store


def test_asset_batch_reuses_connection_and_hashes_outside_a_transaction(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_EVIDENCE_BACKGROUND_INDEX", "0")
    monkeypatch.setenv("TCODE_EVIDENCE_SEMANTIC_SEARCH", "0")
    (tmp_path / "figure.png").write_bytes(b"figure fixture")
    (tmp_path / "source.pdf").write_bytes(b"source fixture")
    record = EvidenceRecord("ev-test", "note", "Fixtures", "Text", source_path="source.pdf",
                            artifact_refs={"figure_image_paths": ["figure.png"]})

    connections = []
    connect = store.sqlite_connect

    def tracked(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connections.append(connection)
        return connection

    monkeypatch.setattr(store, "sqlite_connect", tracked)
    digests = []
    file_digest = hashlib.file_digest

    def observed(stream, algorithm):
        assert not connections[-1].in_transaction
        digest = file_digest(stream, algorithm)
        digests.append(digest.hexdigest())
        return digest

    monkeypatch.setattr(assets.hashlib, "file_digest", observed)
    with assets.asset_checker(str(tmp_path), verify=True, verified_paths=set()) as check:
        first = check(record)
        assert check(record) == first
    assert first["verified_file_count"] == 2 and not first["issues"]
    assert len(connections) == 1 and len(digests) == 2


def test_asset_changing_during_hash_is_not_cached(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_EVIDENCE_BACKGROUND_INDEX", "0")
    monkeypatch.setenv("TCODE_EVIDENCE_SEMANTIC_SEARCH", "0")
    target = tmp_path / "source.txt"
    target.write_bytes(b"initial")
    replacement = tmp_path / "replacement.txt"
    replacement.write_bytes(b"changed")
    record = EvidenceRecord("ev-test", "note", "Fixture", "Text", source_path=target.name)
    file_digest = hashlib.file_digest

    def replace_after_hash(stream, algorithm):
        digest = file_digest(stream, algorithm)
        if os.name == "nt":
            target.write_bytes(b"different size on Windows")
        else:
            replacement.replace(target)
        return digest

    monkeypatch.setattr(assets.hashlib, "file_digest", replace_after_hash)
    report = assets.check_assets(record, workdir=str(tmp_path), verify=True)
    assert report["verified_file_count"] == 0
    assert [issue["code"] for issue in report["issues"]] == ["asset_changed_during_check"]
    with store.EvidenceStore._open(str(tmp_path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM evidence_asset_checks").fetchone()[0] == 0


def test_first_persisted_asset_baseline_is_preserved(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_EVIDENCE_BACKGROUND_INDEX", "0")
    monkeypatch.setenv("TCODE_EVIDENCE_SEMANTIC_SEARCH", "0")
    original = b"first content"
    expected = hashlib.sha256(original).hexdigest()
    target = tmp_path / "source.txt"
    target.write_bytes(b"other bytes")
    record = EvidenceRecord("ev-test", "note", "Fixture", "Text", source_path=target.name)
    file_digest = hashlib.file_digest

    def existing_check_finishes_during_hash(stream, algorithm):
        info = os.fstat(stream.fileno())
        with store.EvidenceStore._open(str(tmp_path)) as connection:
            connection.execute("INSERT INTO evidence_asset_checks VALUES (?,?,?,?,?,?)",
                               (target.name, expected, expected, info.st_size, info.st_mtime_ns, 0))
        return file_digest(stream, algorithm)

    monkeypatch.setattr(assets.hashlib, "file_digest", existing_check_finishes_during_hash)
    report = assets.check_assets(record, workdir=str(tmp_path), verify=True)
    assert [issue["code"] for issue in report["issues"]] == ["asset_hash_mismatch"]
    with store.EvidenceStore._open(str(tmp_path)) as connection:
        assert connection.execute("SELECT baseline FROM evidence_asset_checks").fetchone()[0] == expected
