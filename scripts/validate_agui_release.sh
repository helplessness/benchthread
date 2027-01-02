#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"
PYTHON_BIN="${PYTHON_BIN:-python}"

"$PYTHON_BIN" -B scripts/public_release.py --tree HEAD
"$PYTHON_BIN" scripts/generate_web_protocol.py --check
"$PYTHON_BIN" scripts/dsh.py contracts --check
PYTHONPATH="$PROJECT_DIR:$PROJECT_DIR/examples/harness-adapter${PYTHONPATH:+:$PYTHONPATH}" \
  "$PYTHON_BIN" -m pytest -q tests/p0/test_dsh.py examples/harness-adapter/tests/test_adapter.py

# The additional local suite is not distributed. Do not silently skip a partial installation.
local_tests=(tests/test_protocol_v2.py tests/test_agui_gateway.py tests/test_external_harness.py tests/test_harness_sdk.py)
missing=()
for file in "${local_tests[@]}"; do
  [[ -f "$file" ]] || missing+=("$file")
done
if (( ${#missing[@]} == 0 )); then
  "$PYTHON_BIN" -m pytest -q "${local_tests[@]}"
elif (( ${#missing[@]} < ${#local_tests[@]} )); then
  printf '本地回归套件不完整，缺少 %s\n' "${missing[@]}" >&2
  exit 1
fi

npm --prefix packages/tcode-agui-client ci
npm --prefix packages/tcode-agui-client run typecheck
npm --prefix packages/tcode-agui-client test
npm --prefix packages/tcode-agui-client run build

npm --prefix examples/agui-http-agent ci
npm --prefix examples/agui-http-agent run build
npm --prefix examples/agui-copilotkit ci
npm --prefix examples/agui-copilotkit run build

npm --prefix web ci
npm --prefix web run check:protocol-types
npm --prefix web test
npm --prefix web run build
diff -qr -x .DS_Store web/dist tcode_agent/server/static
"$PYTHON_BIN" -B scripts/public_release.py --directory web/dist

release_dir="$(mktemp -d)"
trap 'rm -rf "$release_dir"' EXIT
(
  cd packages/tcode-agui-client
  npm pack --pack-destination "$release_dir" --silent \
    >"$release_dir/npm-pack.txt"
)
"$PYTHON_BIN" -m build --outdir "$release_dir/python"
"$PYTHON_BIN" -m twine check "$release_dir"/python/*
npm_tarball="$(find "$release_dir" -maxdepth 1 -name '*.tgz' -print -quit)"
wheel="$(find "$release_dir/python" -maxdepth 1 -name '*.whl' -print -quit)"
sdist="$(find "$release_dir/python" -maxdepth 1 -name '*.tar.gz' -print -quit)"
"$PYTHON_BIN" scripts/verify_release_artifacts.py \
  --wheel "$wheel" \
  --sdist "$sdist" \
  --npm-tarball "$npm_tarball"

smoke_dir="$release_dir/npm-smoke"
mkdir -p "$smoke_dir"
(
  cd "$smoke_dir"
  npm init --yes >/dev/null
  npm install --ignore-scripts "$npm_tarball" >/dev/null
  node --input-type=module - <<'JS'
import { createTCodeAgent, TCodeGatewayClient } from "@tcode-ai/ag-ui-client";

if (typeof createTCodeAgent !== "function" || typeof TCodeGatewayClient !== "function") {
  throw new Error("TCode AG-UI SDK public exports are unavailable");
}
JS
)

echo "AG-UI open-source release validation passed."
