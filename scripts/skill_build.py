"""Stage reviewed built-in Skills without searching user or workspace directories."""
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

PACKAGE = Path("tcode_agent/skill")
TARGET = PACKAGE / "bundled/skills"


def assets(root):
    names = json.loads((root / PACKAGE / "bundled.json").read_text(encoding="utf-8"))
    if not isinstance(names, list) or not names or len(names) != len(set(names)):
        raise ValueError("Expected unique built-in skill assets")
    source = root / ".tcode/skills"
    if not source.exists() and (root / "PKG-INFO").is_file():
        # A source distribution already contains the selected files.
        source = root / TARGET
    for name in names:
        relative = Path(name)
        path = source / relative
        if (relative.is_absolute() or len(relative.parts) < 2 or ".." in relative.parts
                or relative.as_posix() != name or "\\" in name
                or path.resolve(strict=True) != path or not path.is_file()):
            raise ValueError("Invalid built-in skill asset")
        yield path, relative


def copy_assets(root, destination):
    for path, name in assets(root):
        out = Path(destination) / name
        if out.resolve() != out.absolute():
            raise ValueError("Linked skill build output")
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, out)


if __name__ == "__main__":
    # Staging happens before pip installs the isolated build requirements.
    import sys

    copy_assets(Path(__file__).resolve().parents[1], Path(sys.argv[1]).resolve())
    raise SystemExit(0)


from setuptools.command.bdist_wheel import bdist_wheel
from setuptools.command.build_py import build_py
from setuptools.command.sdist import sdist


def stage(destination):
    copy_assets(Path.cwd(), Path(destination) / TARGET)


class BuildPy(build_py):
    def run(self):
        super().run()
        if not self.editable_mode:
            stage(self.build_lib)


class Sdist(sdist):
    def make_release_tree(self, base_dir, files):
        super().make_release_tree(base_dir, files)
        stage(base_dir)


class Wheel(bdist_wheel):
    def run(self):
        if self.skip_build:
            return super().run()
        # setuptools otherwise copies all of build/lib, including removed
        # modules and obsolete hashed UI chunks. Never delete a shared build.
        with TemporaryDirectory(prefix="tcode-wheel-") as work:
            # macOS aliases /var to /private/var. Canonicalize only the new
            # private root so stage() still rejects links inside the build.
            root = Path(work).resolve(strict=True)
            build = self.reinitialize_command("build", reinit_subcommands=True)
            build.build_base = str(root / "build")
            self.bdist_dir = str(root / "wheel")
            super().run()
