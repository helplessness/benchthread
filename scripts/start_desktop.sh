#!/bin/bash
# Development entry point. Core runtime is separate from any existing .venv.
set -euo pipefail
PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$PROJECT_DIR"
HOST_OS="$(uname -s)"
case "$HOST_OS" in
    Darwin) DATA_DIR="$HOME/Library/Application Support" ;;
    Linux) DATA_DIR="${XDG_CONFIG_HOME:-$HOME/.config}" ;;
    *) echo "请使用对应平台的启动入口，Windows 见 mobile/README.md。" >&2; exit 1 ;;
esac
for argument in "$@"; do
    if [ "$argument" = "--maintenance-read-only" ]; then
        export TCODE_DESKTOP_RUNTIME="${TCODE_DESKTOP_RUNTIME:-$DATA_DIR/TCode Desktop/local-v1}"
        exec "${TCODE_DESKTOP_PYTHON:-$PROJECT_DIR/.desktop-venv/bin/python}" -B -m tcode_agent.server.desktop_launcher "$@"
    fi
done
COMPUTER_USE_ENABLED=0
MANAGED_E2E=0
DESKTOP_ARGS=()
for argument in "$@"; do
    if [ "$argument" = "--enable-computer-use" ]; then
        COMPUTER_USE_ENABLED=1
    elif [ "$argument" = "--managed-e2e" ]; then
        MANAGED_E2E=1
    else
        DESKTOP_ARGS+=("$argument")
    fi
done
export TCODE_COMPUTER_USE_ENABLED="$COMPUTER_USE_ENABLED"
if [ "$COMPUTER_USE_ENABLED" = 1 ] && [ "$HOST_OS" != Darwin ]; then
    echo "此平台没有可用的电脑控制驱动，请移除 --enable-computer-use。" >&2; exit 1
fi
if [ "$COMPUTER_USE_ENABLED" = 1 ]; then
    echo "Computer Use 已为本次开发会话显式启用；在 BenchThread 批准当前任务范围，超出范围的动作仍需确认。"
fi
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
if [ "$HOST_OS" = Linux ] && [ -z "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
    echo "无图形会话。请在前台终端使用 tcode-mobile --runtime <独立数据目录>，详见 mobile/README.md。" >&2
    exit 1
fi
if ! command -v npm >/dev/null 2>&1; then
    echo "未找到 Node.js/npm，请先安装 Node.js 后重试。" >&2
    exit 1
fi
node -e 'const [major,minor]=process.versions.node.split(".").map(Number); if(major<22||(major===22&&minor<19)){console.error("需要 Node.js 22.19 或更高版本");process.exit(1)}'
check_desktop_python() {
    "$TCODE_DESKTOP_PYTHON" -c 'import sys
assert sys.version_info >= (3,12), "需要 Python 3.12 或更高版本"
import tcode_agent, fastapi, uvicorn, anthropic, rdflib, pypdf, fastmcp, typer, pdfplumber, PIL.Image
if sys.platform == "linux": import zeroconf'
}
if [ -z "${TCODE_DESKTOP_PYTHON:-}" ]; then
    export TCODE_DESKTOP_PYTHON="$PROJECT_DIR/.desktop-venv/bin/python"
    if [ ! -x "$TCODE_DESKTOP_PYTHON" ]; then
        echo "正在创建桌面专用 Python 环境……"
        python3 -c 'import sys; assert sys.version_info >= (3,12), "需要 Python 3.12 或更高版本"'
        python3 -m venv "$PROJECT_DIR/.desktop-venv"
    fi
    # A failed first download leaves a venv behind; repair it on the next run.
    if ! check_desktop_python >/dev/null 2>&1; then
        if command -v uv >/dev/null 2>&1; then
            uv pip install --python "$TCODE_DESKTOP_PYTHON" -e "$PROJECT_DIR[desktop]"
        else
            "$TCODE_DESKTOP_PYTHON" -m ensurepip --upgrade
            "$TCODE_DESKTOP_PYTHON" -m pip install -e "$PROJECT_DIR[desktop]"
        fi
        check_desktop_python
    fi
else
    check_desktop_python
fi
if ! node -e 'const p=require("./desktop/package.json");for (const pkg of ["electron","wrangler"]) {try {if (require("./desktop/node_modules/"+pkg+"/package.json").version !== (p.dependencies[pkg] || p.devDependencies[pkg])) process.exit(1)} catch { process.exit(1) }}'; then
    npm --prefix desktop ci
fi
DRIVER_PATH="$PROJECT_DIR/desktop/vendor/cua-driver"
if [ "$HOST_OS" = Darwin ] && ! "$PROJECT_DIR/desktop/scripts/prepare-computer-driver.sh" --if-needed; then
    if [ "$COMPUTER_USE_ENABLED" = 1 ] || [ -e "$DRIVER_PATH" ] || [ -L "$DRIVER_PATH" ]; then
        echo "Cua Driver 未能安全准备，请按桌面 README 排查后重试。" >&2
        exit 1
    fi
    echo "Cua Driver 未下载成功，本次仍可使用聊天和网页浏览器。要使用电脑控制，请运行 npm --prefix desktop run prepare:computer 后重启。" >&2
fi
if [ ! -d "$PROJECT_DIR/web/node_modules" ]; then
    npm --prefix web ci
fi
# Restored or deleted sources can invalidate both UI trees without a newer mtime.
if ! "$TCODE_DESKTOP_PYTHON" -B scripts/sync_web_assets.py; then
    "$TCODE_DESKTOP_PYTHON" -B scripts/sync_web_assets.py --write
fi
if [ "$MANAGED_E2E" = 1 ]; then
    node desktop/scripts/prepare-preview-input.cjs
    exec node desktop/scripts/managed-e2e.cjs "$@"
fi
# Desktop loads its own service configuration and an isolated runtime root.
# No existing Web process is reused or terminated.
if [ "${#DESKTOP_ARGS[@]}" -gt 0 ]; then
    for argument in "${DESKTOP_ARGS[@]}"; do
        if [ "$argument" = "--test-instance" ] || [ "$argument" = "--smoke-test" ]; then
            exec npm --prefix desktop run dev:test -- "${DESKTOP_ARGS[@]}"
        fi
    done
    exec npm --prefix desktop run dev -- "${DESKTOP_ARGS[@]}"
fi
exec npm --prefix desktop run dev
