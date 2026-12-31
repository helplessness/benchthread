#!/usr/bin/env bash
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_ROOT"

if [[ -n "$(git status --porcelain)" ]]; then
  echo "工作树仍有未提交改动；请先提交并确认测试通过。" >&2
  exit 1
fi

"${PYTHON_BIN:-python}" -B scripts/public_release.py --tree HEAD
VERSION="$("${PYTHON_BIN:-python}" scripts/verify_release_artifacts.py --print-version)"
TAG="v$VERSION"
if git show-ref --verify --quiet "refs/tags/$TAG"; then
  echo "标签已存在: $TAG" >&2
  exit 1
fi

git tag -a "$TAG" -m "TCode $VERSION"
echo "已创建本地标签 ${TAG}；确认后可手动执行: git push origin ${TAG}"
