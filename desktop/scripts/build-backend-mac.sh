#!/bin/bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PYTHON="${TCODE_DESKTOP_PYTHON:-$ROOT/.desktop-venv/bin/python}"
OUTPUT="$ROOT/build/release/backend"
LOCK="$ROOT/build/.desktop-backend-build.lock"
NATIVE_VERSION="3.12.14"
NATIVE_PYTHON="cpython-$NATIVE_VERSION-macos-aarch64-none"
NATIVE_BINARY="python${NATIVE_VERSION%.*}"

[ "$(uname -s)" = Darwin ] || { echo "macOS backend must be built on macOS" >&2; exit 1; }
[ -x "$PYTHON" ] || { echo "Desktop Python not found: $PYTHON" >&2; exit 1; }
[ -f "$ROOT/web/dist/desktop.html" ] || { echo "Build web/dist before packaging" >&2; exit 1; }
"$PYTHON" -B "$ROOT/scripts/sync_web_assets.py"
mkdir -p "$ROOT/build"
if ! mkdir "$LOCK" 2>/dev/null; then
    echo "Another desktop backend build is already running" >&2
    exit 1
fi
trap 'rm -rf "$LOCK"' EXIT

command -v uv >/dev/null 2>&1 || { echo "uv is required to prepare the macOS backend" >&2; exit 1; }
# A fresh packaging venv needs the runtime as well as the freezer tools.
uv pip install --python "$PYTHON" --requirement "$ROOT/pyproject.toml" --extra desktop --extra mobile \
    --requirement "$ROOT/packaging/requirements-macos.txt"

# A project .venv may use the requested Python but has no standard library of
# its own. Only stage the exact uv-managed interpreter and its matching lib.
if ! NATIVE_EXECUTABLE="$(uv python find --system --managed-python "$NATIVE_PYTHON" 2>/dev/null)"; then
    uv python install --no-bin "$NATIVE_PYTHON"
    NATIVE_EXECUTABLE="$(uv python find --system --managed-python "$NATIVE_PYTHON")"
fi
NATIVE_PREFIX="$(cd "$(dirname "$NATIVE_EXECUTABLE")/.." && pwd -P)"
[ -s "$NATIVE_PREFIX/lib/$NATIVE_BINARY/LICENSE.txt" ] || { echo "Missing managed Python standard library" >&2; exit 1; }

cd "$ROOT"
uv build --wheel --python "$PYTHON" --out-dir "$LOCK/wheel" "$ROOT/packages/artifact-sdk"
"$PYTHON" -IB "$ROOT/packaging/desktop_manifest.py" "$LOCK"/wheel/*.whl "$LOCK/inputs"
"$PYTHON" -m PyInstaller \
    --noconfirm \
    --clean \
    --workpath "$LOCK/work" \
    --distpath "$LOCK/dist" \
    "$ROOT/packaging/tcode-backend.spec"

STAGED="$LOCK/dist/tcode-backend"
test -x "$STAGED/tcode-backend"
"$PYTHON" -B "$ROOT/scripts/public_release.py" --desktop "$STAGED"
shasum -a 256 "$STAGED/tcode-backend" | awk '{ print $1 }' > "$STAGED/backend.sha256"
"$STAGED/tcode-backend" --check-release
BUNDLED_PYTHON="$STAGED/native-python"
mkdir -p "$BUNDLED_PYTHON/bin" "$BUNDLED_PYTHON/lib"
install -m 0755 "$NATIVE_EXECUTABLE" "$BUNDLED_PYTHON/bin/$NATIVE_BINARY"
ln -s "$NATIVE_BINARY" "$BUNDLED_PYTHON/bin/python3"
ln -s "$NATIVE_BINARY" "$BUNDLED_PYTHON/bin/python"
rsync -a --exclude='site-packages/' --exclude='__pycache__/' --exclude='.DS_Store' "$NATIVE_PREFIX/lib/" "$BUNDLED_PYTHON/lib/"
test -s "$BUNDLED_PYTHON/lib/$NATIVE_BINARY/LICENSE.txt"
"$BUNDLED_PYTHON/bin/python3" -I -S -B -c 'import ensurepip, sys; assert sys.version.split()[0] == sys.argv[1]; assert ensurepip.version()' "$NATIVE_VERSION"
if [ -n "$(find "$STAGED" \( -name '.tcode-local' -o -name 'local.env' -o -name 'desktop.env' \) -print -quit)" ]; then
    echo "Private runtime configuration was included in the packaged backend" >&2
    exit 1
fi

mkdir -p "$(dirname "$OUTPUT")"
rm -rf "$OUTPUT"
mv "$STAGED" "$OUTPUT"
echo "Built standalone desktop backend: $OUTPUT"
