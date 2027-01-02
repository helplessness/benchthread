#!/usr/bin/env python3
"""Check public Git objects and actual release outputs without importing the application."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import zipfile
import zlib

if __package__:
    from .public_artifacts import MAX_FILE, Rejected, Scan, require
    from .public_policy import REVIEWED_HISTORY
else:
    from public_artifacts import MAX_FILE, Rejected, Scan, require
    from public_policy import REVIEWED_HISTORY

GIT_ENV = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1"}
GIT = ["git", "-c", "core.fsmonitor=false"]


def git(*args: str) -> bytes:
    return subprocess.check_output([*GIT, *args], env=GIT_ENV, stderr=subprocess.DEVNULL)


def commit(ref: str) -> str:
    return git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()


def changes(records: bytes, *, with_commits: bool = False):
    fields = iter(records.split(b"\0"))
    revision = ""
    for raw in fields:
        if not raw:
            continue
        if with_commits:
            if raw.startswith(b"commit:"):
                require(re.fullmatch(rb"commit:[0-9a-f]{40}(?:[0-9a-f]{24})?", raw), "invalid-history-commit")
                revision = raw[7:].decode()
                continue
            require(revision, "missing-history-commit")
            raw = raw.removeprefix(b"\n")  # First diff after a pretty-format header.
        require(raw.startswith(b":"), "invalid-diff")
        _, mode, _, oid, status = raw.split()
        name = next(fields, b"").decode()
        require(name and status in (b"A", b"M", b"T"), "unresolved-git-entry")
        yield name, mode, oid, revision


def tree(rev: str):
    for item in git("ls-tree", "--full-tree", "-r", "-z", rev).split(b"\0"):
        if item:
            info, name = item.split(b"\t", 1)
            mode, _, oid = info.split()
            yield name.decode(), mode, oid, ""


def staged():
    # Use the index object IDs, including the temporary index used by partial commits.
    require(not git("ls-files", "-u", "-z"), "unresolved-git-entry")
    return changes(git("diff", "--cached", "--raw", "--no-abbrev", "--no-renames",
                       "--no-ext-diff", "--diff-filter=d", "-z", "--"))


def history(rev: str, exclusions: list[str]):
    # A secret added and removed in the same push is still public in its first commit.
    return changes(git("log", "--format=commit:%H", "--raw", "--no-abbrev", "--no-renames",
                       "--no-ext-diff", "--root", "--diff-merges=first-parent", "--diff-filter=d",
                       "-z", rev, *exclusions, "--"), with_commits=True)


def git_scan(scan: Scan, entries) -> None:
    done = set()
    with subprocess.Popen([*GIT, "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env=GIT_ENV) as reader:
        try:
            for name, mode, oid, revision in entries:
                if mode not in (b"100644", b"100755"):
                    scan.reject(name, "non-regular-git-entry")
                    continue
                review = REVIEWED_HISTORY.get((revision, name)) if revision else None
                key = (name, oid, review)
                if key in done:
                    continue
                done.add(key)
                reader.stdin.write(oid + b"\n")
                reader.stdin.flush()
                info = reader.stdout.readline().split()
                require(len(info) == 3 and info[:2] == [oid, b"blob"], "missing-git-blob")
                size = int(info[2])
                require(0 <= size <= MAX_FILE, "git-file-size-limit")
                data = reader.stdout.read(size)
                require(len(data) == size and reader.stdout.read(1) == b"\n", "invalid-git-blob")
                if review and hashlib.sha256(data).hexdigest() == review[0]:
                    # Share the size limits, never the content cache. The same
                    # blob in a different commit or artifact must be checked again.
                    checked = Scan(files=scan.files, size=scan.size)
                    checked.inspect(name, data)
                    scan.files, scan.size = checked.files, checked.size
                    if checked.findings != [(name, review[1], review[2])]:
                        checked.finish()
                else:
                    scan.inspect(name, data)
        finally:
            reader.stdin.close()
            reader.stdout.close()
    require(reader.returncode == 0, "git-read-failed")


def worktree(scan: Scan) -> None:
    root = Path(git("rev-parse", "--show-toplevel").decode().strip()).resolve()
    names = git("ls-files", "--full-name", "-co", "--exclude-standard", "-z", ":/").split(b"\0")
    for raw in sorted(set(names) - {b""}):
        name = raw.decode()
        f = root / name
        if f.parent.resolve() != f.parent or f.is_symlink():
            scan.reject(name, "symlink")
            continue
        if not f.exists():  # tracked deletion
            continue
        require(f.is_file() and f.stat().st_size <= MAX_FILE, "invalid-worktree-file")
        scan.inspect(name, f.read_bytes())


def pushed(remote: str):
    for line in sys.stdin:
        _, local, _, previous = line.split()
        require(all(re.fullmatch(r"[0-9a-f]{40,64}", ref) for ref in (local, previous)), "invalid-push")
        if not local.strip("0"):
            continue  # branch deletion
        head = commit(local)
        if previous.strip("0"):
            exclude = ["^" + commit(previous)]
        else:
            # Only exclude refs known to be present on THIS remote.
            exclude = ["--not", "--remotes=" + remote] if re.fullmatch(r"[\w.-]+", remote) else []
        yield from tree(head)
        yield from history(head, exclude)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--staged", action="store_true")
    source.add_argument("--tree", metavar="REV")
    source.add_argument("--pre-push", metavar="REMOTE")
    source.add_argument("--worktree", action="store_true")
    parser.add_argument("--since", metavar="BASE", help="also scan commits after BASE, including intermediate files")
    for kind in ("source", "bundle", "wheel", "sdist", "npm", "apk", "directory", "desktop", "docker-save"):
        parser.add_argument("--" + kind, action="append", type=Path, default=[])
    args = parser.parse_args()
    scan = Scan()
    require(not args.since or args.tree, "since-needs-tree")
    if args.staged:
        git_scan(scan, staged())
    elif args.tree:
        rev = commit(args.tree)
        entries = tree(rev)
        if args.since:
            from itertools import chain
            exclusions = ["^" + commit(args.since)] if args.since.strip("0") else []
            entries = chain(entries, history(rev, exclusions))
        git_scan(scan, entries)
    elif args.pre_push:
        git_scan(scan, pushed(args.pre_push))
    elif args.worktree:
        worktree(scan)
    for kind in ("source", "bundle", "wheel", "sdist", "npm", "apk"):
        for path in getattr(args, kind):
            scan.archive(path, kind)
    for path in args.directory:
        scan.directory(path)
    for path in args.desktop:
        scan.desktop(path)
    layers = sum(scan.docker_save(path) for path in args.docker_save)
    require(args.staged or args.pre_push or scan.files, "no-inputs")
    scan.finish()
    print(f"Public release OK ({scan.files} files, {scan.size} bytes, {layers} image layers).")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Rejected as error:
        raise SystemExit(f"Public release blocked\n{error}") from None
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.CalledProcessError,
            tarfile.TarError, zipfile.BadZipFile, zlib.error, EOFError) as error:
        # Parser/backend exceptions can contain a secret, untrusted path or terminal escapes.
        raise SystemExit(f"Public release check incomplete ({type(error).__name__}).") from None
