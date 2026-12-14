"""DSH 开发工具使用的确定性文件与统计辅助函数。"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import uuid
from pathlib import Path
from typing import Any, Iterable


def repo_root() -> Path:
    """返回 DSH 工具所属仓库的绝对根目录。"""

    return Path(__file__).resolve().parents[2]


def relative_path(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def attribute_name(node: ast.AST) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def keyword_argument(call: ast.Call, name: str) -> ast.AST | None:
    return next((item.value for item in call.keywords if item.arg == name), None)


def call_argument(call: ast.Call, position: int, keyword: str) -> ast.AST | None:
    value = keyword_argument(call, keyword)
    if value is not None:
        return value
    return call.args[position] if len(call.args) > position else None


def iter_python_files(root: Path, source_roots: Iterable[Path]) -> Iterable[Path]:
    for relative_root in source_roots:
        source_root = root / relative_root
        if not source_root.is_dir():
            continue
        for path in sorted(source_root.rglob("*.py")):
            if "__pycache__" not in path.parts:
                yield path


def parse_python_source(path: Path) -> tuple[str, ast.Module]:
    source = path.read_text(encoding="utf-8")
    try:
        return source, ast.parse(source, filename=str(path))
    except SyntaxError as exc:
        raise RuntimeError(f"cannot parse {path}: {exc}") from exc


def literal_value(node: ast.AST | None, default: Any = None) -> Any:
    """读取静态字面量，动态表达式返回指定默认值。"""
    if node is None:
        return default
    try:
        return ast.literal_eval(node)
    except (TypeError, ValueError, SyntaxError):
        return default


def expression_text(node: ast.AST | None) -> str:
    if node is None:
        return "<missing>"
    try:
        return ast.unparse(node)
    except Exception:
        return type(node).__name__


def stable_json(value: Any) -> str:
    """把 JSON 兼容对象渲染为键排序且结尾带换行的稳定文本。"""

    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def atomic_write_text(path: Path, content: str) -> None:
    """在目标目录内先写临时文件，再原子替换目标文本文件。"""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f"{path.suffix}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(content, encoding="utf-8", newline="\n")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def check_or_write(path: Path, content: str, *, check: bool) -> bool:
    """检查或更新文件，并以布尔值表示目标最终是否与期望一致。"""

    if path.is_file() and path.read_text(encoding="utf-8") == content:
        return True
    if check:
        return False
    atomic_write_text(path, content)
    return True


def source_digest(root: Path, paths: Iterable[Path]) -> tuple[str, list[str]]:
    """计算一组仓库文件的路径和内容摘要，并返回稳定相对路径列表。"""

    normalized = sorted(
        {
            path.resolve()
            for path in paths
            if path.is_file() and path.resolve().is_relative_to(root.resolve())
        },
        key=lambda item: item.relative_to(root.resolve()).as_posix(),
    )
    digest = hashlib.sha256()
    relative_paths: list[str] = []
    for path in normalized:
        relative = path.relative_to(root.resolve()).as_posix()
        relative_paths.append(relative)
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest(), relative_paths


def percentile(values: Iterable[float], ratio: float) -> float:
    """以最近秩方法计算非空样本的分位值，空样本返回零。"""

    ordered = sorted(float(value) for value in values)
    if not ordered:
        return 0.0
    bounded = max(0.0, min(float(ratio), 1.0))
    index = max(0, min(len(ordered) - 1, int((len(ordered) * bounded) + 0.999999) - 1))
    return ordered[index]
