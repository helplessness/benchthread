"""Event and deadline routing for the existing station research worker.

Only IDs, permissions to wake and deadlines are cached. All authority to read,
pay, deliver or resume is resolved by the original services at use time.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock

from fastapi import HTTPException

from ..maintenance.runtime import background_allowed
from ..research import (
    delivery,
    execution,
    history_access,
    history_index,
    history_sources,
    wake,
)
from ..research.agenda import (
    IDLE,
    MATERIAL,
    MAX_SIGNALS,
    RECOVER,
    SOURCE_EVENTS,
    Deadlines,
    allowed_time,
    clock_time,
    recovery_at,
)
from ..research.autonomy import ACCOUNT, ControlStore, ResearchScope
from ..research.config import load_research_settings
from ..research.decision_schema import SCOPE_WHERE
from ..research.notifications import timestamp
from ..research.schema import schema_version
from . import research_access, research_authority, research_delivery, research_runtime
from .server_discovery import configured
from .state import ServerState

logger = logging.getLogger(__name__)
_UNAVAILABLE = (HTTPException, ValueError, LookupError, RuntimeError, OSError, sqlite3.Error)
DAY = 86400


def _stamp(path):
    try:
        st = path.stat()
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns
    except OSError:
        return None


@dataclass
class AccountPlan:
    deadlines: Deadlines = field(default_factory=Deadlines)
    projects: dict = field(default_factory=dict)
    history_domains: dict = field(default_factory=dict)
    paths: dict = field(default_factory=dict)
    stamps: dict = field(default_factory=dict)
    reminder: bool = False
    retry: bool = False

    def watch(self, scope, directory, kinds):
        self.projects.setdefault(scope, set()).update(kinds)
        self.paths[scope] = directory

    def changed(self):
        return any(_stamp(path) != stamp for path, stamp in self.stamps.items())

    def carry_over(self, previous, scheduled, owner, now):
        """Rebuilding a timetable does not consume a check or acknowledge a write."""
        probe = (owner, "probe")
        if probe in self.deadlines.timers and probe in scheduled.timers:
            self.deadlines.put(owner, "probe", scheduled.timers[probe])
            # A ledger or an unrelated topic can cause any number of replans
            # between two probes. Keep the baseline until the probe is claimed.
            for path in self.stamps.keys() & previous.stamps.keys():
                self.stamps[path] = previous.stamps[path]
        for (scope, op), due in scheduled.timers.items():
            if scope[:2] != owner or due > now:
                continue
            # A completed plan enumerates future times only. If an earlier
            # deadline just elapsed it must still go through live eligibility.
            if (op == "remind" and self.reminder) or (
                op in ("analyze", "discovery", "dispatch") and scope in self.projects
            ):
                self.deadlines.put(scope, op, due)


def _notice_times(plan, db, store, now):
    # Read just the time fields. Re-fetch the audience and every notice when due.
    rows = db.execute(
        """SELECT n.updated_at,n.level,json_extract(n.body,'$.deadline'),r.snoozed_until
        FROM research_notices n LEFT JOIN research_notice_state r
        ON r.notice_id=n.notice_id AND r.recipient=n.user_id
        WHERE n.tenant_id=? AND n.user_id=? AND n.workspace_id=? AND n.research_id=?
        AND n.level>=2 AND (n.pending OR COALESCE(r.read_version,0)<n.version)""",
        store.scope,
    )
    for updated, level, deadline, until in rows:
        due = [timestamp(updated) + 900] if level < 4 else []
        if until and until != "next_change":
            due.append(timestamp(until))
        if deadline:
            due.extend((deadline - 3600, deadline))
        for t in due:
            if t > now:
                plan.put(store.scope[:2], "remind", t)


def _project_times(out, control, project, grants, cfg, status, watchers, now, *, reminder=False):
    key = (project.workspace_id, project.research_id)
    store, grant = research_access.validate_project(control, project, grants)
    scope = store.scope
    timers = out.deadlines
    types = {"notice"} if reminder else set(SOURCE_EVENTS["project"])
    history = grant.get("history", {}) if not reminder and load_research_settings().history_available else {}
    if history:
        for path in history_sources.paths(store, history, control.root):
            for file in (path, Path(str(path) + "-wal")):
                out.stamps[file] = _stamp(file)
        domains = set(history["sources"])
        if "knowledge" in domains and not load_research_settings().knowledge_links_active:
            domains.remove("knowledge")
        out.history_domains[scope] = domains
        for domain in domains:
            types.update(SOURCE_EVENTS[domain])
    out.watch(scope, store.workdir, types)
    if not reminder:
        from ..research.paper_queries import retire_disabled
        retire_disabled(store)
    with store.transaction() as db:
        if reminder:
            _notice_times(timers, db, store, now)
            return
        earliest = status.get("next_check")
        if earliest is None:
            return
        if earliest > now:
            timers.put(scope, "analyze", earliest)
        from ..research import followups
        review_at = followups.next_due(db, store, now)
        if review_at is not None and history_access.plan_allows(db, store):
            target = review_at if review_at > now else now + history_index.YIELD
            timers.put(scope, "analyze", allowed_time(cfg, project, now, earliest=target))
        if history and load_research_settings().history_available and history_access.plan_allows(db, store):
            model_at = history_access.model_floor(control, key, earliest)
            due = history_index.next_due(db, store, history, now, model_at=model_at)
            if due is not None:
                # Yield only if another worker just had an opportunity to
                # drain an overdue page. Preserve a future deadline exactly.
                target = due if due > now else now + history_index.YIELD
                timers.put(scope, "analyze", allowed_time(cfg, project, now, earliest=target))
        for rule, until in db.execute(
            f"""SELECT revisit_when, snoozed_until FROM research_questions
                WHERE sequence IN (SELECT max(sequence) FROM research_questions WHERE {SCOPE_WHERE}
                GROUP BY question_id) AND tracking_state IN ('tracking','snoozed')""",
            scope,
        ):
            check = json.loads(rule)
            if check["type"] == "manual":
                continue
            review = max(timestamp(until), timestamp(check.get("review_at")))
            if review > now:
                timers.put(scope, "analyze", allowed_time(cfg, project, now, earliest=review, reset=earliest))
        if key in watchers and schema_version(db) >= 29:
            from ..research.discovery import _read

            sub = _read(db, store)
            out.watch(scope, store.workdir, {"subscription"})
            for qid, watch in sub["config"].items():
                if watch.get("workspace"):
                    types.update(("knowledge", "literature"))
                    out.watch(scope, store.workdir, types)
                last = sub["cursor"][qid]["last"]
                target = max(
                    sub["last_check"] + DAY if sub["last_check"] else 0,
                    last + watch["days"] * DAY if last else 0,
                )
                when = allowed_time(cfg, project, now, earliest=target, reset=earliest)
                if when and when > now:
                    timers.put(scope, "discovery", when)


def build_plan(control, now):
    """Reconstruct deadlines from scoped, committed records. Never call a provider."""
    out = AccountPlan()
    owner = control.owner
    timers = out.deadlines
    with control.db() as db:
        if not db:
            return out
        cfg, _, _, grants = control._prefs(db)
        prefs, _, _, recipients = control._prefs(db, "reminder")
        timers.put(owner, "recover", recovery_at(db, owner, now))
        dispatch, watch = set(), set()
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='research_wakeups'").fetchone():
            for ws, pid, kind in db.execute(
                f"SELECT workspace_id,research_id,kind FROM research_wakeups WHERE {ACCOUNT}", owner
            ):
                if kind.startswith("clear_history:"):
                    timers.put((*owner, ws, pid), "cleanup", now + RECOVER)
                if kind in ("dispatch", "discovery"):
                    (dispatch if kind == "dispatch" else watch).add((ws, pid))
        out.reminder = bool(delivery.channel(prefs))
        if out.reminder:
            if prefs.mode == "digest" or prefs.daily_digest:
                timers.put(owner, "remind", clock_time(now, prefs.timezone, prefs.digest_time))
            if prefs.quiet_start != prefs.quiet_end:
                timers.put(owner, "remind", clock_time(now, prefs.timezone, prefs.quiet_end))
            for row in db.execute(
                f"SELECT expires FROM research_presence WHERE {ACCOUNT} AND expires>? AND busy=1",
                (*owner, now),
            ):
                timers.put(owner, "remind", row[0])
            for row in db.execute(
                f"SELECT created FROM research_deliveries WHERE {ACCOUNT} "
                "AND purpose='instant' AND created>? AND state<>'cancelled'",
                (*owner, now - DAY),
            ):
                timers.put(owner, "remind", row[0] + DAY)
    if cfg.frequency != "never" or out.reminder or dispatch:
        timers.put(owner, "probe", now + IDLE)
    for ws, pid in dispatch:
        try:
            s, _ = research_access._bound(control, ResearchScope(workspace_id=ws, research_id=pid))
            with s.transaction() as db:
                out.watch(s.scope, s.workdir, {"dispatch"})
                state = execution.wakeup_state(db, s)
                if state == "recover":
                    row = execution.pending_op(db, s)
                    lease = timestamp(row["lease_until"]) if row and row["lease_until"] else 0
                    timers.put(
                        s.scope, "dispatch", min(now + RECOVER, lease) if lease > now else now + RECOVER
                    )
                elif state == "waiting":
                    from ..research.question_execution import expiry
                    pending_until = expiry(db, s)
                    if pending_until:
                        timers.put(s.scope, "dispatch", max(now,pending_until))
                    until = execution.preference(db, s)["scope"].get("until", 0)
                    if until > now:
                        timers.put(s.scope, "dispatch", until)
        except (sqlite3.Error, OSError, RuntimeError):
            out.retry = True
        except _UNAVAILABLE:
            continue
    if cfg.frequency != "never":
        statuses = {(v["workspace_id"], v["research_id"]): v for v in control.view(now=now)["project_usage"]}
        for project in cfg.projects:
            try:
                _project_times(
                    out,
                    control,
                    project,
                    grants,
                    cfg,
                    statuses[project.workspace_id, project.research_id],
                    watch,
                    now,
                )
            except (sqlite3.Error, OSError, RuntimeError):
                out.retry = True
            except _UNAVAILABLE:
                continue
    if out.reminder:
        for project in prefs.projects:
            try:
                _project_times(out, control, project, recipients, prefs, {}, (), now, reminder=True)
            except (sqlite3.Error, OSError, RuntimeError):
                out.retry = True
            except _UNAVAILABLE:
                continue
    # Keep only file identity, no application data or open SQLite connections.
    files = {control.path}
    for folder in set(out.paths.values()):
        files.add(load_research_settings().database_path(folder))
    for path in files:
        for name in (path, Path(str(path) + "-wal")):
            out.stamps[name] = _stamp(name)
    return out


def _invalidate(control, dirty, now):
    cfg, _, _, grants = control.preferences()
    for p in cfg.projects:
        domains = dirty.get((p.workspace_id, p.research_id))
        if not domains:
            continue
        try:
            store, grant = research_access.validate_project(control, p, grants)
            if grant.get("history"):
                history_index.invalidate(store, grant["history"], now, domains=domains)
        except _UNAVAILABLE:
            continue


class ResearchSchedule:
    """Single event-loop owner of hints, wall-clock deadlines and running jobs."""

    def __init__(self, root, *, clock=time.time):
        self.root = Path(root).resolve()
        self.clock = clock
        self.event = asyncio.Event()
        self.queue = Deadlines()
        self.plans = {}
        self.running = {}
        self.dirty = {}
        self.errors = {}
        self.limit = asyncio.Semaphore(3)
        self.closed = False
        self.boot = None
        self.invalidations = {}
        self.warming = False
        self.early = {}
        self.overflow = False

    def receive(self, change):
        if self.closed or (change.root and Path(change.root) != self.root):
            return
        if change.kind == "clock_change":
            # The event loop verifies the change against its own last sample.
            # A concurrent due time or material signal needs only one replan.
            if self.plans:
                self.event.set()
            return
        if change.kind == "refresh":
            self.signal((), "refresh")
            return
        if change.kind in ("settings", "ledger", "subscription", "dispatch") and change.scope:
            self.signal(change.scope, change.kind, change.version)
            return
        # During startup or a scope change the new plan may not have installed
        # its watch yet. Keep only identifiers until the replacement is live.
        owner = change.scope[:2]
        installing = self.warming or any(
            op == "recompute" and (not owner or owner == account) for account, op in self.running
        )
        if installing or (owner and "settings" in self.queue.pending.get(owner, (0, 0, set()))[2]):
            key = (change.scope, change.workdir, change.kind)
            if key in self.early or len(self.early) < MAX_SIGNALS:
                self.early[key] = change
            else:
                self.overflow = True
        for owner, plan in tuple(self.plans.items()):
            if change.scope and change.scope[:2] != owner:
                continue
            for scope, kinds in plan.projects.items():
                if change.kind not in kinds or (change.scope and scope[: len(change.scope)] != change.scope):
                    continue
                if change.workdir and Path(change.workdir) != Path(plan.paths[scope]):
                    continue
                self.signal(scope, change.kind, change.version)

    def _replay(self, owner, plan):
        for change in self.early.values():
            for scope, kinds in plan.projects.items():
                if change.kind not in kinds or (change.scope and scope[: len(change.scope)] != change.scope):
                    continue
                if not change.workdir or Path(change.workdir) == Path(plan.paths[scope]):
                    self.signal(scope, change.kind, change.version)
        if self.overflow:
            self.signal(owner, "rescan")
        if not self.warming and not any(
            op == "recompute" and account != owner for account, op in self.running
        ):
            self.early.clear()
            self.overflow = False

    def signal(self, scope, kind, version=""):
        if not self.closed and self.queue.notify(scope, kind, self.clock(), version):
            self.event.set()

    def _launch(self, owner, op, scope):
        key = owner, op
        if key in self.running:
            self.dirty.setdefault(key, set()).add(scope)
            return
        self.dirty[key] = {scope}
        self.running[key] = asyncio.create_task(self._run(owner, op), name="research-" + op)

    async def _run(self, owner, op):
        key = owner, op
        try:
            while self.dirty.get(key) and not self.closed and background_allowed() and not configured():
                pending = self.dirty.pop(key)
                only = None if owner in pending else {s[2:] for s in pending}
                try:
                    await self._execute(owner, op, only)
                    self.errors.pop(key, None)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - isolate failures without logging sensitive input
                    delay = min(IDLE, 2 * self.errors.get(key, 15))
                    self.errors[key] = delay
                    self.queue.put(owner, "rescan" if owner else "refresh", self.clock() + delay)
                    self.event.set()
                    logger.warning("科研检查暂不可用，将按原范围重试")
                    break
                if op not in ("refresh", "recompute", "probe"):
                    self.signal(owner, "recompute")
        finally:
            self.running.pop(key, None)
            self.dirty.pop(key, None)

    async def _execute(self, owner, op, only):
        if op == "refresh":
            accounts = await asyncio.to_thread(research_runtime._accounts, self.root)
            for control in accounts:
                self.signal(control.owner, "rescan")
            return
        control = ControlStore(self.root, *owner)
        if op == "recompute":
            plan = await asyncio.to_thread(build_plan, control, self.clock())
            if self.closed:
                return
            previous = self.plans.get(owner)
            if previous:
                plan.carry_over(previous, self.queue, owner, self.clock())
            if plan.deadlines.timers or plan.projects:
                self.plans[owner] = plan
            else:
                self.plans.pop(owner, None)
            fault = (owner, "project")
            if plan.retry:
                # Several work lanes can finish and replan in a single round.
                # Advance backoff only once the previous retry is actually due.
                when = self.queue.timers.get((owner, "retry"))
                if when is None or when <= self.clock():
                    self.errors[fault] = min(IDLE, self.errors.get(fault, RECOVER / 2) * 2)
                    when = self.clock() + self.errors[fault]
                plan.deadlines.put(owner, "retry", when)
            else:
                self.errors.pop(fault, None)
            self.queue.replace(owner, plan.deadlines)
            self._replay(owner, plan)
            self.event.set()
        elif op == "probe":
            plan = self.plans.get(owner)
            if plan and await asyncio.to_thread(plan.changed):
                self.signal(owner, "rescan")
            elif plan and self.plans.get(owner) is plan:
                self.queue.put(owner, "probe", self.clock() + IDLE)
                self.event.set()
        elif op == "analyze":
            dirty = self.invalidations.pop(owner, {})
            if dirty:
                await asyncio.to_thread(_invalidate, control, dirty, self.clock())
            async with self.limit:
                await research_runtime.analyze_once(control, only=only)
        elif op == "remind":
            await research_delivery.send_due(control)
        elif op == "recover":
            await asyncio.to_thread(control.recover, self.clock())
        elif op in ("dispatch", "discovery", "cleanup"):
            await asyncio.to_thread(research_authority.recover, control, kinds={op}, only=only)

    def drain(self):
        due = self.queue.due(self.clock())
        for scope, kinds in due.items():
            owner = scope[:2]
            if not owner:
                self._launch((), "refresh", ())
                continue
            ops = kinds.intersection(
                {"analyze", "remind", "recover", "dispatch", "discovery", "probe", "cleanup", "recompute"}
            )
            plan = self.plans.get(owner)
            if "retry" in kinds:
                kinds.add("rescan")
            if kinds & {"rescan", "settings"}:
                ops.update(("recompute", "analyze", "remind", "discovery", "dispatch"))
            if "rescan" in kinds:
                ops.add("recover")
            if kinds & {"ledger", "subscription"}:
                ops.add("recompute")
            if "subscription" in kinds:
                ops.add("discovery")
            if "notice" in kinds and plan and plan.reminder:
                ops.add("remind")
            if kinds & MATERIAL and plan and scope in plan.projects:
                ops.add("analyze")
                changed = {d for d in plan.history_domains.get(scope, ()) if kinds & SOURCE_EVENTS[d]}
                if changed:
                    dirty = self.invalidations.setdefault(owner, {})
                    dirty.setdefault(scope[2:], set()).update(changed)
                if "subscription" in plan.projects[scope]:
                    ops.add("discovery")
            for op in ops:
                self._launch(owner, op, scope)
        return len(due)

    async def serve(self, boot):
        loop = asyncio.get_running_loop()
        self.boot = boot
        # Only schedule one callback for a burst from SQLite writer threads.
        # If the bridge fills, refresh from committed records once.
        pending = {}
        lock = Lock()

        def deliver():
            with lock:
                changes = tuple(pending.values())
                pending.clear()
            for change in changes:
                self.receive(change)

        def accept(change):
            if self.closed or (change.root and Path(change.root) != self.root):
                return
            with lock:
                first = not pending
                key = (change.scope, change.workdir, change.kind)
                if key not in pending and len(pending) >= MAX_SIGNALS:
                    pending[()] = wake.Change("refresh")
                else:
                    pending[key] = change
                if first:
                    loop.call_soon_threadsafe(deliver)

        self.warming = True
        stop = wake.listen(accept)
        try:
            try:
                accounts = await asyncio.to_thread(research_runtime._accounts, self.root)
                for control in accounts:
                    self.signal(control.owner, "recompute")
            except _UNAVAILABLE:
                self.queue.put((), "refresh", self.clock() + RECOVER)
            self.warming = False
            if not self.queue.pending:
                self.early.clear()
                self.overflow = False
            wall, steady = self.clock(), loop.time()
            while not self.closed and background_allowed() and not configured():
                self.event.clear()
                later, tick = self.clock(), loop.time()
                if self.plans and abs((later - wall) - (tick - steady)) > 5:
                    for owner in self.plans:
                        self.signal(owner, "rescan")
                wall, steady = later, tick
                self.drain()
                when = self.queue.next_at()
                try:
                    if when is None:
                        await self.event.wait()
                    else:
                        await asyncio.wait_for(self.event.wait(), max(0.01, when - self.clock()))
                except TimeoutError:
                    pass
        finally:
            stop()
            self.closed = True
            tasks = tuple(self.running.values())
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.plans.clear()


async def serve(boot):
    if configured() or not background_allowed():
        return
    if not load_research_settings().dynamic_scheduling:
        # Explicit compatibility mode only. Preserve ordinary task polling.
        if boot is not None:
            await asyncio.shield(boot)
        while background_allowed() and not configured():
            await asyncio.sleep(RECOVER)
            await research_runtime.tick()
        return
    await ResearchSchedule(ServerState.get_workdir()).serve(boot)
