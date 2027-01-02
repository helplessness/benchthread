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


def _destination(client, source, label, active):
    """Only reuse a sealed, readable version in this member's own space."""
    from tcode_artifacts.space import Problem
    from tcode_artifacts.transfers import describe

    for attempt in range(2):
        active()
        entries = client.call("list", name=label)["entries"]
        if not entries:
            return label, None
        entry, = entries
        receipt = client.stat(entry["ref"])
        expected = describe(source, title=label, limit=client.io.limit)
        if receipt["manifest"] == expected:
            # A catalog entry alone does not prove that the bytes are still readable.
            # _publish already canonicalized the staging path. Keep verification
            # outside the source bundle and let the SDK reject symlink parents.
            with TemporaryDirectory(prefix="direct-verify-", dir=source.parent) as temp:
                for i in range(len(expected["files"])):
                    client.save_member(entry["ref"], i, Path(temp) / str(i), guard=active)
            return label, receipt
        if not attempt:
            # Same filename, different document. Never overwrite a user's original.
            version = sha256(json.dumps(expected["files"], sort_keys=True).encode()).hexdigest()[:12]
            label = (f"{source.stem[:95]}-{version}.pdf" if source.is_file() else f"{label}-{version}")
    raise Problem(409, "name_conflict")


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
            label, existing = _destination(client, source, label, active)
            if existing:
                return existing, True
            tid = secrets.token_hex(32)
            try:
                return client.upload(source, title=label, transfer_id=tid, guard=active), False
            except Exception:
                # Cleanup remains subject to the ordinary file grant, even
                # when this individual tool has just been disabled.
                with suppress(Exception):
                    access.invoke("abandon", dict(binding=access.binding, id=tid))
                raise


def _missing(data):
    # Report only known reasons for missing entries, not upstream URLs or errors.
    rows = data.get("results")
    if rows is None:
        return []
    _check(isinstance(rows, list) and len(rows) == data["total"])
    reasons = {"source_timeout": "来源响应超时", "output_too_large": "文件超过大小限制",
               "invalid_pdf": "文件未通过 PDF 校验"}
    missing = []
    for index, row in enumerate(rows, 1):
        _check(isinstance(row, dict) and row.get("index") == index and type(row.get("ok")) is bool)
        if not row["ok"]:
            missing.append(dict(index=index, reason=reasons.get(row.get("reason"), "未取得公开 PDF")))
    _check(len(missing) == data["total"] - data["downloaded"])
    return missing


async def store(access, reply, guard):
    from tcode_artifacts.space import Problem

    data = reply.structured_content
    files = data["files"]
    _check(isinstance(files, list) and len(files) <= 5 and type(data["total"]) is int
           and type(data["downloaded"]) is int
           and 1 <= data["total"] <= 5 and len(files) <= data["total"]
           and len(files) == data["downloaded"] and data["ok"] == (len(files) == data["total"]))
    missing = _missing(data)
    if not files:
        _check(all(b.type == "text" for b in reply.content))
        return ToolResult("未取得 PDF", json.dumps(dict(
            ok=False, total=data["total"], downloaded=0, files=[], missing=missing,
            message="未取得可保存的公开 PDF，未新增文件。请告知用户核对编号或稍后重试，不要自动重新下载。"
        ), ensure_ascii=False))
    stopped = Event()
    try:
        receipt, reused = await asyncio.to_thread(_publish, access, files, reply.content, guard, stopped)
    except Problem as exc:
        if str(exc) == "name_conflict":
            return ToolResult("文件同名", "", error="本站有同名文件或正在保存，未覆盖文件。请在本站文件中核对。")
        if str(exc) == "quota_exceeded":
            return ToolResult("文件空间不足", "", error="本站文件空间不足。请先清理空间或联系管理员。")
        raise
    finally:
        stopped.set()
    guard()
    names = [f["relative_path"] for f in receipt["manifest"]["files"]]
    title = "本站已有相同文件" if reused else "已保存到本站文件"
    # The MCP has already returned the bytes. Only the stored copy is reused.
    message = "本次已重新取得并核对 PDF，本站复用已有文件，没有重复保存。" if reused else title + "。"
    result = dict(ok=data["ok"], total=data["total"], downloaded=len(names), saved_to="本站文件",
                  files=names, reused=reused, message=message + "可直接点击文件名预览。请在答复中用反引号标出文件名。")
    if not data["ok"]:
        result["missing"] = missing
        result["message"] += "部分文件未取得，请告知用户成功数量，不要重复下载。"
    return ToolResult(title, json.dumps(result, ensure_ascii=False),
                      metadata={"site_direct_files": {"ref": receipt["ref"], "names": names}})
