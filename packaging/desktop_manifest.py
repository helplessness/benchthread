"""Build and check the relocatable, offline desktop runtime."""
from __future__ import annotations

from email.parser import BytesParser
import hashlib
import importlib.metadata
import json
from pathlib import Path
import platform
import sys
import tomllib
import zipfile


SDK = Path("packages/artifact-sdk/src/tcode_artifacts")
MANIFEST = "desktop-runtime.json"
REQUIRED = ("client.py", "space.py", "transfers.py", "workspace.py", "__init__.py")


def _check(condition, message):
    if not condition:
        raise ValueError(message)


def _sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _inventory(folder, *, modules=False):
    items = {}
    for file in folder.rglob("*"):
        rel = file.relative_to(folder)
        _check(not file.is_symlink(), f"invalid runtime link {rel}")
        if "__pycache__" in rel.parts or file.name == ".DS_Store" or file.is_dir():
            continue
        if modules and file.suffix != ".py":
            continue
        _check(file.is_file() and file.resolve() == file, f"invalid runtime file {rel}")
        items[rel.as_posix()] = _sha(file)
    _check(items, f"missing {folder.name}")
    return items


def _payload(sdk, web, templates):
    modules = _inventory(sdk, modules=True)
    _check(set(REQUIRED) <= modules.keys(), "incomplete file SDK")
    assets = _inventory(web)
    _check({"desktop.html", "index.html", "molstar.html", "phone.html"} <= assets.keys(), "missing Web entry")
    return {"modules": modules, "web": assets, "templates": _inventory(templates)}


def _dependencies():
    return {name: importlib.metadata.version(name) for name in ("httpx", "fastmcp", "pydantic")}


def prepare(root: Path, wheel: Path, stage: Path):
    """Take only SDK modules matching both the wheel and the release checkout."""
    src = root / SDK
    payload = _payload(src, root / "web/dist", root / "tcode_agent/workflow/templates")
    with zipfile.ZipFile(wheel) as archive:
        entries = archive.namelist()
        _check(len(set(entries)) == len(entries), "duplicate SDK wheel entry")
        [metadata] = [name for name in entries if name.endswith(".dist-info/METADATA")]
        package = BytesParser().parsebytes(archive.read(metadata))
        with (root / "packages/artifact-sdk/pyproject.toml").open("rb") as spec:
            version = tomllib.load(spec)["project"]["version"]
        _check(package.get_all("Name") == ["tcode-artifact-sdk"]
               and package.get_all("Version") == [version], "wrong SDK wheel")
        expected = {"tcode_artifacts/" + k for k in payload["modules"]}
        _check({k for k in entries if ".dist-info/" not in k} == expected, "SDK wheel inventory mismatch")
        for rel, digest in payload["modules"].items():
            data = archive.read("tcode_artifacts/" + rel)
            _check(hashlib.sha256(data).hexdigest() == digest, f"wrong SDK module {rel}")
            path = stage / SDK / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as dst:
                dst.write(data)
    report = dict(payload, version=package["Version"], wheel_sha256=_sha(wheel),
                  dependencies=_dependencies(), architecture=platform.machine())
    with (stage / MANIFEST).open("x", encoding="utf-8") as stream:
        json.dump(report, stream, sort_keys=True)


def verify_runtime(root: Path, executable: Path):
    expected = json.loads((root / MANIFEST).read_bytes())
    _check(_sha(executable) == (executable.parent / "backend.sha256").read_text().strip(),
           "wrong backend executable")
    actual = _payload(root / SDK, root / "tcode_agent/server/static", root / "tcode_agent/workflow/templates")
    for key, files in actual.items():
        _check(expected[key] == files, f"bundled {key} mismatch")
    _check(_dependencies() == expected["dependencies"], "wrong dependencies")
    _check(platform.machine() == expected["architecture"], "wrong architecture")
    return expected


def inspect_bundle():
    _check(getattr(sys, "frozen", False), "expected installed backend")
    root, exe = Path(sys._MEIPASS).resolve(), Path(sys.executable).resolve()
    expected = verify_runtime(root, exe)
    # Startup imports the site provider before the backend can report ready.
    import tcode_agent.providers.site  # noqa: F401
    from tcode_agent.artifact_sdk import sdk

    package = sdk()
    from tcode_artifacts import transfers, workspace

    _check(Path(package.__file__) == root / SDK / "__init__.py"
           and package.__version__ == expected["version"], "wrong SDK origin or version")
    _check(all(Path(m.__file__).parent == root / SDK for m in (transfers, workspace)), "mixed SDK")
    return {"backend": str(exe), "backend_sha256": _sha(exe), "architecture": expected["architecture"],
            "sdk": package.__file__, "version": package.__version__, "wheel_sha256": expected["wheel_sha256"],
            "dependencies": expected["dependencies"], "manifest_sha256": _sha(root / MANIFEST),
            "files": {k: len(expected[k]) for k in ("web", "modules", "templates")}, "verified": True}


if __name__ == "__main__":
    prepare(Path(__file__).resolve().parents[1], Path(sys.argv[1]), Path(sys.argv[2]))
