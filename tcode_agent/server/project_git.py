"""Git changes for a concrete, already granted project. No path or ref from the
renderer is used as a command until it matches the current repository listing.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from fastapi import HTTPException

from ..runtime.telemetry import redact_telemetry_text
from . import desktop_grants, project_roots

_DIFF = ("--no-ext-diff", "--no-textconv", "--no-color", "--ignore-submodules=none", "--find-renames")
_TEMP = re.compile(
    r"(?:^|[ _.-])(?:test[s]?|testing|tmp|temp|fixture[s]?|smoke|copy|backup[s]?|archive[s]?|"
    r"worktree[s]?|snapshot[s]?|sandbox|scratch|review|clone|rerun|full-source|副本|备份|测试)(?:[ _.-]|$)", re.I,
)
_IGNORED = {"node_modules", "dist", "build", "vendor", "target", "coverage", "__pycache__", "out"}
_BLOCKING = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-apply", "rebase-merge", "sequencer", "BISECT_LOG")
MAX_PATCH = 320_000
STALE = "仓库或文件已变化，请刷新后重新确认。"


def digest(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=True, sort_keys=True).encode()).hexdigest()


def _identity(path):
    """Do not follow .git files into a test worktree or a parent repository."""
    git = path / ".git"
    try:
        root, meta = path.lstat(), git.lstat()
        if not stat.S_ISDIR(root.st_mode) or not stat.S_ISDIR(meta.st_mode) or path.resolve() != path:
            return None
        if not (git / "HEAD").is_file() or (git / "commondir").exists():
            return None
        if any((git / name).is_symlink() for name in ("config", "HEAD", "index", "objects", "refs")):
            return None
        return root.st_dev, root.st_ino, meta.st_dev, meta.st_ino
    except (OSError, RuntimeError):
        return None


def repositories(runtime, owner):
    project = project_roots.inventory(runtime, owner)
    if not project:
        return []
    result = []
    for grant in sorted(project["roots"], key=lambda g: g["root_id"] != project["default_id"]):
        try:
            desktop_grants.check(grant)
            base = Path(grant["path"])
            # A real root wins. Only a container such as tall/ needs one level of discovery.
            candidates = [base] if (base / ".git").exists() else sorted(
                (p for p in base.iterdir() if not p.name.startswith(".") and p.name.lower() not in _IGNORED
                 and not _TEMP.search(p.name) and not p.is_symlink() and (p / ".git").is_dir()),
                key=lambda p: p.name.casefold(),
            )
        except (OSError, HTTPException):
            continue
        for path in candidates:
            if identity := _identity(path):
                result.append(Repository(path, grant, identity))
    return result


def summaries(repos):
    """Prefer the explicit project root. In a container, start at a changed
    repository. Keep discovery bounded even for a large development folder.
    """
    items = [repo.summary() for repo in repos]
    if 1 < len(repos) <= 12:
        for repo, item in zip(repos, items):
            try:
                repo.verify_config()
                state = repo.status(stats=False, tracking=False)
                item["count"] = len({f["path"] for f in state["staged"] + state["work"]})
            except (OSError, HTTPException):
                continue  # Report a repository-specific error only if selected.
        if repos[0].path != Path(repos[0].grant["path"]):
            primary = [i for i, repo in enumerate(repos) if repo.grant == repos[0].grant]
            index = max(primary, key=lambda i: items[i].get("count", -1))
            items.insert(0, items.pop(index))
    return items


def _safe_error(raw):
    value = raw.decode("utf-8", "replace").strip()
    value = re.sub(r"([a-z]+://)[^/\s]+@", r"\1", value, flags=re.I)
    value = re.sub(r"([a-z]+://\S+?)\?\S+", r"\1", value, flags=re.I)
    value = re.sub(r"\x1b\[[\d;]*[a-zA-Z]", "", value)
    return redact_telemetry_text(value, limit=1500)


def _split(raw):
    if not raw:
        return []
    if not raw.endswith(b"\0"):
        raise HTTPException(409, "Git 返回的文件清单不完整。")
    try:
        return raw[:-1].decode("utf-8").split("\0")
    except UnicodeDecodeError:
        raise HTTPException(409, "仓库包含非 UTF-8 文件名，请先在终端中处理。") from None


def _stats(raw):
    entries = iter(_split(raw))
    result = {}
    for row in entries:
        added, removed, path = row.split("\t", 2)
        if not path:  # --numstat -z emits two extra paths for a rename
            next(entries)
            path = next(entries)
        result[path] = ({"binary": True} if added == "-" else {"added": int(added), "removed": int(removed)})
    return result


def _check(ok, detail=STALE):
    if not ok:
        raise HTTPException(409, detail)


def _paths(items):
    return {name for item in items for name in (item["path"], item.get("old")) if name}


def _check_scope(selected, candidates):
    # A literal Git pathspec still matches a directory recursively. Replacing a
    # file with a directory (or vice versa) can otherwise change unchecked paths.
    others = _paths(candidates) - selected
    def overlaps(paths, roots):
        return any(str(parent) in roots for path in paths for parent in Path(path).parents)
    _check(not overlaps(selected, others) and not overlaps(others, selected),
           "文件和目录相互替换，请一起选择相关路径，或在终端中处理。")


def _file_path(root, name):
    parts = name.split("/")
    _check(all(p and p not in (".", "..") and p.lower() != ".git" for p in parts))
    path = root.joinpath(*parts)
    _check(path.parent.resolve() == path.parent)
    return path


def _work_version(root, name):
    path = _file_path(root, name)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "deleted"
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return ""
    return digest(info.st_dev, info.st_ino, info.st_mode, info.st_mtime_ns, info.st_ctime_ns, info.st_size)


def _untracked(root, name, limit):
    path = _file_path(root, name)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        _check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        return stream.read(limit)


@dataclass
class Repository:
    path: Path
    grant: dict
    identity: tuple

    @property
    def id(self):
        return digest(self.grant["grant_id"], self.grant["generation"], str(self.path), self.identity)

    def summary(self):
        base = Path(self.grant["path"])
        name = self.path.name if self.path == base else f"{base.name}/{self.path.name}"
        return {"id": self.id, "name": name, "writable": self.grant["access"] == "rw"}

    def check(self, write=False):
        desktop_grants.check(self.grant)
        _check(self.identity == _identity(self.path))
        if write and self.grant["access"] != "rw":
            raise HTTPException(403, "此项目文件夹为只读。")

    def git(self, *args, data=None, write=False, index=None, limit=8 * 1024 * 1024, partial=False, timeout=20):
        self.check(write)
        # No inherited worktree, alternate index, askpass, config injection or Agent credentials.
        env = {k: v for k, v in os.environ.items() if k in {
            "PATH", "HOME", "USER", "LOGNAME", "TMPDIR", "SSH_AUTH_SOCK", "XDG_CONFIG_HOME",
            "SystemRoot", "USERPROFILE", "LANG", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
        }}
        env.update(GIT_TERMINAL_PROMPT="0", GIT_LITERAL_PATHSPECS="1", GIT_OPTIONAL_LOCKS="0",
                   GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", LC_ALL="C")
        if index:
            env["GIT_INDEX_FILE"] = str(index)
        command = ["git", "--no-pager", "--git-dir=.git", "--work-tree=.", "-c", "core.fsmonitor=false",
                   "-c", "color.ui=false", "-c", "log.showSignature=false", "-c", "diff.relative=false"]
        if not write:
            command.extend(["-c", f"core.hooksPath={os.devnull}"])
        # Use files, not unbounded PIPE buffers. A generated bundle may be hundreds of MiB.
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            try:
                proc = subprocess.Popen([*command, *args], cwd=self.path, env=env, stdin=subprocess.PIPE,
                                        stdout=out, stderr=err, start_new_session=True)
            except FileNotFoundError:
                raise HTTPException(503, "未找到 Git，请安装 Git 后重试。") from None
            try:
                proc.communicate(data, timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
                raise HTTPException(504, "Git 操作超时，请刷新检查实际状态。") from None
            if proc.returncode:
                err.seek(0)
                out.seek(0)
                raise HTTPException(409, _safe_error(err.read(8192) or out.read(8192)) or
                                    f"Git {args[0]} 失败（退出码 {proc.returncode}），请检查仓库钩子或权限。")
            if not partial and out.tell() > limit:
                raise HTTPException(413, "Git 输出过大，请缩小仓库范围。")
            out.seek(0)
            return out.read(limit)

    def verify_config(self):
        # Even status/diff may execute a clean filter defined by the repository.
        local = _split(self.git("config", "--local", "--includes", "--list", "-z", "--name-only"))
        if any(re.fullmatch(r"filter\..*\.(clean|process)", key, re.I) for key in local):
            raise HTTPException(409, "仓库设置了本地文件过滤命令，请在终端核对后操作。")

    def _remote(self, branch):
        if not branch:
            return None
        value = self.git("for-each-ref", "--format=%(refname)%00%(upstream:remotename)%00%(upstream:remoteref)",
                         "refs/heads/" + branch).decode("utf-8", "replace").strip().split("\0")
        if len(value) != 3 or value[0] != "refs/heads/" + branch:
            return None
        _, name, target = value
        remotes = self.git("remote").decode("utf-8", "replace").splitlines()
        if not name and "origin" in remotes:
            name, target = "origin", "refs/heads/" + branch
        if name not in remotes or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_./-]*", name) or not target.startswith("refs/heads/"):
            return None
        remote = {"name": name, "branch": target[11:]}
        for op, flags in (("fetch", []), ("push", ["--push"])):
            urls = self.git("remote", "get-url", *flags, "--all", name).splitlines()
            if len(urls) != 1 or b"::" in urls[0] or urls[0].startswith(b"-"):
                return None
            remote[op] = _safe_error(urls[0])
            remote[op + "_id"] = digest(urls[0].hex())
        return remote

    def status(self, *, stats=True, tracking=True):
        rows = iter(_split(self.git("status", "--porcelain=v2", "--branch", "-z", "--untracked-files=all",
                                     "--find-renames", "--ignore-submodules=none")))
        header, staged, work = {}, [], []
        blocked = any((self.path / ".git" / marker).exists() for marker in _BLOCKING)
        for row in rows:
            if row.startswith("# "):
                key, _, value = row[2:].partition(" ")
                header[key] = value
                continue
            if row.startswith("? "):
                work.append({"path": row[2:], "status": "?"})
                continue
            if row.startswith("u "):
                blocked = True
                work.append({"path": row.split(" ", 10)[-1], "status": "U"})
                continue
            renamed = row.startswith("2 ")
            _check(renamed or row.startswith("1 "), "无法识别 Git 文件状态。")
            fields = row.split(" ", 9 if renamed else 8)
            path, (x, y), sub = fields[-1], fields[1], fields[2]
            old = next(rows) if renamed else None
            if x != ".":
                staged.append({"path": path, "status": x, "old": old, "mode": fields[4], "oid": fields[7]})
            if y != ".":
                work.append({"path": path, "status": y, "submodule": sub.startswith("S")})
        head = header.get("branch.oid", "")
        branch = header.get("branch.head", "")
        head = "" if head == "(initial)" else head
        branch = "" if branch == "(detached)" else branch
        ahead, behind = header.get("branch.ab", "+0 -0").split()
        remote = self._remote(branch) if head and tracking else None
        version = digest(self.id, head, branch, header.get("branch.upstream"), staged, remote, blocked)
        if stats:
            if staged:
                counts = _stats(self.git("diff", "--cached", "--numstat", "-z", *_DIFF))
                for item in staged:
                    item.update(counts.get(item["path"], {}))
            if work:
                counts = _stats(self.git("diff", "--numstat", "-z", *_DIFF))
                budget = 4_000_000
                for item in work:
                    name = item["path"]
                    item.update(counts.get(name, {}))
                    try:
                        token = "" if item.get("submodule") or item["status"] == "U" else _work_version(self.path, name)
                        item["token"] = token
                        if item["status"] == "?" and token and budget > 0:
                            data = _untracked(self.path, name, min(128_000, budget) + 1)
                            if b"\0" in data:
                                item["binary"] = True
                            elif len(data) <= min(128_000, budget):
                                item.update(added=data.count(b"\n") + int(bool(data) and not data.endswith(b"\n")), removed=0)
                            budget -= len(data)
                    except (OSError, HTTPException):
                        item["token"] = ""
        return {"branch": branch, "head": head, "upstream": header.get("branch.upstream", ""),
                "ahead": int(ahead), "behind": abs(int(behind)), "remote": remote,
                "blocked": blocked, "staged": staged, "work": work, "version": version}

    def history(self, offset):
        if not self.git("rev-parse", "--revs-only", "HEAD").strip():
            return {"commits": [], "more": False}
        rows = _split(self.git("log", "--no-show-signature", "--format=%H%x00%an%x00%at%x00%s",
                               "-z", "--max-count=51", f"--skip={offset}", "HEAD", "--"))
        commits = [{"id": oid, "author": author, "date": int(date), "title": title}
                   for oid, author, date, title in zip(*[iter(rows)] * 4)]
        return {"commits": commits[:50], "more": len(commits) > 50}

    def commit_files(self, oid):
        _check(re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", oid))
        self.git("merge-base", "--is-ancestor", oid, "HEAD")
        parents = self.git("rev-list", "-1", "--parents", oid).decode().split()
        base = parents[1] if len(parents) > 1 else self.git("hash-object", "-t", "tree", "--stdin", data=b"").decode().strip()
        refs = (base, oid)
        rows = iter(_split(self.git("diff", *_DIFF, "--name-status", "-z", *refs, "--")))
        counts = _stats(self.git("diff", *_DIFF, "--numstat", "-z", *refs, "--"))
        files = []
        for row in rows:
            old = next(rows) if row[0] in "RC" else None
            name = next(rows)
            files.append({"path": name, "status": row[0], "old": old, **counts.get(name, {})})
        return files, refs

    def live_file(self, state, area, name, token):
        item = next((i for i in state[area] if i["path"] == name), None)
        _check(item)
        if area == "work":
            _check(token and item["status"] != "U" and not item.get("submodule"), "该文件需要在终端中检查。")
            _check(token == _work_version(self.path, name))
        return item

    def patch(self, item, *, refs=(), staged=False, full=False, limit=MAX_PATCH):
        name = item["path"]
        if item["status"] == "?":
            raw = _untracked(self.path, name, limit + 1)
            if b"\0" in raw[:8192]:
                return {"diff": "", "notice": "二进制文件，无法逐行对比。"}
            text = raw.decode("utf-8", "replace")
            lines = text.split("\n")
            if not lines[-1]:
                lines.pop()
            diff = f"@@ -0,0 +1,{len(lines)} @@\n" + "".join("+" + line + "\n" for line in lines)
            if text and not text.endswith("\n"):
                diff += "\\ No newline at end of file\n"
            if not lines:
                return {"diff": "", "notice": "新增空文件。"}
        else:
            paths = [item["old"], name] if item.get("old") else [name]
            raw = self.git("diff", *_DIFF, "-U1000000" if full else "-U3", *(["--cached"] if staged else refs),
                           "--", *paths, partial=True, limit=limit + 1)
            diff = raw.decode("utf-8", "replace")
        lines = diff.split("\n", 5000)
        cut = len(raw) > limit or len(lines) > 5000
        if cut:
            diff = "\n".join(lines[:5000])[:limit]
        notice = "差异较大，只展示开头部分。操作会作用于完整文件。" if cut else ""
        if re.search(r"^Binary files .* differ$", diff, re.M):
            notice = "二进制文件，无法逐行对比。"
            diff = ""
        return {"diff": diff, "notice": notice}

    def change_file(self, state, action, path, token):
        self.check(write=True)
        area = "staged" if action == "unstage" else "work"
        item = self.live_file(state, area, path, token)
        _check_scope(_paths([item]), state[area])
        if action == "stage":
            self.git("add", "--", path, write=True)
        elif action == "unstage":
            paths = [item["old"], path] if item.get("old") else [path]
            self.git("reset", "-q", "--", *paths, write=True)
        elif action == "discard":
            _check(item["status"] in ("M", "D"), "仅可撤销已跟踪文件的未暂存修改。")
            self.git("restore", "--worktree", "--", path, write=True)

    def selection(self, state, names):
        _check(not state["blocked"], "请先在终端处理冲突或完成进行中的 Git 操作。")
        paths = set(names)
        items = [item for item in state["staged"] if item["path"] in paths]
        _check(items and len(items) == len(names), "请选择当前已暂存的文件。")
        _check_scope(_paths(items), state["staged"])
        return items

    def commit(self, state, items, message):
        """Materialize precisely the reviewed blobs in a private index. --only
        would include later unstaged edits; temporarily resetting the real index
        could destroy a user's staging when a hook fails or the process exits.
        """
        self.check(write=True)
        _check(message.strip() and "\0" not in message, "请填写提交说明。")
        removals, additions = [], []
        for item in items:
            oid, mode, name = item["oid"], item["mode"], item["path"]
            if item.get("old") or item["status"] == "D":
                removals.append(f"0 {'0' * len(oid)}\t{item.get('old') or name}\0")
            if item["status"] != "D":
                additions.append(f"{mode} {oid}\t{name}\0")
        with tempfile.TemporaryDirectory(prefix="tcode-index-") as folder:
            index = Path(folder) / "index"
            self.git("read-tree", state["head"] or "--empty", index=index)
            self.git("update-index", "-z", "--index-info", index=index, data="".join(removals + additions).encode())
            prepared = self.git("diff", "--cached", "--name-only", "--no-renames", "--ignore-submodules=none",
                                "-z", "--", index=index)
            _check(set(_split(prepared)) == _paths(items), "实际提交范围与选择不符，已中止。")
            _check(self.status(stats=False)["version"] == state["version"])
            self.git("commit", "--cleanup=whitespace", "-F", "-", index=index,
                     data=message.strip().encode(), write=True, timeout=90)
        return self.git("rev-parse", "HEAD").decode().strip()

    def sync(self, state, action):
        self.check(write=True)
        remote = state["remote"]
        _check(not state["blocked"] and remote and state["branch"] and state["head"], "此分支没有可用的远端。")
        target = "refs/heads/" + remote["branch"]
        if action == "pull":
            _check(state["upstream"] and not state["work"] and not state["staged"],
                   "请先配置上游并保持工作区和暂存区干净。")
            self.git("pull", "--ff-only", "--no-rebase", "--no-autostash", "--no-recurse-submodules",
                     "--no-tags", remote["name"], target, write=True, timeout=90)
        else:
            publish = not state["upstream"]
            source = "refs/heads/" + state["branch"] if publish else state["head"]
            self.git("push", "--no-force", "--no-follow-tags", "--no-recurse-submodules",
                     *(["--set-upstream"] if publish else []), remote["name"], f"{source}:{target}",
                     write=True, timeout=90)

    def message_context(self, items):
        """The preview and model use identical, bounded staged-only context."""
        hidden = re.compile(r"(^|/)(\.env(?:\..*)?|\.npmrc|\.netrc|\.pypirc|id_(rsa|ed25519)|"
                            r".*(?:secret|credential|password).*|.*\.(pem|p12|pfx|key|jks))$", re.I)
        parts = []
        for item in items[:60]:
            if any(hidden.search(path) for path in (item["path"], item.get("old") or "")):
                parts.append("[已排除敏感文件]")
            else:
                parts.append(f"{item['status']} {item['path']}")
                if len(items) <= 30 and sum(map(len, parts)) < 11500:
                    patch = self.patch(item, staged=True, limit=3500)
                    parts.append(patch["diff"] or patch["notice"])
        if len(items) > 60:
            parts.append(f"另有 {len(items)-60} 个文件未展示")
        text = "\n".join(parts)
        text = re.sub(r"(?im)^.*(?:private key|api[_-]?key|access[_-]?token|authorization:|password|secret).*$",
                      "[已隐藏敏感行]", text)
        return redact_telemetry_text(text)
