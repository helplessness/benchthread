from pathlib import Path
import subprocess

import pytest

from scripts import sync_web_assets as assets


def write_ui(folder, name="new.js"):
    (folder / "assets").mkdir(parents=True, exist_ok=True)
    for entry in assets.ENTRIES:
        (folder / entry).write_text(f'<script src="/assets/{name}"></script>')
    (folder / "assets" / name).write_text(name)


@pytest.fixture
def root(tmp_path, monkeypatch):
    tmp_path = tmp_path.resolve()
    for folder in assets.OUTPUTS:
        write_ui(tmp_path / folder, "old.js")
    monkeypatch.setattr(assets.shutil, "which", lambda _: "npm")
    def build(cmd, *, cwd, check):
        assert cwd == tmp_path / "web" and check
        assert cmd[:-1] == ["npm", "run", "build", "--", "--outDir"]
        write_ui(Path(cmd[-1]))
    monkeypatch.setattr(assets.subprocess, "run", build)
    return tmp_path


def test_exact_tree_replaces_stale_chunks_and_detects_drift(root):
    dist, static = (root / p for p in assets.OUTPUTS)
    extra = dist / "assets/z.js"
    extra.touch()
    with pytest.raises(ValueError, match="z.js"):
        assets.check(root)
    assert extra.exists()
    assert assets.sync(root) == 4
    assert assets.check(root) == 4
    assert not extra.exists() and not (static / "assets/old.js").exists()
    (static / "assets/new.js").write_text("different bytes")
    with pytest.raises(ValueError, match="new.js"):
        assets.check(root)


def test_clean_checkout_without_dist(root):
    assets.shutil.rmtree(root / "web/dist")
    assert assets.sync(root) == 4
    assert assets.check(root) == 4


@pytest.mark.parametrize("case", ["failed", "missing", "broken", "race", "second_rename", "link"])
def test_old_build_survives_errors(root, monkeypatch, case):
    static = root / assets.OUTPUTS[1]
    before = {folder: assets.manifest(root / folder) for folder in assets.OUTPUTS}
    def build(cmd, **_kwargs):
        folder = Path(cmd[-1])
        if case == "failed":
            raise subprocess.CalledProcessError(1, cmd)
        write_ui(folder)
        if case == "missing":
            (folder / "desktop.html").unlink()
        elif case == "broken":
            (folder / "assets/new.js").unlink()
        elif case == "race":
            (static / "other-edit.js").touch()
        elif case == "link":
            (folder / "assets/link").symlink_to(static / "assets/old.js")
    real_rename = Path.rename
    def rename(src, dst):
        if case == "second_rename" and dst == static and "previous" not in src.parts:
            raise OSError("install failure")
        return real_rename(src, dst)
    monkeypatch.setattr(assets.subprocess, "run", build)
    monkeypatch.setattr(Path, "rename", rename)
    with pytest.raises((ValueError, OSError, RuntimeError, subprocess.CalledProcessError)):
        assets.sync(root)
    if case == "race":
        (static / "other-edit.js").unlink()
    assert all(assets.manifest(root / folder) == before[folder] for folder in assets.OUTPUTS)
    assert not list(root.glob(".web-build-*"))
