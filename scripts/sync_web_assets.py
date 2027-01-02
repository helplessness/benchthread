"""Compare both UI trees, or build once and replace the two generated directories."""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
OUTPUTS = ("web/dist", "tcode_agent/server/static")
ENTRIES = ("index.html", "desktop.html", "molstar.html", "phone.html")
# Keep the seal outside both trees so an independent Vite build still compares
# byte-for-byte with packaged assets and no source metadata is served.
SOURCE_STAMP = "web/static.sha256"


def manifest(folder: Path, *, generated: Path | None = None) -> dict[str, bytes]:
    if folder.resolve() != folder or (folder.exists() and not folder.is_dir()):
        raise ValueError(f"Expected a real directory: {folder}")
    files = {}
    for p in folder.rglob("*"):
        if p.is_symlink() or not (p.is_file() or p.is_dir()):
            raise ValueError(f"Unexpected asset type: {p}")
        if generated is not None and generated in p.parents:
            continue
        if p.is_file() and p.name != ".DS_Store":
            files[p.relative_to(folder).as_posix()] = hashlib.sha256(p.read_bytes()).digest()
    return files


def build_inputs(root: Path) -> dict[str, bytes]:
    """Watch the editable sources. Prebuild populates the pinned Mol* vendor directory."""
    web = root / "web"
    files = {}
    for name in ("src", "scripts", "public"):
        generated = web / "public/vendor/molstar-5.11.0" if name == "public" else None
        for path, digest in manifest(web / name, generated=generated).items():
            files[f"web/{name}/{path}"] = digest
    for path in (*web.glob("*.html"), *web.glob("*.json"), web / "vite.config.ts",
                 root / "packages/tcode-panel-sdk/index.js"):
        if path.is_file():
            files[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).digest()
    return files


def _source_stamp(inputs: dict[str, bytes], output: dict[str, bytes]) -> bytes:
    digest = hashlib.sha256()
    for files in (inputs, output):
        for name, value in sorted(files.items()):
            digest.update(name.encode("utf-8") + b"\0" + value)
        digest.update(b"\0")
    return digest.hexdigest().encode("ascii") + b"\n"


def _read_stamp(root: Path) -> bytes | None:
    stamp = root / SOURCE_STAMP
    if stamp.is_symlink():
        raise ValueError("Linked Web UI stamp")
    return stamp.read_bytes() if stamp.exists() else None


def check_sources(root: Path, packaged: dict[str, bytes] | None = None) -> None:
    # Both generated trees can agree while the source checkout has moved on.
    if (root / "web/src").is_dir():
        if packaged is None:
            packaged = manifest(root / OUTPUTS[1])
        if _read_stamp(root) != _source_stamp(build_inputs(root), packaged):
            raise ValueError("Outdated Web UI. Run npm --prefix web run build:sync.")


def check(root: Path) -> int:
    dist, packaged = (root / p for p in OUTPUTS)
    if not dist.is_dir():
        raise ValueError("Missing web/dist. Run npm --prefix web run build first.")
    if not packaged.is_dir():
        raise ValueError("Missing tcode_agent/server/static. Restore the packaged assets from Git.")
    files, other = manifest(dist), manifest(packaged)
    different = sorted(p for p in files.keys() | other.keys() if files.get(p) != other.get(p))
    if different:
        raise ValueError(f"{len(different)} differing static files: {', '.join(different[:5])}")
    check_sources(root, other)
    for name in ENTRIES:
        if name not in files:
            raise ValueError(f"Missing entry: {name}")
        html = (dist / name).read_text(encoding="utf-8")
        refs = re.findall(r'(?:src|href)="/((?:assets|vendor)/[^"?#]+|favicon\.ico(?=["?#]))', html)
        if not any(r.endswith(".js") for r in refs) or set(refs) - files.keys():
            raise ValueError(f"Incomplete UI entry: {name}")
    return len(files)


def sync(root: Path) -> int:
    old = {name: manifest(root / name) for name in OUTPUTS}
    stamp = _read_stamp(root)
    outputs = (*OUTPUTS, SOURCE_STAMP) if (root / "web/src").is_dir() else OUTPUTS
    inputs = build_inputs(root)
    stage = Path(tempfile.mkdtemp(prefix=".web-build-", dir=root))
    try:
        dist, packaged = (stage / p for p in OUTPUTS)
        npm = shutil.which("npm")
        if not npm:
            raise RuntimeError("npm is required to build the Web UI")
        subprocess.run(
            [npm, "run", "build", "--", "--outDir", str(dist)],
            cwd=root / "web", check=True,
        )
        produced = manifest(dist)  # Reject links before copying, including links in public/.
        if SOURCE_STAMP in outputs:
            (stage / SOURCE_STAMP).write_bytes(_source_stamp(inputs, produced))
        shutil.copytree(dist, packaged)
        check(stage)
        if inputs != build_inputs(root):
            raise RuntimeError("UI sources changed during the build. Run build:sync again.")
        if _read_stamp(root) != stamp or any(manifest(root / name) != old[name] for name in OUTPUTS):
            raise RuntimeError("UI output changed during build. Retry after the other build finishes.")
        replaced = []
        try:
            for name in outputs:
                target, backup = root / name, stage / "previous" / name
                if target.exists():
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    target.rename(backup)
                replaced.append(name)
                (stage / name).rename(target)
            count = check(root)
            if inputs != build_inputs(root):
                raise RuntimeError("UI sources changed during installation. Run build:sync again.")
        except BaseException:
            for name in reversed(replaced):
                target, backup = root / name, stage / "previous" / name
                if target.exists():
                    target.rename(stage / name)
                if backup.exists():
                    backup.rename(target)
            raise
    except BaseException:
        # Keep the only surviving copy if the filesystem also prevented rollback.
        if not any((stage / "previous" / name).exists() for name in outputs):
            shutil.rmtree(stage)
        raise
    shutil.rmtree(stage)
    return count


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="replace web/dist and packaged static assets")
    args = parser.parse_args()
    try:
        n = sync(ROOT) if args.write else check(ROOT)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"{exc}\n")
    print(f"Matched {n} static files")
