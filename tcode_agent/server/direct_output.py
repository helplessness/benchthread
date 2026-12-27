"""Import bounded inline MCP files using the current member's normal SDK transfer."""
from __future__ import annotations

import asyncio
import base64
from contextlib import suppress
from copy import copy
from hashlib import sha256
import json
from pathlib import Path
import re
import secrets
from tempfile import TemporaryDirectory
from threading import Event

from ..types import ToolResult

LIMIT = 24 * 1024 * 1024


def _check(test):
    if not test:
        raise ValueError("invalid inline result")


def _decode(folder, files, blocks):
    total = 0
    names = set()
    for index, (item, block) in enumerate(zip(files, blocks, strict=True)):
        _check(isinstance(item, dict) and item.keys() == {"name", "size", "sha256"})
        name, size, checksum = item["name"], item["size"], item["sha256"]
        _check(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,110}\.pdf", name) and name.casefold() not in names
               and type(size) is int and 1024 <= size <= LIMIT - total)
        total += size
        names.add(name.casefold())
        _check(block.type == "resource" and block.resource.mimeType == "application/pdf"
               and str(block.resource.uri) == f"tcode-output://pdf/{checksum}/{index}")
        encoded = block.resource.blob
        _check(len(encoded) == (size + 2) // 3 * 4)
        data = base64.b64decode(encoded, validate=True)
        _check(len(data) == size and data.startswith(b"%PDF-") and b"%%EOF" in data[-4096:]
               and sha256(data).hexdigest() == checksum)
        with (folder / name).open("xb") as handle:
            handle.write(data)


def _publish(access, files, blocks, guard, stopped):
    from tcode_artifacts.personal import local_space_client

    def active():
        _check(not stopped.is_set())
        guard()

    # Limit this check to this one request. The SDK runs it again before commit.
    scoped = copy(access)

    def check():
        access.check()
        active()

    scoped.check = check
    with TemporaryDirectory(prefix="direct-output-") as temp:
        folder = Path(temp).resolve()
        _decode(folder, files, blocks)
        source = folder / files[0]["name"] if len(files) == 1 else folder
        label = source.name if len(files) == 1 else "PDF-" + files[0]["sha256"][:12]
        with local_space_client(scoped) as client:
            tid = secrets.token_hex(32)
            try:
                return client.upload(source, title=label, transfer_id=tid, guard=active)
            except Exception:
                # Cleanup remains subject to the ordinary file grant, even
                # when this individual tool has just been disabled.
                with suppress(Exception):
                    access.invoke("abandon", dict(binding=access.binding, id=tid))
                raise


async def store(access, reply, guard):
    data = reply.structured_content
    files = data["files"]
    _check(isinstance(files, list) and len(files) <= 5 and type(data["total"]) is int
           and type(data["downloaded"]) is int
           and 1 <= data["total"] <= 5 and len(files) <= data["total"]
           and len(files) == data["downloaded"] and data["ok"] == (len(files) == data["total"]))
    if not files:
        _check(all(b.type == "text" for b in reply.content))
        return ToolResult("下载 PDF", "", error="未取得可保存的公开 PDF，请核对编号、文件大小或稍后再试。")
    stopped = Event()
    try:
        receipt = await asyncio.to_thread(_publish, access, files, reply.content, guard, stopped)
    finally:
        stopped.set()
    guard()
    names = [f["relative_path"] for f in receipt["manifest"]["files"]]
    result = dict(ok=data["ok"], total=data["total"], downloaded=len(names), saved_to="本站文件",
                  files=names, message="已保存，可直接点击文件名预览。请在答复中用反引号标出文件名。")
    if not data["ok"]:
        result["message"] += "部分文件未取得，请告知用户成功数量，不要重复下载。"
    return ToolResult("已保存到本站文件", json.dumps(result, ensure_ascii=False),
                      metadata={"site_direct_files": {"ref": receipt["ref"], "names": names}})
