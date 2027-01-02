"""Exercise Mac artifact invariants without PyInstaller or a running application."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import shutil
import zipfile

import pytest


@pytest.fixture
def release(tmp_path):
    file = Path(__file__).resolve().parents[2] / "packaging/desktop_manifest.py"
    spec = importlib.util.spec_from_file_location("desktop_manifest", file)
    checker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checker)
    source = tmp_path.resolve() / "source"
    for directory, names in (
        (checker.SDK, (*checker.REQUIRED, "compute.py")),
        ("web/dist", ("desktop.html", "index.html", "molstar.html", "phone.html", "chunk.js")),
        ("tcode_agent/workflow/templates", ("workflow.yaml",)),
    ):
        (source / directory).mkdir(parents=True)
        for name in names:
            (source / directory / name).write_bytes(name.encode())
    (source / "packages/artifact-sdk/pyproject.toml").write_text('[project]\nversion = "1.2"\n')
    wheel = tmp_path / "candidate.whl"

    def build(*, version="1.2", extra=None, stale=None):
        with zipfile.ZipFile(wheel, "w") as z:
            z.writestr("test.dist-info/METADATA", f"Name: tcode-artifact-sdk\nVersion: {version}\n")
            for item in (source / checker.SDK).iterdir():
                z.writestr("tcode_artifacts/" + item.name, b"wrong" if item.name == stale else item.read_bytes())
            if extra:
                z.writestr(extra, "extra")
    build()
    return checker, source, wheel, build


def test_release_cannot_omit_mobile_entry(release):
    checker, source, wheel, _ = release
    (source / "web/dist/phone.html").unlink()
    with pytest.raises(ValueError, match="missing Web entry"):
        checker.prepare(source, wheel, source.parent / "inputs")


def test_installed_checks_run_without_checkout_and_reject_mixed_payload(release, monkeypatch):
    checker, source, wheel, _ = release
    stage = source.parent / "install"
    checker.prepare(source, wheel, stage)
    shutil.copytree(source / "web/dist", stage / "tcode_agent/server/static")
    shutil.copytree(source / "tcode_agent/workflow/templates", stage / "tcode_agent/workflow/templates")
    shutil.rmtree(source)
    wheel.unlink()
    exe = stage / "backend"
    exe.write_bytes(b"executable")
    (stage / "backend.sha256").write_text(checker._sha(exe))
    for item in (exe, stage / checker.SDK / "client.py", stage / "tcode_agent/server/static/chunk.js",
                 stage / "tcode_agent/server/static/phone.html",
                 stage / "tcode_agent/workflow/templates/workflow.yaml"):
        data = item.read_bytes()
        item.write_bytes(b"stale")
        with pytest.raises(ValueError, match="wrong backend|mismatch"):
            checker.verify_runtime(stage, exe)
        item.write_bytes(data)
    report = checker.verify_runtime(stage, exe)
    assert report["version"] == "1.2" and "chunk.js" in report["web"]
    monkeypatch.setattr(checker, "_dependencies", lambda: {})
    with pytest.raises(ValueError, match="wrong dependencies"):
        checker.verify_runtime(stage, exe)
