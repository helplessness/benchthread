"""One execution owner for trusted final-result functions, behind remote-job v1.

Native asynchronous servers keep their own queues. This worker uses the same
job receipt store, SDK files and publication protocol as the public example.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext, closing
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import time

import httpx
from pydantic import ValidationError

from . import _job_store as store
from .compute import declaration
from .space import Problem, encode, fingerprint, require
from .workspace import prepare, retain


def now():
    return time.time_ns() // 1_000_000


class Worker:
    """A single worker per private data root. A route ID is never supplied by a tool."""

    def __init__(self, root, name, tools, revision, *, stations=None, personal=None):
        self.manifest = declaration(name, tools, revision)
        self.tools = {tool.name: tool for tool in tools}
        self.versions = {entry["name"]: entry["inputSchema"]["x-execution-revision"]
                         for entry in self.manifest["tools"]}
        self.root = Path(root).absolute()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if (not self.root.is_dir() or self.root.resolve() != self.root
                or os.name == "posix" and (self.root.stat().st_uid != os.geteuid()
                                           or self.root.stat().st_mode & 0o077)):
            raise ValueError("a private execution directory is required")
        self.stations = dict(stations or {})
        self.personal = personal
        self.stop = threading.Event()

    def directory(self, route, owner):
        return self.root / fingerprint(route, owner)

    @staticmethod
    def identifier(route, owner, request):
        require(isinstance(request, str) and re.fullmatch(r"[a-zA-Z0-9._-]{1,128}", request))
        return "remote-" + fingerprint(route, owner, request)[:32]

    def submit(self, route, owner, request, method, arguments, execution="", *, revision=None):
        key = self.identifier(route, owner, request)
        directory = self.directory(route, owner)
        signature = fingerprint(method, arguments)
        require(len(encode(arguments).encode()) <= 1024 * 1024, 413)
        with store.database(directory) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT arguments, status FROM jobs WHERE id=?", (key,)).fetchone()
            if row:
                saved = json.loads(row[0])
                require((saved["signature"], saved["execution"], saved["request"]) ==
                        (signature, execution, request), 409, "request_conflict")
                return dict(job_id=key, status=store.public_status(row[1]))
            tool = self.tools.get(method)
            require(tool is not None, 409, "unknown_method")
            refs = tool.validate(arguments, station=bool(route))
            binding = None
            permission = None
            output = key
            if route:
                require(route in self.stations and owner == "", 403)
                if refs or tool.publishes:
                    require(re.fullmatch(r"exec-[a-f0-9]{32}", execution), 403, "missing_grant")
                    issuer = self.stations[route]
                    require(issuer is not None, 403, "no_files")
                    # Reserve the exact method before any reverse HTTPS call. Until
                    # we persist a matching assignment this receipt is not runnable.
                    require(revision == self.versions[method], 409, "execution_revision_changed")
                    output = execution
                else:
                    require(not execution, 403, "unexpected_grant")
            else:
                require(owner and not execution and self.personal is not None, 403)
                permission = self.personal.tokens.compute_grant(owner)
                require(permission is not None, 403, "not_authorized")
                if refs or tool.publishes:
                    binding = self.personal.submit(key, refs, publish=tool.publishes)
            data = dict(route=route, owner=owner, request=request, method=method, args=arguments,
                        execution=execution, signature=signature, version=self.versions[method], binding=binding,
                        permission=permission)
            status = "authorizing" if execution else "running"
            db.execute("INSERT INTO jobs VALUES (?,?,?,?,'')", (key, encode(data), status, time.time()))
            db.execute("INSERT INTO activity(id,request_id,output,started_ms) VALUES (?,?,?,?)",
                       (key, request, output, now()))
        return dict(job_id=key, status="running")

    def cancel(self, route, owner, key):
        directory = self.directory(route, owner)
        store.record(directory, key)
        self._reject_pending(directory, route, owner, key, cancelled=True)
        return store.record(directory, key)[0]

    def _reject_pending(self, directory, route, owner, key, *, cancelled):
        # A validation error can race with cancellation. Neither may
        # replace an earlier decision or terminate an active invocation.
        with store.database(directory) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT arguments FROM jobs WHERE id=? AND status IN ('authorizing','running')",
                             (key,)).fetchone()
            if row:
                data = json.loads(row[0])
                if not route and data["binding"]:
                    self.personal.release_failed(owner, key, data["binding"])
                db.execute("UPDATE jobs SET status=?,result=? WHERE id=?",
                           ("cancelled" if cancelled else "failed", "" if cancelled else "invalid_arguments", key))
                db.execute("UPDATE activity SET stops=stops+?,finished_ms=? WHERE id=?",
                           (int(cancelled), now(), key))

    def _check_pending(self, data):
        # A pure-JSON job has no file ticket to check. Dropping a route
        # or revoking compute still has to stop a pending invocation.
        if data["route"]:
            require(not data["owner"] and data["route"] in self.stations, 409, "route_removed")
        else:
            require(self.personal is not None and data.get("permission") is not None and
                    self.personal.tokens.compute_grant(data["owner"]) == data["permission"],
                    409, "grant_changed")

    def _authorize(self, directory, key, data):
        self._check_pending(data)
        issuer = self.stations.get(data["route"])
        require(issuer is not None and data["execution"] and data["binding"] is None, 409, "binding_changed")
        ticket = issuer.ticket(data["execution"], data["request"], data["signature"])
        binding = ticket["assignment"]
        require(binding.get("method_revision") == data["version"], 409, "execution_revision_changed")
        # Never store the short-lived bearer. A cancellation while the
        # callback was in flight must win over this late response.
        with store.database(directory) as db:
            db.execute("UPDATE jobs SET arguments=?,status='running' WHERE id=? AND status='authorizing'",
                       (encode(dict(data, binding=binding)), key))

    def _lease(self, data, key):
        self._check_pending(data)
        binding = data["binding"]
        if not binding:
            require(not data["execution"], 409, "missing_grant")
            return None, nullcontext(None)
        if not data["route"]:
            require(self.personal is not None, 403)
            return self.personal.lease(data["owner"], key, binding)
        issuer = self.stations.get(data["route"])
        require(issuer is not None, 403)
        return issuer.lease(data["execution"], data["request"], binding)

    def _ready(self, directory):
        with closing(sqlite3.connect((directory / "jobs.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute("""SELECT id,arguments,status FROM jobs
                WHERE status IN ('authorizing','running','publishing') AND ready_at<=? ORDER BY ready_at LIMIT 1""",
                              (time.time(),)).fetchone()

    def step(self, directory):
        row = self._ready(directory)
        if not row:
            return
        key, raw, phase = row
        try:
            data = json.loads(raw)
            route, owner, method = data["route"], data["owner"], data["method"]
            require(self.directory(route, owner) == directory
                    and self.identifier(route, owner, data["request"]) == key
                    and fingerprint(method, data["args"]) == data["signature"]
                    and self.versions.get(method) == data["version"], 409, "binding_changed")
            if phase == "authorizing":
                self._authorize(directory, key, data)
                return
            tool = self.tools[method]
            retained = directory / key
            ref, client = self._lease(data, key)
            if ref is None:
                with client as files:
                    if phase == "running":
                        with tempfile.TemporaryDirectory(dir=directory) as temp:
                            work = Path(temp)
                            args = prepare(files, tool.entry["files"], data["args"], work / "inputs",
                                           required_formats=tool.required_formats)
                            if self.stop.is_set():
                                return
                            out = work / "outputs"
                            out.mkdir(mode=0o700)
                            try:
                                invoke = tool.bind(args, out)
                            except ValidationError:
                                self._reject_pending(directory, route, owner, key, cancelled=False)
                                return
                            with store.database(directory) as db:
                                self._check_pending(data)
                                if not db.execute("UPDATE jobs SET status='computing' WHERE id=? AND status='running'",
                                                  (key,)).rowcount:
                                    return
                                db.execute("UPDATE activity SET executions=executions+1 WHERE id=?", (key,))
                            phase = "computing"
                            answer = invoke()
                            if tool.publishes:
                                assignment = data["binding"] if route else None
                                limits = (dict(limit=assignment["budget"], members=assignment["members"])
                                          if assignment else {})
                                plan = retain(out, out, retained, data["execution"] or key, **limits)
                            with store.database(directory) as db:
                                db.execute("UPDATE activity SET computed_ms=? WHERE id=?", (now(), key))
                                if not tool.publishes:
                                    if not route and data["binding"]:
                                        self.personal.release_failed(owner, key, data["binding"])
                                    store.finish(db, key, encode(answer), now())
                                    return
                                db.execute("INSERT INTO output_plans VALUES (?,?)", (key, encode(plan)))
                                db.execute("UPDATE jobs SET status='publishing' WHERE id=?", (key,))
                            phase = "publishing"
                    else:
                        with store.database(directory) as db:
                            plan = json.loads(db.execute("SELECT manifest FROM output_plans WHERE id=?",
                                                         (key,)).fetchone()[0])
                    self._check_pending(data)
                    ref = files.publish(retained, plan)["ref"]
            require(tool.publishes and ref.get("kind") == "artifact_bundle", 409)
            with store.database(directory) as db:
                store.finish(db, key, encode(dict(status="completed", output_bundle=ref)), now())
        except Exception as exc:
            # Only preparation / delivery are retryable. An interrupted native
            # invocation is never put back in the ready queue.
            with store.database(directory) as db:
                if phase != "computing" and (isinstance(exc, httpx.HTTPError)
                        or isinstance(exc, Problem) and (exc.status >= 500 or exc.status == 403)):
                    store.defer_file_access(db, key, phase)
                elif phase == "authorizing":
                    store.authorization_failed(db, key)
                else:
                    db.execute("UPDATE jobs SET status='unknown' WHERE id=? AND status=?", (key, phase))

    def _directories(self):
        return (d for d in self.root.iterdir() if re.fullmatch("[a-f0-9]{64}", d.name)
                and not d.is_symlink() and (d / "jobs.sqlite").is_file() and not (d / "jobs.sqlite").is_symlink())

    def _work(self):
        while not self.stop.is_set():
            for directory in self._directories():
                if self.stop.is_set():
                    return
                try:
                    self.step(directory)
                except (OSError, sqlite3.Error):
                    continue
            self.stop.wait(.25)

    @contextmanager
    def running(self):
        # A second process must not interpret the first's live claim as a crash.
        with (self.root / "worker.lock").open("a+b") as lock:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            for directory in self._directories():
                with store.database(directory) as db:
                    db.execute("UPDATE jobs SET status='unknown' WHERE status='computing'")
            self.stop.clear()
            thread = threading.Thread(target=self._work, name="remote-job-worker")
            thread.start()
            try:
                yield
            finally:
                self.stop.set()
                thread.join()
