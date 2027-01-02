#!/usr/bin/env python3
"""Validate TCode Python and npm release archives before publication."""

from __future__ import annotations

import argparse
import ast
import configparser
import hashlib
import json
import stat
import tarfile
import tomllib
import zipfile
from collections.abc import Collection
from email.parser import BytesParser
from pathlib import Path, PurePosixPath

from packaging.version import InvalidVersion, Version

if __package__:
    from .public_artifacts import Rejected, Scan
    from .sync_web_assets import check_sources
else:
    from public_artifacts import Rejected, Scan
    from sync_web_assets import check_sources


ROOT = Path(__file__).resolve().parents[1]
PLUGIN_CONTRACT_FILES = {
    "tcode_agent/plugins/contracts/plugin_api_v1.json",
    "tcode_agent/plugins/contracts/plugin_sdk_v1_readiness.json",
    "tcode_agent/plugins/contracts/provider_api_internal_v1.json",
}
PAPER_PLUGIN_FILES = {
    f"plugins/paper_research_workflow/{name}" for name in (
        "library.py", "text_safety.py", "plugin.py", "plugin.json", "config.schema.json",
        "mcp/paper_sources.json", "wiki/__init__.py", "wiki/store.py", "wiki/external_sources.py",
        "wiki/entity_extraction.py", "wiki/measurements.py", "runtime/pdf/extract_pdf_tables.py",
        "scripts/paper_library_ingest_worker.py",
    )
}


def _molstar_files() -> set[str]:
    version = json.loads((ROOT / "web" / "package.json").read_text(encoding="utf-8"))["dependencies"]["molstar"]
    vendor = f"tcode_agent/server/static/vendor/molstar-{version}"
    return {f"{vendor}/{name}" for name in ("molstar.js", "molstar.css", "LICENSE", "images/cells.jpg")}


class ReleaseArtifactError(RuntimeError):
    """Raised when a release archive violates the public package contract."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ReleaseArtifactError(message)


def _package_version() -> str:
    tree = ast.parse((ROOT / "tcode_agent" / "__init__.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if not any(isinstance(target, ast.Name) and target.id == "__version__" for target in node.targets):
            continue
        value = ast.literal_eval(node.value)
        if isinstance(value, str):
            return value
    raise ReleaseArtifactError("tcode_agent.__version__ is not a static string")


def _check_python_version(label: str, actual: str, expected: str) -> None:
    try:
        matches = Version(actual) == Version(expected)
    except InvalidVersion:
        matches = False
    _require(matches, f"{label} version {actual!r} does not match {expected!r}")


def verify_metadata() -> dict[str, str]:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    npm = json.loads((ROOT / "packages" / "tcode-agui-client" / "package.json").read_text(encoding="utf-8"))
    release_version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    python_version = str(pyproject["project"]["version"])
    import_version = _package_version()
    npm_version = str(npm["version"])

    for label, value in (
        ("pyproject.toml", python_version),
        ("tcode_agent.__version__", import_version),
    ):
        _check_python_version(label, value, release_version)
    for label, value in (
        ("npm package", npm_version),
        ("web/package.json", json.loads((ROOT / "web" / "package.json").read_text(encoding="utf-8"))["version"]),
        ("desktop/package.json", json.loads((ROOT / "desktop" / "package.json").read_text(encoding="utf-8"))["version"]),
    ):
        _require(value == release_version, f"{label} version {value!r} does not match VERSION {release_version!r}")

    project = pyproject["project"]
    _require(project.get("license") == "MIT", "Python package license must be MIT")
    _require(project.get("readme") == "README.md", "Python package README metadata is missing")
    _require({"Documentation", "Issues", "Source"} <= set(project.get("urls") or {}), "Python project URLs are incomplete")
    _require({"tcode", "benchthread", "tcode-server", "tcode-plugin"} <= set(project.get("scripts") or {}), "Python console scripts are incomplete")
    _require(all(project["scripts"][name] == "tcode_agent.cli:main" for name in ("tcode", "benchthread")),
             "CLI aliases must use the shared entrypoint")
    allowed = {"!.tcode/skills/" + name for name in json.loads((ROOT / "tcode_agent/skill/bundled.json").read_bytes())}
    rules = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    _require({line for line in rules if line.startswith("!.tcode")} == allowed,
             "Docker built-in skill exceptions must match bundled.json exactly")

    _require(npm.get("license") == "MIT", "npm package license must be MIT")
    _require(npm.get("sideEffects") is False, "npm package must declare sideEffects=false")
    _require(str((npm.get("engines") or {}).get("node") or ""), "npm Node.js engine is missing")
    _require((npm.get("publishConfig") or {}).get("access") == "public", "scoped npm package must publish with public access")
    _require({"repository", "homepage", "bugs", "keywords"} <= set(npm), "npm public metadata is incomplete")
    _require(set(npm.get("files") or []) == {"dist", "README.md", "LICENSE"}, "npm files allowlist changed")

    return {
        "release": release_version,
        "python": python_version,
        "npm": npm_version,
    }


def _safe_names(names: set[str], *, label: str) -> None:
    forbidden_directories = {
        ".git",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".venv",
        ".tcode",
        ".tcode-local",
        "tmcp",
        "node_modules",
    }
    forbidden_filenames = {
        ".coverage",
        ".npmrc",
        ".pypirc",
        "credentials.json",
        "id_ed25519",
        "id_rsa",
        "local.env",
    }
    for name in names:
        path = PurePosixPath(name)
        lowered_parts = {part.lower() for part in path.parts}
        lowered_name = path.name.lower()
        _require(not path.is_absolute() and ".." not in path.parts and "\\" not in name
                 and name == path.as_posix(), f"{label} contains unsafe path: {name}")
        _require("__pycache__" not in path.parts, f"{label} contains __pycache__: {name}")
        _require(path.name != ".DS_Store", f"{label} contains .DS_Store: {name}")
        _require(path.suffix not in {".pyc", ".pyo"}, f"{label} contains bytecode: {name}")
        _require(not forbidden_directories.intersection(lowered_parts), f"{label} contains cache or dependency directory: {name}")
        _require(
            lowered_name not in forbidden_filenames
            and lowered_name != ".env"
            and not lowered_name.startswith(".env.")
            and not lowered_name.startswith("config.local.")
            and path.suffix.lower() not in {".key", ".p12", ".pem", ".pfx", ".db", ".sqlite", ".sqlite3"}
            and not lowered_name.endswith(("-wal", "-shm", "-journal")),
            f"{label} contains local configuration or credential material: {name}",
        )


def _runtime_files(names: Collection[str], read, label: str) -> dict[str, object]:
    """Compare every runtime module and asset, including lazy chunks and the vendored SDK."""
    expected = set()
    prefixes = ("tcode_agent/server/static/", "tcode_agent/server/mobile/worker/",
                "tcode_agent/workflow/templates/",
                "packages/artifact-sdk/src/tcode_artifacts/")
    for prefix in prefixes:
        files = {p.relative_to(ROOT).as_posix() for p in (ROOT / prefix).rglob("*")
                 if p.is_file() and "__pycache__" not in p.parts and p.name != ".DS_Store"}
        _require(bool(files), f"missing reference files in {prefix}")
        expected.update(files)
    expected.update(p.relative_to(ROOT).as_posix() for p in (ROOT / "tcode_agent").rglob("*.py"))
    registry = "tcode_agent/skill/bundled.json"
    bundled = "tcode_agent/skill/bundled/skills/"
    expected.update({registry, "tcode.py"})
    expected.update(bundled + name for name in json.loads((ROOT / registry).read_bytes()))
    actual = {name for name in names if name.startswith((*prefixes, "tcode_agent/skill/bundled/")) or name in {registry, "tcode.py"}
              or (name.startswith("tcode_agent/") and name.endswith(".py"))}
    _require(actual == expected,
             f"{label} runtime mismatch: missing {sorted(expected - actual)}, extra {sorted(actual - expected)}")
    # Iterate in archive order so compressed tarballs are traversed sequentially.
    hashes = {}
    for name in names:
        if name not in actual:
            continue
        source = ROOT / (".tcode/skills/" + name[len(bundled):] if name.startswith(bundled) else name)
        data = source.read_bytes()
        _require(not source.is_symlink() and data == read(name),
                 f"{label} content mismatch: {name}")
        hashes[name] = hashlib.sha256(data).hexdigest()
    return {"runtime_count": len(actual), "runtime_sha256": hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()}


def _public_contents(path: Path, kind: str) -> None:
    scan = Scan()
    try:
        scan.archive(path, kind)
        scan.finish()
    except Rejected as exc:
        raise ReleaseArtifactError(str(exc)) from None
    except (OSError, ValueError, RuntimeError, tarfile.TarError, zipfile.BadZipFile, EOFError) as exc:
        raise ReleaseArtifactError(f"cannot read {kind} safely ({type(exc).__name__})") from None


def verify_wheel(path: Path, expected_version: str) -> dict[str, object]:
    _require(path.is_file() and path.suffix == ".whl", f"wheel does not exist: {path}")
    _public_contents(path, "wheel")
    with zipfile.ZipFile(path) as archive:
        members = [m for m in archive.infolist() if not m.is_dir()]
        names = {m.filename for m in members}
        _require(len(names) == len(members) and not any(stat.S_ISLNK(m.external_attr >> 16) for m in members),
                 "wheel contains duplicate or linked entries")
        _safe_names(names, label="wheel")
        metadata = [name for name in names if name.endswith(".dist-info/METADATA")]
        _require(len(metadata) == 1, "wheel must contain one METADATA file")
        _check_python_version("wheel", BytesParser().parsebytes(archive.read(metadata[0])).get("Version", ""), expected_version)
        entrypoints = metadata[0].removesuffix("METADATA") + "entry_points.txt"
        _require(entrypoints in names, "wheel console scripts are missing")
        commands = configparser.ConfigParser(interpolation=None)
        commands.read_string(archive.read(entrypoints).decode("utf-8"))
        _require(all(commands.get("console_scripts", script, fallback="") == "tcode_agent.cli:main"
                     for script in ("tcode", "benchthread")), "wheel CLI aliases are incomplete")
        runtime = _runtime_files(names, archive.read, "wheel")

    required = {
        "tcode.py",
        "tcode_agent/__init__.py",
        "tcode_agent/__main__.py",
        "tcode_agent/cli.py",
        "tcode_agent/acp/server.py",
        "tcode_agent/runtime/pdf_validation.py",
        "tcode_agent/protocol/schema/web-protocol-v1.schema.json",
        "tcode_agent/protocol/v2/schema/protocol.schema.json",
        "tcode_agent/plugin_sdk/schema/plugin-manifest-v2.schema.json",
        "tcode_agent/plugin_sdk/templates/python-plugin/plugin.json",
        "tcode_agent/server/static/index.html",
        "tcode_agent/server/static/desktop.html",
        "tcode_agent/server/static/molstar.html",
        "tcode_agent/server/static/phone.html",
        "tcode_agent/server/mobile/gateway.py",
        "tcode_agent/external_harness/runtimes/opencode/README.md",
        "tcode_agent/external_harness/schema/harness-runtime-v2.schema.json",
        "tcode_agent/external_harness/provider.py",
        "tcode_agent/external_harness/conformance/runner.py",
    } | _molstar_files() | PLUGIN_CONTRACT_FILES | PAPER_PLUGIN_FILES
    missing = sorted(required - names)
    _require(not missing, f"wheel is missing required files: {missing}")
    _require(any(".dist-info/licenses/LICENSE" in name for name in names), "wheel license is missing")
    return {"path": str(path), "files": len(names), **runtime}


def _tar_names(archive: tarfile.TarFile) -> set[str]:
    names = set()
    for member in archive:
        if member.isdir():
            continue
        _require(member.isfile() and member.name not in names, "tarball contains duplicate or non-regular entries")
        names.add(member.name)
    return names


def _strip_archive_root(names: set[str]) -> set[str]:
    stripped: set[str] = set()
    for name in names:
        parts = PurePosixPath(name).parts
        if len(parts) > 1:
            stripped.add(PurePosixPath(*parts[1:]).as_posix())
    return stripped


def verify_sdist(path: Path, expected_version: str) -> dict[str, object]:
    _require(path.is_file() and path.name.endswith(".tar.gz"), f"sdist does not exist: {path}")
    _public_contents(path, "sdist")
    with tarfile.open(path, mode="r:*") as archive:
        raw_names = _tar_names(archive)
        _safe_names(raw_names, label="sdist")
        metadata = [name for name in raw_names if name.endswith("/PKG-INFO") and name.count("/") == 1]
        _require(len(metadata) == 1, "sdist must contain one top-level PKG-INFO file")
        with archive.extractfile(metadata[0]) as stream:
            _check_python_version("sdist", BytesParser().parse(stream).get("Version", ""), expected_version)
        prefix = metadata[0].split("/")[0] + "/"
        _require(all(k.startswith(prefix) for k in raw_names), "sdist contains multiple roots")
        entries = {m.name[len(prefix):]: m for m in archive.getmembers() if m.isfile()}
        def contents(name):
            with archive.extractfile(entries[name]) as stream:
                return stream.read()
        _require("scripts/skill_build.py" in entries and contents("scripts/skill_build.py") ==
                 (ROOT / "scripts/skill_build.py").read_bytes(), "sdist skill builder mismatch")
        runtime = _runtime_files(entries.keys(), contents, "sdist")
    names = _strip_archive_root(raw_names)
    required = {
        "LICENSE",
        "README.md",
        "VERSION",
        "pyproject.toml",
        "tcode.py",
        "tcode_agent/__main__.py",
        "tcode_agent/cli.py",
        "tcode_agent/acp/server.py",
        "tcode_agent/runtime/pdf_validation.py",
        "tcode_agent/protocol/v2/schema/protocol.schema.json",
        "tcode_agent/server/static/index.html",
    } | _molstar_files() | PLUGIN_CONTRACT_FILES | PAPER_PLUGIN_FILES
    missing = sorted(required - names)
    _require(not missing, f"sdist is missing required files: {missing}")
    return {"path": str(path), "files": len(raw_names), **runtime}


def verify_npm_tarball(path: Path, expected_version: str) -> dict[str, object]:
    _require(path.is_file() and path.suffix == ".tgz", f"npm tarball does not exist: {path}")
    _public_contents(path, "npm")
    required = {
        "package/package.json",
        "package/README.md",
        "package/LICENSE",
        "package/dist/index.js",
        "package/dist/index.d.ts",
    }
    with tarfile.open(path, mode="r:*") as archive:
        names = _tar_names(archive)
        _safe_names(names, label="npm tarball")
        missing = sorted(required - names)
        _require(not missing, f"npm tarball is missing required files: {missing}")
        with archive.extractfile("package/package.json") as stream:
            version = json.load(stream).get("version")
    _require(version == expected_version, f"npm archive version {version!r} does not match {expected_version!r}")
    allowed_files = {"package/package.json", "package/README.md", "package/LICENSE"}
    unexpected = sorted(name for name in names if name not in allowed_files and not name.startswith("package/dist/"))
    _require(not unexpected, f"npm tarball contains files outside the public allowlist: {unexpected}")
    _require(not any("/src/" in name or "/node_modules/" in name for name in names), "npm tarball contains source or node_modules")
    return {"path": str(path), "files": len(names)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel", type=Path)
    parser.add_argument("--sdist", type=Path)
    parser.add_argument("--npm-tarball", type=Path)
    parser.add_argument("--print-version", action="store_true", help="only print the validated release version")
    args = parser.parse_args()
    if args.wheel or args.sdist:
        try:
            check_sources(ROOT)
        except ValueError as exc:
            raise ReleaseArtifactError(str(exc)) from exc

    metadata = verify_metadata()
    report: dict[str, object] = {"schema": "tcode.release-artifacts.v1", "metadata": metadata}
    if args.wheel:
        report["wheel"] = verify_wheel(args.wheel.resolve(), metadata["python"])
    if args.sdist:
        report["sdist"] = verify_sdist(args.sdist.resolve(), metadata["python"])
    if args.npm_tarball:
        report["npm"] = verify_npm_tarball(args.npm_tarball.resolve(), metadata["npm"])
    print(metadata["release"] if args.print_version else json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ReleaseArtifactError as exc:
        raise SystemExit(f"release artifact verification failed: {exc}") from exc
