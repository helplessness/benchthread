"""PyInstaller entry point for the desktop backend and its owned sidecars."""

from __future__ import annotations

import runpy
import sys
from pathlib import Path


def resource_root() -> Path:
    frozen_root = getattr(sys, "_MEIPASS", "")
    return Path(frozen_root).resolve() if frozen_root else Path(__file__).resolve().parents[1]


def main() -> None:
    if sys.argv[1:] == ["--check-release"]:
        import json
        from desktop_manifest import inspect_bundle

        print(json.dumps(inspect_bundle(), sort_keys=True))
        return
    if len(sys.argv) >= 3 and sys.argv[1] == "--tcode-sidecar":
        name = sys.argv[2]
        if name == "auto-swarm-builder":
            from tcode_agent.swarm.builder import main as builder_main
            builder_main()
            return
        if name == "job-protocol-mcp":
            import asyncio
            from tcode_agent.server.job_protocol import serve
            asyncio.run(serve())
            return
        if name == "shared_tracker_bridge_worker.py":
            from tcode_agent.runtime.bridge_worker import run
            run()
            return
        if name == "plugin-worker":
            from tcode_agent.plugin_sdk.worker import main as plugin_main

            del sys.argv[1:3]
            raise SystemExit(plugin_main())
        if name == "platform-bridge":
            from tcode_agent.runtime.tool_bridge.server import main as platform_bridge_main

            raise SystemExit(platform_bridge_main(sys.argv[3:]))
        if name == "document-parser":
            from tcode_agent.ontology_core.document_parser import main as parser_main

            raise SystemExit(parser_main(sys.argv[3:]))
        if name == "blender-proxy":
            from fastmcp.cli import app

            del sys.argv[1:3]
            app()
            return
        if name == "shared_tracker_symphony_sidecar.py":
            runpy.run_path(str(resource_root() / "scripts" / name), run_name="__main__")
            return
        raise SystemExit(f"unsupported desktop sidecar: {name}")

    from tcode_agent.server.desktop_launcher import main as desktop_main

    desktop_main()


if __name__ == "__main__":
    main()
