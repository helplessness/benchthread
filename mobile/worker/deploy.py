"""Source checkout entry point. The desktop launcher uses the same admin implementation."""
import runpy
from pathlib import Path

if __name__ == "__main__":
    runpy.run_path(str(Path(__file__).resolve().parents[2] / "tcode_agent/server/mobile/worker_admin.py"),
                   run_name="__main__")
