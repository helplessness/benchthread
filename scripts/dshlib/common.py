"""DSH 和 Web 协议生成器共享的文件检查与写入函数。"""

from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path


def repo_root() -> Path:
    """返回 DSH 工具所属仓库的绝对根目录。"""

    return Path(__file__).resolve().parents[2]


def atomic_write_text(path: Path, content: str) -> None:
    """在目标目录内先写临时文件，再原子替换目标文本文件。"""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f"{path.suffix}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(content, encoding="utf-8", newline="\n")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def sync_generated_files(root: Path, outputs: dict[Path, str], *, check: bool) -> bool:
    """逐项报告缺失或内容漂移。检查模式不创建目录或文件。"""

    valid = True
    for path, content in outputs.items():
        relative = path.relative_to(root).as_posix()
        try:
            if path.read_bytes().replace(b"\r\n", b"\n") == content.encode("utf-8"):
                continue
            reason = "内容漂移"
        except FileNotFoundError:
            reason = "文件缺失"
        if check:
            print(f"{reason}：{relative}", file=sys.stderr)
            valid = False
        else:
            atomic_write_text(path, content)
            print(f"generated {relative}")
    return valid
