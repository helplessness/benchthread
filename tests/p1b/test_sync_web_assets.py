import os
from pathlib import Path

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
    expected = {*assets.ENTRIES, "assets/new.js"}
    assert {"index.html", "desktop.html", "molstar.html"} <= expected
    assert assets.sync(root) == len(expected)
    assert assets.check(root) == len(expected)
    assert set(assets.manifest(dist)) == set(assets.manifest(static)) == expected
    assert not extra.exists() and not (static / "assets/old.js").exists()
    # Identical trees can still lack an icon referenced by the HTML shell.
    for folder in (dist, static):
        entry = folder / "index.html"
        entry.write_text('<link rel="icon" href="/favicon.ico">' + entry.read_text())
    with pytest.raises(ValueError, match="Incomplete UI entry: index.html"):
        assets.check(root)
    for folder in (dist, static):
        (folder / "favicon.ico").write_bytes(b"icon")
    assert assets.check(root) == len(expected) + 1
    (static / "assets/new.js").write_text("different bytes")
    with pytest.raises(ValueError, match="new.js"):
        assets.check(root)


def test_clean_checkout_without_dist(root):
    assets.shutil.rmtree(root / "web/dist")
    with pytest.raises(ValueError, match="Missing web/dist.*run build"):
        assets.check(root)
    assert not (root / "web/dist").exists()
    assert assets.sync(root) == len(assets.ENTRIES) + 1
    assert assets.check(root) == len(assets.ENTRIES) + 1


def test_matching_outputs_do_not_hide_stale_sources(root):
    source = root / "web/src/page.ts"
    source.parent.mkdir()
    source.write_text("const title = 'first'")
    assets.sync(root)
    source.write_text("const title = 'updated'")
    os.utime(source, (1, 1))  # A restored source may predate both output trees.
    with pytest.raises(ValueError, match="Outdated Web UI"):
        assets.check(root)
    assert assets.sync(root) == assets.check(root)
    source.unlink()
    with pytest.raises(ValueError, match="Outdated Web UI"):
        assets.check(root)
    assert assets.sync(root) == assets.check(root)
    for folder in assets.OUTPUTS:
        (root / folder / "assets/new.js").write_text("older build")
    with pytest.raises(ValueError, match="Outdated Web UI"):
        assets.check(root)
    with pytest.raises(ValueError, match="Outdated Web UI"):
        assets.check_sources(root)
