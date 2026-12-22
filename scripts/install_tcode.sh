#!/usr/bin/env bash
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="${PYTHON_BIN:-python3.12}"
VENV_DIR="${TCODE_VENV_DIR:-$PROJECT_ROOT/.venv}"
INSTALL_EXTRAS=""
LOCK_FILE="$PROJECT_ROOT/requirements.lock"
NPM_REGISTRY="${TCODE_NPM_REGISTRY:-https://registry.npmjs.org}"

if [[ "${1:-}" == "--full" ]]; then
  INSTALL_EXTRAS="[full]"
  LOCK_FILE="$PROJECT_ROOT/requirements-full.lock"
elif [[ -n "${1:-}" ]]; then
  echo "用法: $0 [--full]" >&2
  exit 2
fi

command -v "$PYTHON_BIN" >/dev/null 2>&1 || {
  echo "未找到 $PYTHON_BIN；请安装 Python 3.12+ 或设置 PYTHON_BIN。" >&2
  exit 1
}
command -v npm >/dev/null 2>&1 || {
  echo "未找到 npm；请安装 Node.js 22+。" >&2
  exit 1
}

cd "$PROJECT_ROOT"
"$PYTHON_BIN" -m venv "$VENV_DIR"
"$VENV_DIR/bin/python" -m pip install --upgrade pip
npm --prefix web --registry="$NPM_REGISTRY" ci
npm --prefix web run build
"$VENV_DIR/bin/python" -m pip install --require-hashes -r "$LOCK_FILE"
"$VENV_DIR/bin/python" - "$PROJECT_ROOT" "$INSTALL_EXTRAS" <<'PY'
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

root = Path(sys.argv[1])
extras = sys.argv[2]
dist = root / "web" / "dist"
if not all((dist / entry).is_file() for entry in ("index.html", "desktop.html")):
    raise SystemExit(f"前端构建缺少入口文件: {dist}")

package = root / "tcode_agent"
ignore_generated = shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store")

def ignore(directory, names):
    ignored = ignore_generated(directory, names)
    if Path(directory) == package / "server":
        ignored.add("static")
    return ignored

with tempfile.TemporaryDirectory(prefix="tcode-install-") as temporary:
    stage = Path(temporary)
    for filename in ("LICENSE", "MANIFEST.in", "README.md", "VERSION", "pyproject.toml"):
        shutil.copy2(root / filename, stage)
    shutil.copytree(package, stage / "tcode_agent", ignore=ignore)
    client = Path("packages/artifact-sdk/src/tcode_artifacts")
    shutil.copytree(root / client, stage / client, ignore=ignore_generated)
    paper = Path("plugins/paper_research_workflow")
    shutil.copytree(root / paper, stage / paper, ignore=ignore_generated)
    shutil.copytree(dist, stage / "tcode_agent" / "server" / "static", ignore=ignore_generated)
    subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", str(stage) + extras], check=True)
PY
"$PROJECT_ROOT/scripts/init_local_config.sh"

cat <<EOF
TCode ${TCODE_VERSION:-$(cat VERSION)} 已安装到 $VENV_DIR
本机 Web（在仓库根目录执行）：
  mkdir -p workdirs/local
  TCODE_PROJECT_ROOT="$PROJECT_ROOT" "$VENV_DIR/bin/tcode-server" --local --workdir "$PROJECT_ROOT/workdirs/local"
打开 http://127.0.0.1:8080 在设置中添加模型；已在 .tcode-local/tcode.json 配好模型和凭据的可直接聊天。
研究体验 / 带登录 Web（加载本机环境文件，沿用同一数据目录）：
  PYTHON_BIN="$VENV_DIR/bin/python" "$PROJECT_ROOT/scripts/start_web.sh" --host 127.0.0.1 --port 8080 --workdir "$PROJECT_ROOT/workdirs/local"
首次登录需先在 .tcode-local/local.env 填管理员密码；研究功能启用步骤：docs/RESEARCH-SETUP.md
--full 仅增加可选 Python 依赖，不会部署计算、文件或沙箱服务。
启动 CLI：TCODE_CONFIG_ROOT="$PROJECT_ROOT/.tcode-local" $VENV_DIR/bin/tcode --workdir "$PROJECT_ROOT"
EOF
