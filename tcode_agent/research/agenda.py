"""Compute next checks without generating a question, reserving money or running a tool."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .autonomy import ACCOUNT, next_check

IDLE = 20 * 60
RECOVER = 30
BURST = 2
MAX_WAIT = 10
MAX_SIGNALS = 4096
SOURCE_EVENTS = {
    "project": frozenset({"material", "question", "plan", "observation", "review", "experiment"}),
    "chat": frozenset({"research_chat", "chat_invalidated", "attribution"}),
    "knowledge": frozenset({"knowledge", "literature", "invalidation"}),
}
MATERIAL = frozenset().union(*SOURCE_EVENTS.values())


@dataclass
class Deadlines:
    """One deadline per operation. Pending signals are separate from timers.

    Replacing the plan on completion of an old job must not consume signals
    received while it was running.
    """

    timers: dict[tuple, float] = field(default_factory=dict)
    pending: dict[tuple, tuple] = field(default_factory=dict)
    versions: OrderedDict = field(default_factory=OrderedDict)

    def notify(self, scope, kind, now, version=""):
        scope = tuple(scope)
        if version:
            key = (scope, kind, version)
            if key in self.versions:
                return False
            self.versions[key] = None
            if len(self.versions) > MAX_SIGNALS:
                self.versions.popitem(last=False)
        if len(self.pending) >= MAX_SIGNALS and scope not in self.pending:
            # A durable scan replaces excess hints. No unbounded list of keys.
            scope, kind = (), "refresh"
        first, when, kinds = self.pending.get(scope, (now, None, set()))
        kinds.add(kind)
        if kinds <= MATERIAL and kinds.isdisjoint({"invalidation", "chat_invalidated"}):
            when = min(first + MAX_WAIT, now + BURST)
        else:
            when = now
        self.pending[scope] = (first, when, kinds)
        return True

    def next_at(self):
        return min((*self.timers.values(), *(row[1] for row in self.pending.values())), default=None)

    def due(self, now):
        result = {}
        for key, (_, when, kinds) in list(self.pending.items()):
            if when <= now:
                result[key] = kinds
                del self.pending[key]
        for (scope, kind), when in list(self.timers.items()):
            if when <= now:
                result.setdefault(scope, set()).add(kind)
                del self.timers[scope, kind]
        return result

    def put(self, scope, kind, when):
        if when is not None:
            key = tuple(scope), kind
            self.timers[key] = min(when, self.timers.get(key, when))

    def replace(self, owner, plan):
        self.timers = {key: t for key, t in self.timers.items() if key[0][:2] != owner or key[1] == "rescan"}
        self.timers.update(plan.timers)


def civil_time(local, hhmm):
    """First occurrence in a fold, first valid minute after a spring gap."""
    h, m = map(int, hhmm.split(":"))
    target = local.replace(hour=h, minute=m, second=0, microsecond=0, fold=0)
    stamp = target.timestamp()
    if datetime.fromtimestamp(stamp, local.tzinfo).strftime("%H:%M") != hhmm:
        # Some changes skip half an hour. Walk actual minutes, not naive wall time.
        for _ in range(1440):
            previous = datetime.fromtimestamp(stamp - 60, local.tzinfo)
            if previous.replace(tzinfo=None) < target.replace(tzinfo=None):
                break
            stamp -= 60
    return stamp


def clock_time(now, zone, hhmm):
    local = datetime.fromtimestamp(now, ZoneInfo(zone))
    today = civil_time(local, hhmm)
    return today if today > now else civil_time(local + timedelta(days=1), hhmm)


def same_local_time(now, zone, days):
    """Presets refer to a local calendar day, independently of elapsed model cooldowns."""
    local = datetime.fromtimestamp(now, ZoneInfo(zone))
    target = local + timedelta(days=days)
    stamp = civil_time(target, local.strftime("%H:%M"))
    if datetime.fromtimestamp(stamp, local.tzinfo).strftime("%H:%M") == local.strftime("%H:%M"):
        return stamp + local.second + local.microsecond / 1_000_000
    return stamp


def recovery_at(db, owner, now):
    if db is None:
        return None
    row = db.execute(
        f"""
        SELECT min(due) FROM (
          SELECT CASE state WHEN 'reserved' THEN created+121 ELSE updated+181 END due
            FROM research_usage WHERE {ACCOUNT} AND state IN ('reserved','submitted')
          UNION ALL
          SELECT CASE state WHEN 'queued' THEN created+121 ELSE updated+181 END
            FROM research_deliveries WHERE {ACCOUNT} AND state IN ('queued','sending')
        )""",
        (*owner, *owner),
    ).fetchone()
    return min(now + RECOVER, row[0]) if row[0] is not None else None


def allowed_time(cfg, project, now, *, earliest=0, last=0, reset=0):
    """Use the same time zone, pause, local and account floors as the ledger."""
    return next_check(cfg, max(now, earliest, reset), last, project)
