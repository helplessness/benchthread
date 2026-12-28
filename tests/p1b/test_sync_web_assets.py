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


@pytest.mark.parametrize("phase", ["build", "install"])
def test_concurrent_source_edit_keeps_both_previous_trees_and_the_edit(root, monkeypatch, phase):
    source = root / "web/src/index.ts"
    source.parent.mkdir()
    source.write_text("before")
    before = [assets.manifest(root / key) for key in assets.OUTPUTS]
    check = assets.check

    def change_during_check(folder):
        result = check(folder)
        if (phase == "install") == (folder == root):
            source.write_text("concurrent edit")
        return result

    monkeypatch.setattr(assets, "check", change_during_check)
    with pytest.raises(RuntimeError, match="sources changed"):
        assets.sync(root)
    assert source.read_text() == "concurrent edit"
    assert before == [assets.manifest(root / key) for key in assets.OUTPUTS]
    assert not list(root.glob(".web-build-*"))


def test_first_build_can_populate_vendor_but_still_checks_packaged_bytes(root, monkeypatch):
    build = assets.subprocess.run

    def prepare(command, **opts):
        viewer = root / "web/public/vendor/molstar-5.11.0/molstar.js"
        viewer.parent.mkdir(parents=True)
        viewer.write_text("prepared")
        build(command, **opts)
        target = Path(command[-1]) / viewer.relative_to(root / "web/public")
        target.parent.mkdir(parents=True)
        target.write_bytes(viewer.read_bytes())

    monkeypatch.setattr(assets.subprocess, "run", prepare)
    assert assets.sync(root) == 5
    (root / assets.OUTPUTS[1] / "vendor/molstar-5.11.0/molstar.js").write_text("stale")
    with pytest.raises(ValueError, match="molstar.js"):
        assets.check(root)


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
