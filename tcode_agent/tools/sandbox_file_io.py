"""File operations executed inside the active sandbox in strict mode."""

from __future__ import annotations

import base64
from importlib.resources import files
import json
import os
from pathlib import Path
import shlex
from typing import Any

from ..runtime.sandbox import build_tool_sandbox_spec, get_sandbox_runtime
from ..types import ToolResult
from .base import ToolContext
from .path_policy import WorkspacePathDecision, missing_read_metadata, resolve_workspace_io_path


_WORKER = files(__package__).joinpath("text_search.py").read_text(encoding="utf-8") + r'''
import base64
import glob
import json
import os
from pathlib import Path

request = json.loads(base64.b64decode(os.environ["TCODE_FILE_IO_REQUEST"]))
root = Path("/workspace")
root = Path(os.environ.get("TALL_WORKSPACE") or root).resolve(strict=True)
raw_path = request["path"]
project_prefix = os.environ.get("TCODE_FILE_IO_PROJECT_PREFIX")
if project_prefix:
    raw_path = "/workspace/" + Path(raw_path).relative_to("/workspace", project_prefix).as_posix()
if "TCODE_FILE_IO_RESULT_ROOT" in os.environ:
    request["result_root"] = os.environ["TCODE_FILE_IO_RESULT_ROOT"]
requested = root / raw_path.removeprefix("/workspace").lstrip("/") if raw_path == "/workspace" or raw_path.startswith("/workspace/") else Path(raw_path)
path = requested.resolve(strict=False)
try:
    path.relative_to(root)
except ValueError:
    raise SystemExit("file path escapes workspace")

operation = request["operation"]
EDIT_BLOCK_BYTES = 256 * 1024


def match_path(candidate):
    if "result_root" in request:
        return (Path(request["result_root"]) / candidate.relative_to(root)).as_posix()
    return candidate.as_posix()


def response_json(result):
    # Leave one byte for print's trailing newline.
    budget = int(os.environ.get("TCODE_FILE_IO_RESPONSE_BYTES", 512 * 1024)) - 1

    def encode(value):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    payload = encode(result)
    if len(payload.encode()) <= budget:
        return payload
    output = result.get("output", "")
    result.update(output="", truncated=True)
    if "complete" in result:
        result["complete"] = False
    if "hasMore" in result:
        result["hasMore"] = True
    room = budget - len(encode(result).encode())
    if room < 0:
        result["error"] = "sandbox file operation diagnostics exceed the response limit"
        room = budget - len(encode(result).encode())
    low, high = 0, min(len(output), max(0, room))
    while low < high:
        middle = (low + high + 1) // 2
        if len(encode(output[:middle]).encode()) - 2 <= room:
            low = middle
        else:
            high = middle - 1
    result["output"] = output[:low]
    return encode(result)


def text_chunks(source):
    import codecs
    from io import IncrementalNewlineDecoder

    decoder = IncrementalNewlineDecoder(codecs.getincrementaldecoder("utf-8")(), translate=True)
    offset = 0
    while True:
        block = source.read(EDIT_BLOCK_BYTES)
        buffered = len(decoder.getstate()[0])
        try:
            text = decoder.decode(block, final=not block)
        except UnicodeDecodeError as exc:
            position = offset - buffered + exc.start
            raise ValueError(f"invalid UTF-8 at byte offset {position}: {exc.reason}") from exc
        if text:
            yield text
        if not block:
            return
        offset += len(block)


def file_version(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def rewrite_open_file(source, writable, temporary, checked_version):
    from shutil import copyfileobj
    from tempfile import NamedTemporaryFile

    # Hard links and files in non-writable directories must keep their inode.
    def write_from(stream):
        stream.seek(0)
        os.lseek(writable, 0, os.SEEK_SET)
        while block := stream.read(EDIT_BLOCK_BYTES):
            pending = memoryview(block)
            while pending:
                size = os.write(writable, pending)
                if not size:
                    raise OSError("edit did not write the complete file")
                pending = pending[size:]
        os.ftruncate(writable, stream.tell())
        os.fsync(writable)

    keep_original = False
    with NamedTemporaryFile(dir=temporary.parent, prefix=".tcode-recover-", delete=False) as original:
        original_path = Path(original.name)
        try:
            source.seek(0)
            copyfileobj(source, original, length=EDIT_BLOCK_BYTES)
            original.flush()
            os.fsync(original.fileno())
            if file_version(os.fstat(writable)) != checked_version:
                raise ValueError("file changed during edit")
            with temporary.open("rb") as replacement:
                try:
                    write_from(replacement)
                except OSError:
                    try:
                        write_from(original)
                    except OSError as exc:
                        keep_original = True
                        # Exit unsuccessfully so a transactional sandbox discards its copy.
                        raise SystemExit(f"edit recovery failed; original bytes saved at {original_path.relative_to(root)}") from exc
                    raise
        finally:
            if not keep_original:
                original_path.unlink(missing_ok=True)


def edit_text(path, old, new):
    import stat
    from tempfile import NamedTemporaryFile

    if not old:
        raise ValueError("oldString must not be empty")
    # Open without following a link installed after workspace path resolution.
    flags = os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, os.O_RDONLY | flags), "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("edit target must be a regular file")
        checked_version = file_version(info)
        stage_options = dict(mode="w", encoding="utf-8", newline="\n", prefix=".tcode-edit-", delete=False)
        try:
            stage = NamedTemporaryFile(dir=path.parent, **stage_options)
        except PermissionError:
            stage = NamedTemporaryFile(dir=root, **stage_options)
        with stage as staged:
            temporary = Path(staged.name)
            try:
                overlap = len(old) - 1
                pending = ""
                found = False
                duplicate = False
                for chunk in text_chunks(source):
                    if duplicate:
                        continue  # Preserve decode errors after a duplicate match.
                    text = pending + chunk
                    index = text.find(old)
                    if index >= 0:
                        end = index + len(old)
                        if found or text.find(old, end) >= 0:
                            duplicate = True
                            continue
                        staged.write(text[:index])
                        staged.write(new)
                        text = text[end:]
                        found = True
                    boundary = max(0, len(text) - overlap)
                    staged.write(text[:boundary])
                    pending = text[boundary:]
                if duplicate or not found:
                    raise ValueError("oldString appears multiple times in file" if duplicate else "oldString not found in file")
                staged.write(pending)
                staged.flush()
                output = os.fstat(staged.fileno())
                try:
                    has_attributes = hasattr(os, "listxattr") and bool(os.listxattr(source.fileno()))
                except OSError:
                    has_attributes = True
                preserve_inode = (os.environ.get("TCODE_FILE_IO_PRESERVE_INODE") == "1" or has_attributes
                                  or info.st_nlink != 1 or temporary.parent != path.parent
                                  or (output.st_uid, output.st_gid) != (info.st_uid, info.st_gid))
                if not preserve_inode:
                    os.fchmod(staged.fileno(), info.st_mode & 0o777)
                    os.fsync(staged.fileno())
                # Replacing an entry must not grant write access to a read-only file.
                writable = os.open(path, os.O_WRONLY | flags)
                try:
                    if (file_version(os.fstat(writable)) != checked_version
                            or file_version(path.stat(follow_symlinks=False)) != checked_version):
                        raise ValueError("file changed during edit")
                    if preserve_inode:
                        rewrite_open_file(source, writable, temporary, checked_version)
                    else:
                        os.replace(temporary, path)
                finally:
                    os.close(writable)
            finally:
                temporary.unlink(missing_ok=True)


try:
    if operation == "read":
        if path.stat().st_size > 128 * 1024:
            raise ValueError("strict read limit is 128 KiB; no data was read. For structured results use the discovered domain analysis tool to process the full file and return a bounded summary; do not retry read page-by-page or treat samples as full analysis.")
        lines = path.read_text(encoding="utf-8").splitlines()
        start = max(0, int(request.get("offset", 1)) - 1)
        limit = max(1, min(2000, int(request.get("limit", 200))))
        output = "\n".join(f"{index + 1}: {line}" for index, line in enumerate(lines[start:start + limit], start))
        result = {"output": output, "line_count": len(lines),
                  "truncated": start + limit < len(lines), "prefixOmitted": start > 0,
                  "hasMore": start + limit < len(lines)}
    elif operation == "write":
        exclusive = request.get("exclusive") is True
        if exclusive and requested != path:
            raise ValueError("目标路径已变化，未覆盖已有内容。")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x" if exclusive else "w", encoding="utf-8") as target:
            target.write(request["content"])
        result = {"output": "File written successfully"}
    elif operation == "edit":
        edit_text(path, request["oldString"], request["newString"])
        result = {"output": "File edited successfully"}
    elif operation == "glob":
        pattern = request["pattern"]
        if Path(pattern).is_absolute() or ".." in Path(pattern).parts:
            raise ValueError("glob pattern escapes workspace")
        matches = []
        for candidate in sorted(glob.iglob(str(path / pattern), recursive=True)):
            resolved = Path(candidate).resolve(strict=False)
            if resolved.is_relative_to(root) and len(matches) < 1000:
                matches.append(match_path(resolved))
        result = {"output": "\n".join(matches)[:128000], "count": len(matches)}
    elif operation == "grep":
        import fnmatch
        pattern = request["pattern"]
        include = request.get("include") or "*"
        matches = GrepMatches()
        errors, scanned = [], 0
        if not path.exists():
            raise FileNotFoundError("search path does not exist")
        entries = [(str(path.parent), [], [path.name])] if path.is_file() else os.walk(path, onerror=lambda exc: errors.append(str(exc)))
        for parent, dirs, files in entries:
            dirs[:] = [d for d in dirs if d not in {".git", ".tcode", "node_modules", "__pycache__", ".venv"}]
            for name in files:
                if not fnmatch.fnmatch(name, include):
                    continue
                target = Path(parent, name).resolve(strict=False)
                if not target.is_relative_to(root):
                    continue
                try:
                    with target.open("r", encoding="utf-8", errors="ignore") as source:
                        scanned += 1
                        matches.scan(source, pattern, lambda: match_path(target))
                except OSError as exc:
                    if len(errors) < 20:
                        errors.append(str(exc))
                if matches.full:
                    break
            if matches.full:
                break
        result = matches.report(scanned, errors)
    else:
        raise ValueError("unsupported file operation")
    print(response_json(result))
except (OSError, UnicodeError, ValueError) as exc:
    result = {"error": str(exc)}
    if operation == "read" and isinstance(exc, FileNotFoundError) and requested == path and exc.filename == str(path):
        result["read_error_kind"] = "not_found"
    if operation == "write" and request.get("exclusive") and isinstance(exc, FileExistsError):
        result["error"] = "新建失败，目标路径已被占用，未覆盖已有内容。"
    print(response_json(result))
'''.strip()


async def run_sandbox_file_io(
    *,
    operation: str,
    decision: WorkspacePathDecision,
    context: ToolContext,
    arguments: dict[str, Any],
    title: str | None = None,
) -> ToolResult:
    native = os.environ.get("TCODE_DESKTOP_MANAGED") == "1"
    if native and not decision.blocked and not decision.metadata.get("desktop_root_id") and decision.relative_path.startswith("@project/"):
        decision = resolve_workspace_io_path(decision.relative_path, context, tool_id=operation, operation=operation)
    if decision.blocked:
        return ToolResult(title=title or decision.display_path, output="", error=decision.reason, metadata=decision.metadata)
    request = {"operation": operation, "path": decision.container_path, **arguments}
    root_id = decision.metadata.get("desktop_root_id")
    if root_id and operation in {"glob", "grep"}:
        request["result_root"] = "@project" if root_id == "primary" else f"@roots/{root_id}"
    encoded = base64.b64encode(json.dumps(request, ensure_ascii=False).encode()).decode()
    if len(encoded) > 60_000:
        return ToolResult(
            title=title or decision.display_path,
            output="",
            error="strict file operation exceeds 60 KiB; use the sandbox shell for large writes",
            metadata=decision.metadata,
        )
    try:
        if native and not root_id and operation in {"write", "edit"} and decision.relative_path.split('/')[0] == 'upload':
            raise ValueError('导入输入只读，请把修改后的文件写入 artifacts 目录')
        spec = build_tool_sandbox_spec(
            tool_name=operation,
            command=f"python3 -I -c {shlex.quote(_WORKER)}",
            requested_workdir=None,
            timeout_seconds=30,
            context=context,
            extra_env={"TCODE_FILE_IO_REQUEST": encoded},
        )
        if native and operation in {"read", "write", "edit"} and decision.relative_path:
            spec.metadata["project_file_input"] = decision.relative_path
        if native and decision.metadata.get("desktop_root_id"):
            from ..server.project_roots import explicit_reference
            raw = decision.raw_path
            if explicit_reference(raw) or (Path(raw).is_absolute() and not raw.startswith("/workspace/") and raw != "/workspace"):
                spec.metadata["desktop_relative_path"] = decision.relative_path
            spec.metadata.update({k:decision.metadata[k] for k in ("desktop_root_id","desktop_grant_id")})
        elif native and (decision.metadata.get("managed_input") or decision.relative_path.split("/", 1)[0] == "upload"):
            spec.metadata["managed_input"] = True
        if not native and (spec.network != "none" or spec.user in {"0", "root"} or spec.user.startswith("0:") or spec.read_only is not True):
            raise RuntimeError("strict file operations require a non-root, read-only, offline profile")
        result = await get_sandbox_runtime().run_once(spec)
        if result.exit_code != 0 or result.status != "completed":
            raise RuntimeError(result.stderr or result.stdout or result.status)
        payload = json.loads(result.stdout)
        if not isinstance(payload, dict):
            raise ValueError("invalid sandbox file response")
        publication = {}
        if native:
            from ..runtime.sandbox.macos_native import _jobs, _open_result
            state = _jobs[result.sandbox_job_id]
            payload['output'] = str(payload.get('output') or '').replace(str(state['work']), '/workspace')
            if operation in {'write', 'edit'} and not payload.get('error') and not state.get("native_project"):
                relative = decision.relative_path
                from ..workspace.write_receipt import LIMIT, native_capture
                previous = state['hashes'].get(relative)
                with _open_result(state['work'], relative) as source:
                    data = source.read(LIMIT + 1) if os.fstat(source.fileno()).st_size <= LIMIT else None
                    if data is not None and len(data) > LIMIT:
                        source.seek(0)
                        data = None
                    with native_capture(context, state, relative, data, previous):
                        published = state['publish'](
                            relative, data if data is not None else source, previous, hash_source=True,
                        )
                extra = context.extra or {}
                workspace_root = Path(extra.get("control_workdir") or extra.get("workdir") or "").resolve()
                if (not state["bound"] and state["workspace"] == workspace_root and published.sha256 != previous):
                    publication = {
                        "sandbox_job_id": result.sandbox_job_id,
                        "backend": "macos-seatbelt",
                        "published_outputs": [{"path": relative, "sha256": published.sha256, "size": published.size}],
                    }
        metadata = decision.metadata
        if operation == "read" and payload.get("error") and payload.get("read_error_kind") == "not_found":
            metadata = missing_read_metadata(decision)
        return ToolResult(
            title=title or decision.display_path,
            output=str(payload.get("output") or ""),
            error=str(payload.get("error") or "") or None,
            metadata={**metadata, "sandbox": True, **publication,
                      **{key: payload[key] for key in ('count', 'scanned_files', 'complete', 'truncated', 'prefixOmitted', 'hasMore') if key in payload}},
        )
    except Exception as exc:
        return ToolResult(
            title=title or decision.display_path,
            output="",
            error=f"sandbox file operation failed: {exc}",
            metadata=decision.metadata,
        )
