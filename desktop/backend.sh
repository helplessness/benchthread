#!/bin/bash
set -euo pipefail
PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$PROJECT_DIR"
exec "$TCODE_DESKTOP_PYTHON" -B -m tcode_agent.server.desktop_launcher "$@"
