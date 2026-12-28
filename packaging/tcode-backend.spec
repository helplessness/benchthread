import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

from tcode_agent.runtime.pdf_validation import PDF_VALIDATOR_RESOURCE
from tcode_agent.runtime.plugin_admission import official_plugin_directories

ROOT = Path(SPECPATH).parent
WEB_DIST = ROOT / "web" / "dist"


def tree(source: Path, destination: str, *, excluded=()):
    result = []
    for directory, subdirectories, filenames in os.walk(source):
        subdirectories[:] = sorted(name for name in subdirectories if name not in excluded)
        parent = Path(directory)
        target = str(Path(destination) / parent.relative_to(source))
        for filename in sorted(filenames):
            if filename == ".DS_Store" or filename in excluded:
                continue
            path = parent / filename
            if not path.is_symlink() and path.is_file():
                result.append((str(path), target))
    return result


datas = [
    item
    for item in collect_data_files("tcode_agent", include_py_files=False)
    if "/server/static/" not in item[0]
]
datas += tree(WEB_DIST, "tcode_agent/server/static")
inputs = ROOT / "build/.desktop-backend-build.lock/inputs"
datas += tree(inputs / "packages", "packages")
datas.append((str(inputs / "desktop-runtime.json"), "."))
datas.append((str(ROOT / "tcode_agent/tools/text_search.py"), "tcode_agent/tools"))
PLUGIN_BUILD_ONLY = {
    ".cache", ".gitignore", "__pycache__", "docs", "evals", "examples", "prototype", "tests",
    # These directories hold operator-supplied data and local drafts.
    "knowledge", "knowledge-drafts",
}
for name in official_plugin_directories():
    plugin = ROOT / "plugins" / name
    if plugin.is_symlink() or not (plugin / "plugin.json").is_file():
        raise FileNotFoundError(f"missing official plugin manifest: {plugin}")
    excluded = PLUGIN_BUILD_ONLY
    if name == "enzyme_entity_discovery_demo":
        excluded = excluded | {"scripts"}
    datas += tree(plugin, f"plugins/{name}", excluded=excluded)
for filename in ("service.json", "upstream.json"):
    datas.append((str(ROOT / "config" / "blender" / filename), "config/blender"))
datas += copy_metadata("fastmcp", recursive=True)
datas.append((str(ROOT / PDF_VALIDATOR_RESOURCE), str(PDF_VALIDATOR_RESOURCE.parent)))
datas.append((str(ROOT / "THIRD_PARTY_NOTICES.md"), "."))
# Isolated plugin workers get a private copy of the public SDK, outside the host's PYZ.
WORKER_SDK = "plugin-worker-sdk"
for name in ("plugin_sdk", "ontology_core"):
    datas += tree(ROOT / "tcode_agent" / name, f"{WORKER_SDK}/{name}",
                  excluded={"__pycache__"})
datas.append((str(ROOT / "tcode_agent" / "ontology_registry.py"), WORKER_SDK))
# Only explicitly bundled product skills; never collect user-installed skills.
for name in ("anatomy", "docx", "pdf"):
    datas += tree(ROOT / ".tcode" / "skills" / name, f".tcode/skills/{name}",
                  excluded={"__pycache__", "node_modules"})
datas.append((str(ROOT / "scripts/shared_tracker_symphony_sidecar.py"), "scripts"))

hiddenimports = collect_submodules("tcode_agent") + ["pdfplumber", "PIL.PngImagePlugin", "PIL.JpegImagePlugin"]

a = Analysis(
    [str(ROOT / "packaging" / "tcode_backend_entry.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=["pytest", "tkinter", "tmcp", "tcode_artifacts"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="tcode-backend",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="tcode-backend",
)
