"""Offline commands run by the local account, never exposed as HTTP routes."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

from .guard import Control
from .paths import Blocked, digest, require_root
from .recovery import Recovery
from .snapshot import capture, inspect_snapshot, restore_copy, with_templates


def _configure(entry, root):
    from .deployment import environment
    project = Path(__file__).resolve().parents[2]
    os.environ["TCODE_WORKDIR"] = str(root)
    if entry == "desktop":
        from ..server.desktop_launcher import configure_environment

        if not getattr(sys, "frozen", False):
            environment(project, desktop=True)
        configure_environment(project, root, None)
    if entry in {"web", "script"}:
        from ..server.launcher import _configure_site_paths, _default_env_file, _load_env_file
        from ..server.server_discovery import configured
        if entry == "script":
            environment(project)
            os.environ.setdefault("TCODE_WORKER_LOG_DIR", str(project / "runs/worker_logs"))
            os.environ.setdefault("TCODE_TRACKER_API_TOKEN_FILE", str(project / "tmp/tracker-api.token"))
        if configured():
            _configure_site_paths(str(root))
        else:
            default = next((p for p in [project / ".tcode-local", Path.cwd() / ".tcode-local"]
                            if p.is_dir()), project if entry == "script" or (project / "tcode.json").is_file() else root)
            os.environ.setdefault("TCODE_CONFIG_ROOT", str(default))
        if entry == "web":
            _load_env_file(os.environ.get("TCODE_ENV_FILE") or _default_env_file(str(root)))


def _chat_probe(control, candidate, reviewer):
    from ..session import SessionEventStore, SessionSQLiteStore

    recovery = Recovery(control)
    token = "maintenance-" + control.state["snapshot_ref"]
    recovery.acquire(candidate, probe=token, subject="offline", reviewer=reviewer,
                     limit=1, frozen={})
    # This ID and database belong to the disposable operations probe. No user
    # request, subscription, shared task queue or external provider is involved.
    workdir = str(control.directory / "probes" / token)
    body = {"id": token, "title": "Offline check", "messages": []}
    proof = {"id": token, "terminal": True, "settled": True}

    def verify(identifier):
        stored = SessionSQLiteStore.get(identifier, workdir=workdir)
        events = SessionEventStore.list(identifier, workdir=workdir)
        if not stored or stored["title"] != body["title"] or len(events) != 1:
            raise Blocked("probe_not_verified")
        return proof

    def run(identifier):
        SessionEventStore.record_snapshot(identifier, snapshot=body, workdir=workdir)
        SessionSQLiteStore.upsert(body, workdir=workdir)
        return verify(identifier)

    result = recovery.accept_probe(request_id=token, subject="offline", payload=body,
                                   storage_available=True)
    if result == "lookup_only":
        if not SessionSQLiteStore.db_path(workdir).is_file():
            raise Blocked("unconfirmed_outcome")
        recovery.confirm_probe(token, verify(token))
    else:
        recovery.execute_probe(token, run)
    recovery.open_chat(candidate)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("command", choices=("preflight", "status", "enroll", "snapshot", "freeze", "inspect",
                                            "restore-copy", "reopen-chat", "backup-control",
                                            "restore-control", "move-desktop", "move-site"))
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--entry", choices=("web", "script", "desktop", "direct"), default="web")
    parser.add_argument("--snapshot")
    parser.add_argument("--destination", type=Path)
    parser.add_argument("--control-file", type=Path)
    parser.add_argument("--include", action="append", default=[], metavar="LABEL=PATH")
    parser.add_argument("--reviewer")
    parser.add_argument("--reset-site-admin", metavar="CURRENT_ADMIN_ID")
    args = parser.parse_args(argv)
    if args.command == "move-site" and args.entry not in {"web", "script", "direct"}:
        parser.error("move-site requires a Web installation")
    if args.reset_site_admin is not None and (args.command != "move-site" or not args.reset_site_admin):
        parser.error("administrator recovery requires move-site and the designated administrator")
    if (args.command in {"backup-control", "restore-control"}) != bool(args.control_file):
        parser.error("--control-file is required exclusively for control backup and recovery")
    if args.command == "move-desktop" and args.entry != "desktop":
        parser.error("move-desktop requires --entry desktop")
    if args.command in {"restore-copy", "reopen-chat", "move-desktop", "move-site"} and not args.destination:
        parser.error("an independent --destination is required")
    if args.command in {"enroll", "reopen-chat", "move-desktop", "move-site"} and not args.reviewer:
        parser.error("supply --reviewer with the local approval reference")
    if args.snapshot and args.command not in {"inspect", "restore-copy", "reopen-chat"}:
        parser.error("unexpected --snapshot")
    if args.include and args.command not in {"snapshot", "freeze"}:
        parser.error("unexpected --include")
    try:
        root = require_root(args.workdir)
        inspect_only = args.command in {"inspect", "status", "restore-copy"}
        if not inspect_only:
            _configure(args.entry, root)
        if args.command == "preflight":
            print(json.dumps(Control(root).preflight(), sort_keys=True))
            return 0
        if args.command == "restore-control":
            print(json.dumps(Control(root).recover_control(args.control_file), sort_keys=True))
            return 0
        enroll = args.command == "enroll"
        with Control(root).hold(create=enroll, adopt=enroll, inspect_only=inspect_only) as control:
            # A terminated owner can leave an R4 record with a dirty runtime
            # marker. Only the offline path holds this root without a live
            # owner. Report the same admission decision as the next startup.
            if args.command == "status" and control.state["admission"] == "normal":
                control.require_normal()
            if args.command in {"move-desktop", "move-site"}:
                from .relocate import move
                reset = None
                if args.reset_site_admin:
                    from getpass import getpass
                    if not sys.stdin.isatty():
                        raise Blocked("interactive_confirmation_required")
                    password = getpass("部署管理员新密码 ")
                    if password != getpass("确认新密码 "):
                        raise Blocked("password_confirmation_mismatch")
                    reset = args.reset_site_admin, password
                print(json.dumps(move(control, args.destination, args.reviewer,
                                      web=args.command == "move-site", reset_admin=reset), sort_keys=True))
                return 0
            if args.command == "backup-control":
                control.export_control(args.control_file)
            if enroll:
                control.require_normal()
                if control.state["revision"] != 2:
                    raise Blocked("already_registered")
                control.change(scope={"enrolled_by": digest(args.reviewer)})
            if args.command in {"snapshot", "freeze"}:
                extras = {}
                for item in args.include:
                    name, path = item.split("=", 1)
                    if not path or name in extras:
                        raise Blocked("invalid_backup_root")
                    extras[name] = Path(path).expanduser()
                args.snapshot = capture(control, freeze=args.command == "freeze",
                                        extra=with_templates(root, extras))
            if args.command == "restore-copy":
                restore_copy(control, args.destination, args.snapshot)
            if args.command == "reopen-chat":
                if args.snapshot != control.state["snapshot_ref"]:
                    raise Blocked("approval_mismatch")
                _chat_probe(control, args.destination, digest(args.reviewer))
            result = (inspect_snapshot(control, args.snapshot)
                      if args.command in {"inspect", "freeze", "snapshot", "restore-copy"}
                      else control.status())
            print(json.dumps(result, sort_keys=True))
            return 2 if result.get("issues") else 0
    except (Blocked, OSError, ValueError, KeyError, sqlite3.Error) as exc:
        code = str(exc) if isinstance(exc, Blocked) else "offline_check_failed"
        print(json.dumps({"reason_code": code, "admission": "closed"}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
