import json
import os
import subprocess
import sys
from pathlib import Path
from shutil import copy2

import pytest


ROOT = Path(__file__).resolve().parents[2]


def _copy_files(destination, *files):
    for name in files:
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        copy2(ROOT / name, target)


def _executable(path, text):
    path.write_text("#!/bin/sh\n" + text)
    path.chmod(0o755)


@pytest.mark.skipif(os.name != "posix", reason="installer uses a POSIX shell and venv layout")
@pytest.mark.parametrize("fail_install", [False, True])
def test_install_stages_fresh_assets_and_preserves_checkout(tmp_path, fail_install):
    checkout = tmp_path / "checkout"
    _copy_files(checkout, "scripts/install_tcode.sh", "LICENSE", "MANIFEST.in", "README.md", "VERSION", "pyproject.toml")
    _copy_files(checkout, "plugins/paper_research_workflow/wiki/__init__.py")
    bundled = checkout / "tcode_agent" / "server" / "static"
    bundled.mkdir(parents=True)
    (bundled / "index.html").write_text("checkout assets")
    (bundled / "obsolete.js").touch()
    dist = checkout / "web" / "dist"
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("new build")
    (dist / "desktop.html").touch()
    init_marker = tmp_path / "initialized"
    _executable(checkout / "scripts" / "init_local_config.sh", 'touch "$TCODE_TEST_INIT"\n')

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _executable(bin_dir / "npm", "exit 0\n")
    _executable(bin_dir / "test-python", """
if [ "$1" = "-m" ] && [ "$2" = "venv" ]; then
    mkdir -p "$3/bin"
    ln -s "$TCODE_TEST_PYTHON" "$3/bin/python"
    exit 0
fi
exec "$TCODE_TEST_PYTHON" "$@"
""")
    fake_pip = tmp_path / "modules" / "pip"
    fake_pip.mkdir(parents=True)
    (fake_pip / "__init__.py").touch()
    (fake_pip / "__main__.py").write_text("""
import os
from pathlib import Path
import sys

if "--no-deps" in sys.argv:
    assert sys.argv[-1].endswith("[full]")
    stage = Path(sys.argv[-1].removesuffix("[full]"))
    static = stage / "tcode_agent/server/static"
    assert (static / "index.html").read_text() == "new build"
    assert (static / "desktop.html").is_file() and not (static / "obsolete.js").exists()
    assert (stage / "plugins/paper_research_workflow/wiki/__init__.py").is_file()
    Path(os.environ["TCODE_TEST_STAGE"]).write_text(str(stage))
    sys.exit(int(os.environ["TCODE_TEST_FAIL_INSTALL"]))
if "--require-hashes" in sys.argv:
    assert Path(sys.argv[-1]).name == "requirements-full.lock"
""")
    stage_record = tmp_path / "stage-record"
    result = subprocess.run(
        ["bash", str(checkout / "scripts/install_tcode.sh"), "--full"],
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "PYTHONPATH": str(fake_pip.parent),
            "PYTHON_BIN": str(bin_dir / "test-python"),
            "TCODE_VENV_DIR": str(tmp_path / "venv"),
            "TCODE_TEST_PYTHON": sys.executable,
            "TCODE_TEST_INIT": str(init_marker),
            "TCODE_TEST_STAGE": str(stage_record),
            "TCODE_TEST_FAIL_INSTALL": str(int(fail_install)),
        },
        capture_output=True, text=True, timeout=30,
    )
    assert stage_record.is_file(), result.stderr
    assert not Path(stage_record.read_text()).exists()
    assert result.returncode == int(fail_install), result.stderr
    assert init_marker.exists() != fail_install
    assert (bundled / "index.html").read_text() == "checkout assets"
    assert (bundled / "obsolete.js").is_file()


@pytest.mark.skipif(os.name != "posix", reason="tag entry point uses Bash")
def test_tag_uses_shared_release_metadata_check(tmp_path):
    _copy_files(
        tmp_path, "scripts/tag_release.sh", "scripts/verify_release_artifacts.py",
        "VERSION", "pyproject.toml", "tcode_agent/__init__.py",
        "packages/tcode-agui-client/package.json", "web/package.json", "desktop/package.json",
    )
    environment = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "PYTHON_BIN": sys.executable,
    }

    def git(*args):
        result = subprocess.run(["git", *args], cwd=tmp_path, env=environment, check=True, capture_output=True, text=True)
        return result.stdout.strip()

    def tag():
        return subprocess.run(
            ["bash", str(tmp_path / "scripts/tag_release.sh")], cwd=tmp_path,
            env=environment, capture_output=True, text=True, timeout=15,
        )

    git("init", "-q")
    git("config", "user.name", "Release fixture")
    git("config", "user.email", "fixture@example.invalid")
    desktop = tmp_path / "desktop/package.json"
    original = desktop.read_text()
    desktop.write_text(json.dumps({**json.loads(original), "version": "0.0.1"}))
    git("add", ".")
    git("commit", "-qm", "Version drift")
    rejected = tag()
    assert rejected.returncode == 1 and "desktop/package.json" in rejected.stderr
    assert git("tag", "--list") == ""

    desktop.write_text(original)
    git("add", ".")
    git("commit", "-qm", "Consistent versions")
    release_tag = "v" + (tmp_path / "VERSION").read_text().strip()
    created = tag()
    assert created.returncode == 0, created.stderr
    assert git("cat-file", "-t", f"refs/tags/{release_tag}") == "tag"
    assert tag().returncode == 1
