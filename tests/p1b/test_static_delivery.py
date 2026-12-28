from fastapi import FastAPI
from fastapi.testclient import TestClient

from tcode_agent.server._shared import ImmutableStaticFiles


def test_release_requires_lazy_worker_and_rejects_stale_assets(tmp_path, monkeypatch):
    import pytest
    from scripts import verify_release_artifacts as release

    monkeypatch.setattr(release, "ROOT", tmp_path)
    prefix = "tcode_agent/server/static/assets/"
    app, worker = prefix + "app-A.js", prefix + "pdf.worker-A.mjs"
    sdk = "packages/artifact-sdk/src/tcode_artifacts/__init__.py"
    files = {app, worker, sdk, "tcode_agent/workflow/templates/test.json",
             "tcode_agent/server/static/index.html", "tcode_agent/server/launcher.py"}
    for name in files:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(b"test")
    def check(members, wrong=None):
        return release._runtime_files(members, lambda n: b"bad" if n == wrong else b"test", "wheel")
    assert check(files | {"LICENSE"})["runtime_count"] == len(files)
    for name in files:
        with pytest.raises(release.ReleaseArtifactError, match="runtime mismatch"):
            check(files - {name})
        with pytest.raises(release.ReleaseArtifactError, match="content mismatch"):
            check(files, name)
    with pytest.raises(release.ReleaseArtifactError, match="app-B.js"):
        check(files | {prefix + "app-B.js"})


def test_private_or_ambiguous_archive_members_are_rejected():
    import pytest
    from scripts import verify_release_artifacts as release

    for name in (".tcode/auth.sqlite", "server/tasks.db-wal", "secrets.pem", "tmcp/runner.py",
                 "src//stale.py", "folder\\hidden", "../outside"):
        with pytest.raises(release.ReleaseArtifactError):
            release._safe_names({name}, label="candidate")


def test_large_hashed_assets_on_slow_connections(tmp_path):
    source = b"export const test = 35;\n" * 10000
    (tmp_path / "settings-A.js").write_bytes(source)
    app = FastAPI()
    app.mount("/", ImmutableStaticFiles(directory=tmp_path))
    with TestClient(app) as client:
        raw = client.get("/settings-A.js", headers={"Accept-Encoding": "br, gzip;q=0"})
        assert "content-encoding" not in raw.headers and raw.content == source
        zipped = client.get("/settings-A.js", headers={"Accept-Encoding": "gzip, deflate"})
        assert zipped.content == source and zipped.headers["content-encoding"] == "gzip"
        assert "immutable" in zipped.headers["cache-control"]
        assert "Accept-Encoding" in zipped.headers["vary"]
        cached = client.get("/settings-A.js", headers={"If-None-Match": zipped.headers["etag"]})
        assert cached.status_code == 304 and not cached.content
        resume = client.get("/settings-A.js", headers={"Range": "bytes=123-4567", "Accept-Encoding": "gzip"})
        assert resume.status_code == 206 and "content-encoding" not in resume.headers
        assert resume.content == source[123:4568]
        assert client.get("/other.js").status_code == 404


def test_previous_public_chunks_allow_pinned_panels_without_falling_back_to_old_html(tmp_path):
    import pytest

    current, previous = tmp_path / "assets", tmp_path / "previous"
    current.mkdir()
    previous.mkdir()
    (previous / "Panel-0Hbv0_zA.js").write_bytes(b"old chunk")
    (previous / "new-12345678.css").write_bytes(b"prior")
    (current / "new-12345678.css").write_bytes(b"latest")
    (previous / "index.html").write_bytes(b"old html")
    (previous / "index.js").write_bytes(b"unhashed")
    (previous / "index-12345678.map").write_bytes(b"sourcemap")
    (previous / "link-12345678.js").symlink_to(previous / "index.html")
    (previous / "sub").mkdir()
    (previous / "sub" / "Panel-12345678.js").write_bytes(b"other")
    with pytest.raises(ValueError):
        ImmutableStaticFiles(directory=current, previous="relative")
    app = FastAPI()
    app.mount("/assets", ImmutableStaticFiles(directory=current, previous=previous))
    with TestClient(app) as client:
        chunk = client.get("/assets/Panel-0Hbv0_zA.js")
        assert chunk.content == b"old chunk" and "immutable" in chunk.headers["cache-control"]
        assert client.get("/assets/new-12345678.css").content == b"latest"
        for path in ("index.html", "index.js", "index-12345678.map", "link-12345678.js", "sub/Panel-12345678.js"):
            assert client.get("/assets/" + path).status_code == 404
        assert client.get("/api/Panel-0Hbv0_zA.js").status_code == 404
        assert client.post("/assets/Panel-0Hbv0_zA.js").status_code == 405
    isolated = FastAPI()
    isolated.mount("/assets", ImmutableStaticFiles(directory=current))
    with TestClient(isolated) as client:
        assert client.get("/assets/Panel-0Hbv0_zA.js").status_code == 404
