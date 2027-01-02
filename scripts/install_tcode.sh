#!/usr/bin/env bash
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="${PYTHON_BIN:-}"
VENV_DIR="${TCODE_VENV_DIR:-$PROJECT_ROOT/.venv}"
INSTALL_EXTRAS=""
LOCK_FILE="$PROJECT_ROOT/requirements.lock"
NPM_REGISTRY="${TCODE_NPM_REGISTRY:-https://registry.npmjs.org}"

CLI_ONLY=0
for option in "$@"; do
  case "$option" in
    --full) INSTALL_EXTRAS="[full]"; LOCK_FILE="$PROJECT_ROOT/requirements-full.lock" ;;
    --cli-only) CLI_ONLY=1 ;;
    *) echo "用法: $0 [--cli-only] [--full]" >&2; exit 2 ;;
  esac
done

python_supported() {
  command -v "$1" >/dev/null && "$1" -I -S -B -c 'import sys; sys.exit(sys.version_info < (3, 12))'
}
if [[ -z "$PYTHON_BIN" ]]; then
  for candidate in python3.12 python3 python; do
    if python_supported "$candidate"; then
      PYTHON_BIN="$candidate"
      break
    fi
  done
fi
if [[ -z "$PYTHON_BIN" ]] || ! python_supported "$PYTHON_BIN"; then
  echo "请安装 Python 3.12+ 或用 PYTHON_BIN 指定可用的解释器。" >&2
  exit 1
fi
if [[ "$CLI_ONLY" == 0 ]] && ! command -v npm >/dev/null 2>&1; then
  echo "未找到 npm。请安装 Node.js 22+，或用 --cli-only 只安装命令行。" >&2
  exit 1
fi

cd "$PROJECT_ROOT"
"$PYTHON_BIN" -m venv "$VENV_DIR"
"$VENV_DIR/bin/python" -m pip install --upgrade pip
if [[ "$CLI_ONLY" == 0 ]]; then
  npm --prefix web --registry="$NPM_REGISTRY" ci
  npm --prefix web run build
fi
"$VENV_DIR/bin/python" -m pip install --require-hashes -r "$LOCK_FILE"
"$VENV_DIR/bin/python" - "$PROJECT_ROOT" "$INSTALL_EXTRAS" "$CLI_ONLY" <<'PY'
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

root = Path(sys.argv[1]).resolve()
cli_only = sys.argv[3] == '1'
extras = sys.argv[2]
dist = root / "web" / "dist"
if not cli_only and not all((dist / entry).is_file() for entry in ("index.html", "desktop.html", "molstar.html", "phone.html")):
    raise SystemExit(f"前端构建缺少入口文件: {dist}")

package = root / "tcode_agent"
ignore_generated = shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store")

def ignore(directory, names):
    ignored = ignore_generated(directory, names)
    if Path(directory) == package / "server":
        ignored.add("static")
    if Path(directory) == package / "skill":
        ignored.add("bundled")
    return ignored

with tempfile.TemporaryDirectory(prefix="tcode-install-") as temporary:
    stage = Path(temporary)
    (stage / "scripts").mkdir()
    for filename in ("LICENSE", "MANIFEST.in", "README.md", "VERSION", "pyproject.toml", "tcode.py", "scripts/skill_build.py"):
        shutil.copy2(root / filename, stage / filename)
    subprocess.run([sys.executable, str(root / "scripts/skill_build.py"), str(stage / ".tcode/skills")], check=True)
    shutil.copytree(package, stage / "tcode_agent", ignore=ignore)
    client = Path("packages/artifact-sdk/src/tcode_artifacts")
    shutil.copytree(root / client, stage / client, ignore=ignore_generated)
    paper = Path("plugins/paper_research_workflow")
    shutil.copytree(root / paper, stage / paper, ignore=ignore_generated)
    if not cli_only:
        shutil.copytree(dist, stage / "tcode_agent" / "server" / "static", ignore=ignore_generated)
    subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", str(stage) + extras], check=True)
PY
"$PROJECT_ROOT/scripts/init_local_config.sh"

cat <<EOF
TCode ${TCODE_VERSION:-$(cat VERSION)} 已安装到 $VENV_DIR
请先配置 .tcode-local/tcode.json 中的模型。仅使用 CLI 时，在仓库根目录运行
  mkdir -p workdirs/local
  TCODE_CONFIG_ROOT="$PROJECT_ROOT/.tcode-local" "$VENV_DIR/bin/benchthread" --workdir "$PROJECT_ROOT/workdirs/local"
ACP 接入方式见 docs/CLI.md。与已有服务共享工作区时使用 --gateway 和 --workspace-id。
EOF
if [[ "$CLI_ONLY" == 1 ]]; then
  exit 0
fi
cat <<EOF
本机 Web（在仓库根目录执行）：
  mkdir -p workdirs/local
  TCODE_PROJECT_ROOT="$PROJECT_ROOT" "$VENV_DIR/bin/tcode-server" --local --workdir "$PROJECT_ROOT/workdirs/local"
打开 http://127.0.0.1:8080 在设置中添加模型；已在 .tcode-local/tcode.json 配好模型和凭据的可直接聊天。
研究体验 / 带登录 Web（加载本机环境文件，沿用同一数据目录）：
  PYTHON_BIN="$VENV_DIR/bin/python" "$PROJECT_ROOT/scripts/start_web.sh" --host 127.0.0.1 --port 8080 --workdir "$PROJECT_ROOT/workdirs/local"
首次登录需先在 .tcode-local/local.env 填管理员密码；研究功能启用步骤：docs/RESEARCH-SETUP.md
--full 仅增加可选 Python 依赖，不会部署计算、文件或沙箱服务。
EOF
