"""Copy precisely the production P10 assets, never desktop.html or a remote server URL."""
import os
import sys
import shutil
from pathlib import Path

here = Path(__file__).resolve().parent
repo = here.parent
sys.path.insert(0, str(repo))
os.environ["TCODE_ENV_FILE"] = os.devnull
from tcode_agent.server.mobile.gateway import phone_assets
from tcode_agent.server.mobile.viewer import sandbox

def bundle():
    root = here / "www"
    source = repo / "tcode_agent/server/static"
    files = phone_assets(source)
    if "/molstar.html" not in files:
        raise RuntimeError("Missing phone structure viewer")
    viewer = sandbox("https://localhost", {})
    files["/mcp-viewer.html"] = (viewer.body, "text/html")
    for name, (data, _) in files.items():
        if name == "/mcp-viewer.html":
            continue
        original = repo / "web/dist" / ("phone.html" if name == "/" else name[1:])
        if data != original.read_bytes():
            raise RuntimeError("Refresh web assets before packaging: " + name)
    if root.exists():
        shutil.rmtree(root)
    for name, (data, _) in files.items():
        path = root / ("index.html" if name == "/" else name[1:])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    print(f"Bundled {len(files)} local phone assets ({sum(len(x[0]) for x in files.values())} bytes)")

if __name__ == "__main__":
    bundle()
