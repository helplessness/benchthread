"""Site-local research preferences and durable per-account request reservations.

Only the scheduler can create a charge. Neither a browser estimate nor a
research suggestion carries authority to send a request.
"""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator, model_validator

from ..maintenance.paths import require_root
from ..sqlite_runtime import connect
from . import wake
from .decision_models import Contract, Count, Key, Write
from .decision_store import Conflict, digest, require_version
from .models import canonical_json

PRESETS = {
    "never": (0, 0, 0, 0), "low": (1440, 1, 1, 8000),
    "normal": (360, 4, 4, 32000), "frequent": (120, 12, 12, 96000),
}
CLOCK = r"^([01]\d|2[0-3]):[0-5]\d$"
ACTIVE_STATES = ("reserved", "submitted", "unknown")
DEFAULT_TIMEZONE = "UTC"
ACCOUNT = "tenant_id=? AND user_id=?"
MONEY_LIMITS = ("monthly_micros", "daily_micros", "per_request_micros")
_CURRENCY = r"^[A-Z]{3}$"
LIMIT_REASONS = {"round_limit", "request_limit", "token_limit", "price_unknown", "cost_limit",
                 "daily_cost_limit", "per_request_cost_limit", "unbounded_request", "price_conflict"}


class ClockSettings(Contract):
    timezone: str = Field(default=DEFAULT_TIMEZONE, min_length=1, max_length=64)

    @field_validator("timezone")
    @classmethod
    def valid_zone(cls, value):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("请使用有效时区") from exc
        return value


class ResearchScope(Contract):
    workspace_id: Key
    research_id: Key
    max_rounds: Count | None = None
    max_requests: Count | None = None
    max_tokens: Count | None = None
    min_minutes: Count | None = None
    monthly_micros: int | None = Field(default=None, ge=0, le=10**15, strict=True)
    daily_micros: int | None = Field(default=None, ge=0, le=10**15, strict=True)
    per_request_micros: int | None = Field(default=None, ge=0, le=10**15, strict=True)


class Autonomy(ClockSettings):
    frequency: Literal["never", "low", "normal", "frequent", "custom"] = "never"
    projects: list[ResearchScope] = Field(default_factory=list, max_length=100)
    min_minutes: Count = 360
    max_rounds: Count = 4
    max_requests: Count = 4
    max_tokens: Count = 32000
    per_request_tokens: int = Field(default=8000, ge=0, le=1000000, strict=True)
    output_tokens: int = Field(default=512, ge=1, le=8192, strict=True)
    monthly_micros: int | None = Field(default=None, ge=0, le=10**15, strict=True)
    daily_micros: int | None = Field(default=None, ge=0, le=10**15, strict=True)
    per_request_micros: int | None = Field(default=None, ge=0, le=10**15, strict=True)
    currency: str = Field(default="USD", pattern=_CURRENCY)
    window_start: str = Field(default="08:00", pattern=CLOCK)
    window_end: str = Field(default="21:00", pattern=CLOCK)
    paused_until: float = Field(default=0, ge=0, le=10**11)
    allow_unpriced: bool = Field(default=False, strict=True)
    include_existing: bool = Field(default=False, strict=True)
    model: str = Field(default="", max_length=300)

    @model_validator(mode="after")
    def valid(self):
        if self.frequency == "custom" and self.min_minutes < 1:
            raise ValueError("自定义间隔至少 1 分钟")
        if len({(p.workspace_id, p.research_id) for p in self.projects}) != len(self.projects):
            raise ValueError("研究范围中存在重复课题")
        return self

    def limits(self, project: ResearchScope | None = None):
        names = ("min_minutes", "max_rounds", "max_requests", "max_tokens")
        limits = dict(zip(names, PRESETS[self.frequency])) if self.frequency in PRESETS else {
            k: getattr(self, k) for k in names}
        if self.frequency != "custom":
            # Presets are ceilings, explicitly chosen tighter limits remain in force.
            for field in names:
                if field in self.model_fields_set:
                    limits[field] = (max if field == "min_minutes" else min)(limits[field], getattr(self, field))
        limits.update({k: getattr(self, k) for k in MONEY_LIMITS})
        if project:
            for key in limits:
                tighter = getattr(project, key)
                if tighter is not None:
                    limits[key] = (tighter if limits[key] is None else
                                   (max if key == "min_minutes" else min)(limits[key], tighter))
        return limits

    def has_cost_limit(self):
        return any(getattr(item, key) is not None for item in (self, *self.projects) for key in MONEY_LIMITS)

    def disabled(self):
        # Retain the ledger's currency and ceilings even when a higher-level
        # switch revokes all model and project grants.
        return Autonomy(timezone=self.timezone, currency=self.currency,
                        **{key: getattr(self, key) for key in MONEY_LIMITS})

    def normalized(self):
        return {**self.model_dump(), **self.limits()}


class Reminder(ClockSettings):
    mode: Literal["silent", "digest", "smart", "involved"] = "silent"
    desktop: bool = Field(default=False, strict=True)
    feishu: bool = Field(default=False, strict=True)
    feishu_revision: str = Field(default="", max_length=200)
    preferred: Literal["desktop", "feishu"] = "desktop"
    daily_digest: bool = Field(default=False, strict=True)
    digest_time: str = Field(default="09:00", pattern=CLOCK)
    quiet_start: str = Field(default="22:00", pattern=CLOCK)
    quiet_end: str = Field(default="08:00", pattern=CLOCK)
    urgent_exception: bool = Field(default=False, strict=True)
    daily_limit: int = Field(default=3, ge=0, le=3, strict=True)
    projects: list[ResearchScope] = Field(default_factory=list, max_length=100)


class SuggestionMode(Contract):
    enabled: bool = Field(default=False, strict=True)


class UpdateSuggestions(Write):
    settings: SuggestionMode


HistorySource = Literal["project", "chat", "knowledge"]


class HistoryChange(Contract):
    workspace_id: Key
    research_id: Key
    sources: list[HistorySource] = Field(default_factory=list, max_length=3)
    model_sources: list[HistorySource] = Field(default_factory=list, max_length=3)
    digest: bool = Field(default=False, strict=True)
    inquiry: bool = Field(default=False, strict=True)
    confirmation: str = Field(default="", max_length=120)

    @model_validator(mode="after")
    def validate_scope(self):
        if not set(self.model_sources) <= set(self.sources):
            raise ValueError("不能向模型提供范围外的历史材料")
        self.sources = sorted(set(self.sources))
        self.model_sources = sorted(set(self.model_sources))
        return self


class UpdateAutonomy(Write):
    action: Literal["preview", "enable", "disable", "pause", "resume", "revoke_history"]
    settings: Autonomy | None = None
    confirm: bool = Field(default=False, strict=True)
    until_tomorrow: bool = Field(default=False, strict=True)
    paused_until: float = Field(default=0, ge=0, le=10**11)
    model_revision: str = Field(default="", max_length=200)
    history_changes: list[HistoryChange] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def history_scope(self):
        changes = self.history_changes
        if len({(v.workspace_id, v.research_id) for v in changes}) != len(changes):
            raise ValueError("请勿重复选择课题")
        if self.action == "revoke_history":
            if not changes or self.settings or any(v.sources or v.digest for v in changes):
                raise ValueError("关闭历史回顾仅需指定课题")
        elif changes and (self.action not in ("preview", "enable") or not self.settings or
                          any(not v.sources for v in changes)):
            raise ValueError("请确认历史回顾的来源")
        return self


class HistoryRecipient(Contract):
    workspace_id: Key
    research_id: Key
    grant_revision: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")


class UpdateReminder(Write):
    history_projects: list[HistoryRecipient] = Field(default_factory=list, max_length=100)
    settings: Reminder
    confirm: bool = Field(default=False, strict=True)


def within(local, start, end):
    now = local.strftime("%H:%M")
    if start == end:
        return True
    return start <= now < end if start < end else now >= start or now < end


def next_check(cfg, now, last=0, project=None):
    limits = cfg.limits(project)
    if (cfg.frequency == "never" or any(limits[k] == 0 for k in MONEY_LIMITS)
            or cfg.per_request_tokens <= cfg.output_tokens
            or not all(limits[k] for k in ("max_requests", "max_rounds", "max_tokens"))):
        return None
    earliest = max(now, cfg.paused_until, last + limits["min_minutes"] * 60 if last else 0)
    local = datetime.fromtimestamp(earliest, ZoneInfo(cfg.timezone))
    if within(local, cfg.window_start, cfg.window_end):
        return earliest
    hour, minute = map(int, cfg.window_start.split(":"))
    start = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if start <= local:
        start += timedelta(days=1)
    candidate = start.timestamp()
    if datetime.fromtimestamp(candidate, local.tzinfo).utcoffset() == local.utcoffset():
        return candidate
    # An offset change may skip the entire window, skip only its start,
    # or repeat an earlier window. On those days walk real minutes in order.
    minute = int(earliest // 60 + 1) * 60
    for stamp in range(minute, minute + 3 * 86400, 60):
        if within(datetime.fromtimestamp(stamp, local.tzinfo), cfg.window_start, cfg.window_end):
            return stamp
    return None


@dataclass(frozen=True)
class Quote:
    tokens: int
    cost_micros: int | None
    currency: str
    price_version: str
    output_bounded: bool = True
    model_revision: str = ""
    kind: str = "model"
    requests: int = 1
    paper_source: str = ""

    def __post_init__(self):
        if self.paper_source:
            from .paper_evidence import SOURCES

            if (self.price_version != "paper-public/1" or self.kind != "catalog"
                    or self.paper_source not in SOURCES):
                raise ValueError("未知的文献来源")
        if type(self.requests) is not int or self.requests not in (1, 2) or (
            self.requests > 1 and (self.kind != "catalog" or self.price_version != "paper-public/1")
        ):
            raise ValueError("请求次数上限无效")
        if type(self.tokens) is not int or not 0 <= self.tokens <= 10**9 or (
                self.cost_micros is not None and
                (type(self.cost_micros) is not int or not 0 <= self.cost_micros <= 10**15)):
            raise ValueError("无效的预留上限")

    def encoded(self):
        fields = asdict(self)
        if self.requests == 1:
            fields.pop("requests")  # Preserve reservations written by the previous service.
        if not self.paper_source:
            fields.pop("paper_source")
        return canonical_json(fields)


def _requests(row):
    # Only a bounded public lookup can have a second network operation.
    if row["material"].startswith("paper:"):
        quote = json.loads(row["quote"])
        return quote.get("actual_requests", quote.get("requests", 1))
    return 1


class Blocked(Conflict):
    """Public, non-sensitive reason for skipping a background operation."""


_DDL = """
CREATE TABLE IF NOT EXISTS research_preferences (
 tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, kind TEXT NOT NULL, revision INTEGER NOT NULL,
 config TEXT NOT NULL, preview TEXT NOT NULL, grants TEXT NOT NULL, updated REAL NOT NULL,
 PRIMARY KEY(tenant_id,user_id,kind));
CREATE TABLE IF NOT EXISTS research_settings_ops (
 tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, operation_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
 revision INTEGER NOT NULL, PRIMARY KEY(tenant_id,user_id,operation_id));
CREATE TABLE IF NOT EXISTS research_usage (
 tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, request_id TEXT NOT NULL,
 workspace_id TEXT NOT NULL, research_id TEXT NOT NULL, round_id TEXT NOT NULL, material TEXT NOT NULL,
 revision INTEGER NOT NULL, quote TEXT NOT NULL, reserved_tokens INTEGER NOT NULL,
 reserved_micros INTEGER, currency TEXT NOT NULL, state TEXT NOT NULL, created REAL NOT NULL,
 day_end REAL NOT NULL, month_end REAL NOT NULL, tokens INTEGER, micros INTEGER, receipt TEXT,
 updated REAL NOT NULL, reason TEXT NOT NULL DEFAULT '',
 PRIMARY KEY(tenant_id,user_id,request_id));
CREATE INDEX IF NOT EXISTS research_usage_latest
 ON research_usage(tenant_id,user_id,workspace_id,research_id,created DESC) WHERE state<>'void';
CREATE INDEX IF NOT EXISTS research_usage_period ON research_usage(tenant_id,user_id,month_end,day_end);
CREATE INDEX IF NOT EXISTS research_usage_material ON research_usage(tenant_id,user_id,workspace_id,research_id,material);
CREATE TABLE IF NOT EXISTS research_deliveries (
 tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, delivery_id TEXT NOT NULL, workspace_id TEXT NOT NULL,
 research_id TEXT NOT NULL, notice_id TEXT NOT NULL, version INTEGER NOT NULL, purpose TEXT NOT NULL,
 channel TEXT NOT NULL, revision INTEGER NOT NULL, binding TEXT NOT NULL, state TEXT NOT NULL,
 day TEXT NOT NULL, urgent INTEGER NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
 receipt TEXT NOT NULL DEFAULT '', refs TEXT NOT NULL, PRIMARY KEY(tenant_id,user_id,delivery_id));
CREATE INDEX IF NOT EXISTS research_delivery_window ON research_deliveries(tenant_id,user_id,day,channel,state);
CREATE TABLE IF NOT EXISTS research_presence (
 tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, client TEXT NOT NULL, busy INTEGER NOT NULL,
 viewing TEXT NOT NULL, expires REAL NOT NULL, PRIMARY KEY(tenant_id,user_id,client));
CREATE TABLE IF NOT EXISTS research_limit_hits (
 tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, workspace_id TEXT NOT NULL, research_id TEXT NOT NULL,
 reason TEXT NOT NULL, tokens INTEGER NOT NULL, micros INTEGER, created REAL NOT NULL,
 PRIMARY KEY(tenant_id,user_id,workspace_id,research_id));
CREATE TABLE IF NOT EXISTS research_retired (
 tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, workspace_id TEXT NOT NULL, research_id TEXT NOT NULL,
 PRIMARY KEY(tenant_id,user_id,workspace_id,research_id));
"""


def _boundaries(now, zone):
    local = datetime.fromtimestamp(now, ZoneInfo(zone))
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return (midnight + timedelta(days=1)).timestamp(), (midnight.replace(day=28) + timedelta(days=4)).replace(day=1).timestamp()


def register_work(db, scope, kind):
    """A durable wake-up locator. It does not confer any execution or read permission."""
    db.execute("""CREATE TABLE IF NOT EXISTS research_wakeups (
        tenant_id TEXT NOT NULL,user_id TEXT NOT NULL,workspace_id TEXT NOT NULL,
        research_id TEXT NOT NULL,kind TEXT NOT NULL,
        PRIMARY KEY(tenant_id,user_id,workspace_id,research_id,kind))""")
    db.execute("INSERT OR IGNORE INTO research_wakeups VALUES(?,?,?,?,?)", (*scope, kind))



class ControlStore:
    """One lock domain per site, not per project, browser, worker or research store."""
    def __init__(self, root, tenant_id, user_id):
        self.root = require_root(root)
        self.path = self.root / ".tcode" / "research-control.sqlite3"
        self.owner = (tenant_id, user_id)
        if not all(self.owner):
            raise PermissionError("缺少账号")

    @contextmanager
    def db(self, *, write=False, snapshot=True):
        if any(Path(str(self.path) + suffix).is_symlink() for suffix in ("-journal", "-wal", "-shm")):
            raise PermissionError("工作区存储不可用")
        if self.path.is_symlink() or self.path.parent.is_symlink() or (
                self.path.exists() and self.path.stat().st_nlink != 1):
            raise PermissionError("工作区存储不可用")
        if not write and not self.path.exists():
            yield None
            return
        if write:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = str(self.path) if write else self.path.as_uri() + "?mode=ro"
        conn = connect(path, uri=not write, isolation_level=None, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            if write and not conn.execute("SELECT 1 FROM sqlite_master WHERE name='research_usage_latest'").fetchone():
                conn.executescript("BEGIN IMMEDIATE;" + _DDL + "COMMIT;")
                self.path.chmod(0o600)
            # A read-only data_version observer must see new commits between
            # successive rows. All ordinary reads and all writes keep a snapshot.
            if write or snapshot:
                conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn
            conn.commit()
            if write:
                wake.committed(conn, root=self.root)
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _prefs(self, db, kind="autonomy"):
        model = {"autonomy": Autonomy, "reminder": Reminder, "suggestions": SuggestionMode}[kind]
        row = db and db.execute(f"SELECT * FROM research_preferences WHERE {ACCOUNT} AND kind=?",
                                (*self.owner, kind)).fetchone()
        if not row:
            return model(), 0, {}, {}
        return model.model_validate_json(row["config"]), row["revision"], json.loads(row["preview"]), json.loads(row["grants"])

    def preferences(self, kind="autonomy"):
        with self.db() as db:
            return self._prefs(db, kind)

    def history_replay(self, cmd):
        with self.db() as db:
            row = db and db.execute(f"SELECT * FROM research_settings_ops WHERE {ACCOUNT} AND operation_id=?",
                                    (*self.owner, cmd.operation_id)).fetchone()
            if row and row["fingerprint"] != digest(["autonomy", cmd.model_dump(exclude_unset=True)]):
                raise Conflict("设置操作号已使用")
            return bool(row)

    def change(self, cmd: UpdateAutonomy | UpdateReminder | UpdateSuggestions, *, grants=None, now=None):
        now = time.time() if now is None else now
        kind = {UpdateAutonomy: "autonomy", UpdateReminder: "reminder", UpdateSuggestions: "suggestions"}[type(cmd)]
        fingerprint = digest([kind, cmd.model_dump(exclude_unset=True)])
        with self.db(write=True) as db:
            replay = db.execute(f"SELECT * FROM research_settings_ops WHERE {ACCOUNT} AND operation_id=?",
                                (*self.owner, cmd.operation_id)).fetchone()
            if replay:
                if replay["fingerprint"] != fingerprint:
                    raise Conflict("设置操作号已使用")
                return replay["revision"]
            current, revision, preview, saved = self._prefs(db, kind)
            old_grants = saved
            previous_config = current
            require_version(revision, cmd.expected_revision)
            changed = True
            if kind == "suggestions":
                current = cmd.settings
            elif kind == "reminder":
                current = cmd.settings
                if (current.desktop or current.feishu) and (not cmd.confirm or not current.projects or not grants):
                    raise PermissionError("请明确确认科研推送渠道与范围")
                if cmd.history_projects:
                    from .history_access import check_recipients
                    check_recipients(cmd, grants, self._prefs(db)[3])
                saved = grants or {}
            elif cmd.action == "preview":
                if not cmd.settings:
                    raise ValueError("缺少预览设置")
                preview, changed = cmd.settings.normalized(), False
            elif cmd.action == "enable":
                if not (cmd.confirm and cmd.settings and cmd.settings.frequency != "never"
                        and cmd.settings.projects and cmd.settings.model and grants and cmd.model_revision):
                    raise PermissionError("请先选择课题、模型并确认实际启用")
                current = Autonomy.model_validate(cmd.settings.normalized())
                saved = {**grants, "model_revision": cmd.model_revision}
                preview = current.normalized()
                last_currency = db.execute(f"SELECT currency FROM research_usage WHERE {ACCOUNT} "
                                           "AND (month_end>? OR day_end>?) AND state<>'void' LIMIT 1",
                                           (*self.owner, now, now)).fetchone()
                if last_currency and last_currency[0] != current.currency:
                    raise Conflict("当前用量周期已有其他币种记录，不可直接合并")
            elif cmd.action == "revoke_history":
                saved = dict(saved)
                for change in cmd.history_changes:
                    key = digest([change.workspace_id, change.research_id])
                    if key not in saved:
                        raise LookupError("课题不可用")
                    saved[key] = {k: v for k, v in saved[key].items() if k != "history"}
                    db.execute(f"UPDATE research_usage SET state='void',reason='revoked',updated=? WHERE {ACCOUNT} "
                               "AND workspace_id=? AND research_id=? AND state='reserved' AND material LIKE 'history:%'",
                               (now, *self.owner, change.workspace_id, change.research_id))
                db.execute(f"UPDATE research_usage SET revision=? WHERE {ACCOUNT} AND state='reserved'",
                           (revision+1, *self.owner))
            elif cmd.action == "disable":
                current = current.disabled()
                saved = {}
            elif cmd.action == "pause":
                end = _boundaries(now, current.timezone)[0] if cmd.until_tomorrow else cmd.paused_until
                if end <= now:
                    raise ValueError("请提供新的恢复时间")
                current = current.model_copy(update={"paused_until": end})
            elif cmd.action == "resume":
                if not cmd.confirm or current.frequency == "never":
                    raise PermissionError("恢复需要确认，已停用时请重新启用")
                current = current.model_copy(update={"paused_until": 0})
            if kind == "autonomy" and cmd.action in ("enable", "pause", "resume"):
                # A preview and another project's revocation change the editor's
                # version, but never change this project's consent. Keep the
                # last effective boundary without rewriting submitted receipts.
                saved = dict(saved)
                for project in current.projects:
                    key = digest([project.workspace_id, project.research_id])
                    entry = saved.get(key, {})
                    if history := entry.get("history"):
                        saved[key] = {**entry, "history": {**history, "active_from": revision + 1}}
            if (changed and kind in ("suggestions", "autonomy") and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='research_wakeups'").fetchone()):
                if kind == "suggestions" and not current.enabled:
                    db.execute(f"DELETE FROM research_wakeups WHERE {ACCOUNT} AND kind='discovery'", self.owner)
                if kind == "autonomy" and cmd.action in ("enable", "disable"):
                    scopes = db.execute(f"SELECT workspace_id,research_id FROM research_wakeups WHERE {ACCOUNT} "
                                        "AND kind='discovery'", self.owner).fetchall()
                    for ws, pid in scopes:
                        key = digest([ws, pid])
                        cycle = saved.get(key, {}).get("cycle")
                        if not cycle or cycle != old_grants.get(key, {}).get("cycle"):
                            db.execute(f"DELETE FROM research_wakeups WHERE {ACCOUNT} AND kind='discovery' "
                                       "AND workspace_id=? AND research_id=?", (*self.owner, ws, pid))
            if changed and grants and kind != "suggestions":
                # Only a fresh, user-confirmed grant for an active project can
                # re-subscribe after an archive. Its cursor excludes old cards.
                for project in current.projects:
                    key = digest([project.workspace_id, project.research_id])
                    if key in grants:
                        db.execute(f"DELETE FROM research_retired WHERE {ACCOUNT} AND workspace_id=? AND research_id=?",
                                   (*self.owner, project.workspace_id, project.research_id))
            data = current.normalized() if kind == "autonomy" else current.model_dump()
            if changed:
                if kind == "suggestions" and not current.enabled:
                    # Never revive an old paid or external grant when suggestions are turned back on.
                    previous, _, _, old_grants = self._prefs(db)
                    previous_config = previous
                    for name, default in (("autonomy", previous.disabled()), ("reminder", Reminder())):
                        db.execute(f"UPDATE research_preferences SET revision=revision+1,config=?,grants='{{}}' "
                                   f"WHERE {ACCOUNT} AND kind=?", (canonical_json(default.model_dump()), *self.owner, name))
                if kind == "autonomy" or (kind == "suggestions" and not current.enabled):
                    for project in previous_config.projects:
                        key = digest([project.workspace_id,project.research_id])
                        authority = old_grants.get(key,{})
                        former = authority.get("history")
                        kept = saved.get(key,{}).get("history") if kind=="autonomy" else None
                        if former and (not kept or former["generation"]!=kept["generation"]):
                            register_work(db,(*self.owner,project.workspace_id,project.research_id),
                                          "clear_history:"+former["generation"]+":"+authority["location"])
                if (kind == "autonomy" and cmd.action != "revoke_history") or (kind == "suggestions" and not current.enabled):
                    db.execute(f"DELETE FROM research_limit_hits WHERE {ACCOUNT}", self.owner)
                    db.execute(f"UPDATE research_usage SET state='void',reason='settings_changed',updated=? "
                               f"WHERE {ACCOUNT} AND state='reserved'", (now, *self.owner))
                if kind == "reminder" or (kind == "suggestions" and not current.enabled):
                    db.execute(f"UPDATE research_deliveries SET state='cancelled',updated=? "
                               f"WHERE {ACCOUNT} AND state='queued'", (now, *self.owner))
            else:
                # A saved preview has no effect on already-authorized requests.
                db.execute(f"UPDATE research_usage SET revision=? WHERE {ACCOUNT} AND state='reserved'",
                           (revision+1, *self.owner))
            db.execute("INSERT OR REPLACE INTO research_preferences VALUES(?,?,?,?,?,?,?,?)",
                       (*self.owner, kind, revision+1, canonical_json(data),
                        canonical_json(preview), canonical_json(saved), now))
            db.execute("INSERT INTO research_settings_ops VALUES(?,?,?,?,?)",
                       (*self.owner, cmd.operation_id, fingerprint, revision+1))
            if changed:
                wake.stage(db, "settings", self.owner, f"{kind}:{revision+1}")
            return revision + 1

    def last_request(self, db, scope, *, exclude=""):
        # The minimum interval can outlive both the daily and monthly ledger.
        # A void reservation never starts it. Do not charge last month's usage again.
        row = db.execute(f"SELECT created FROM research_usage WHERE {ACCOUNT} AND workspace_id=? AND research_id=? "
                         "AND state<>'void' AND request_id<>? ORDER BY created DESC LIMIT 1",
                         (*self.owner, *scope, exclude)).fetchone()
        return row[0] if row else 0

    def _rows(self, db, now, scope=None):
        if not db:
            return []
        clause = " AND workspace_id=? AND research_id=?" if scope else ""
        return db.execute(f"SELECT * FROM research_usage WHERE {ACCOUNT} AND state<>'void' "
                          "AND (month_end>? OR day_end>? OR state IN ('unknown','submitted','reserved') OR created>?)"
                          + clause + " ORDER BY created DESC", (*self.owner, now, now, now-86400, *(scope or ()))).fetchall()

    @staticmethod
    def _totals(rows, now, limits):
        today = [row for row in rows if row["day_end"] > now]
        month = [r for r in rows if r["month_end"] > now]
        def amounts(period, cap):
            held = [r["reserved_micros"] for r in period if r["state"] in ACTIVE_STATES]
            billed = [r["micros"] for r in period if r["state"] == "settled"]
            missing = held.count(None) + billed.count(None)
            spent = None if None in billed else sum(billed)
            reserved = None if None in held else sum(held)
            available = None if cap is None or missing else max(0, cap-spent-reserved)
            return dict(spent_micros=spent, reserved_micros=reserved, available_micros=available, unknown_costs=missing)
        monthly = amounts(month, limits["monthly_micros"])
        daily = amounts(today, limits["daily_micros"])
        tokens = sum(r["tokens"] for r in today if r["state"] == "settled")
        committed = sum(r["reserved_tokens"] for r in today if r["state"] in ACTIVE_STATES)
        result = dict(rounds=len({r["round_id"] for r in today}), requests=sum(map(_requests, today)),
                      tokens=tokens, reserved_tokens=committed,
                      **monthly, **{"daily_"+k: v for k, v in daily.items()},
                      in_flight=sum(r["state"] in ACTIVE_STATES for r in rows),
                      price_conflict=any(r["reason"] == "overrun" for r in rows),
                      unknown_requests=sum(r["state"] == "unknown" for r in rows))
        ratios = [(value / limits[k] if limits[k] else 1.0) for k, value in (
            ("max_tokens", tokens+committed), ("max_rounds", result["rounds"]), ("max_requests", result["requests"]))]
        for period, cap in ((monthly, limits["monthly_micros"]), (daily, limits["daily_micros"])):
            if cap is not None:
                ratios.append(1.0 if not cap or period["unknown_costs"] else 1.0-period["available_micros"]/cap)
        if limits["per_request_micros"] == 0:
            ratios.append(1.0)
        result["warning"] = "exhausted" if max(ratios) >= 1 else "near_limit" if max(ratios) >= .8 else ""
        return result

    @staticmethod
    def _reset_time(rows, now, limits, usage):
        # Daily volume and monthly charges reset independently, in the zone
        # recorded when the first reservation opened the period.
        earliest = now
        if (usage["requests"] >= limits["max_requests"] or usage["rounds"] >= limits["max_rounds"]
                or usage["tokens"] + usage["reserved_tokens"] >= limits["max_tokens"]
                or (limits["daily_micros"] is not None and not usage["daily_available_micros"])):
            earliest = max([earliest, *(row["day_end"] for row in rows)])
        if limits["monthly_micros"] is not None and not usage["available_micros"]:
            earliest = max([earliest, *(row["month_end"] for row in rows)])
        return earliest

    @staticmethod
    def _remaining(limits, usage):
        return dict(rounds=max(0, limits["max_rounds"]-usage["rounds"]),
                    requests=max(0, limits["max_requests"]-usage["requests"]),
                    tokens=max(0, limits["max_tokens"]-usage["tokens"]-usage["reserved_tokens"]))

    def view(self, *, now=None):
        now = time.time() if now is None else now
        with self.db() as db:
            cfg, rev, preview, _ = self._prefs(db)
            limits = cfg.limits()
            rows = self._rows(db, now)
            totals = self._totals(rows, now, limits)
            items = [{k: r[k] for k in ("request_id", "research_id", "workspace_id", "round_id", "created", "state",
                                        "tokens", "reserved_tokens", "reserved_micros", "micros", "currency", "reason")}
                     for r in rows[:50]]
            checks, statuses, hits = {}, [], {}
            if db and cfg.projects and db.execute("SELECT 1 FROM sqlite_master WHERE name='research_limit_hits'").fetchone():
                for row in db.execute(f"SELECT * FROM research_limit_hits WHERE {ACCOUNT}", self.owner):
                    hits[row["workspace_id"], row["research_id"]] = {k: row[k] for k in ("reason", "tokens", "micros", "created")}
            shared = self._remaining(limits, totals)
            reset = self._reset_time(rows, now, limits, totals)
            for p in cfg.projects:
                matching = [r for r in rows if (r["workspace_id"], r["research_id"]) == (p.workspace_id, p.research_id)]
                last = self.last_request(db, (p.workspace_id, p.research_id))
                own = cfg.limits(p)
                local = self._totals(matching, now, own)
                local_reset = self._reset_time(matching, now, own, local)
                check = None if totals["price_conflict"] else next_check(cfg, max(reset, local_reset), last, p)
                checks[p.research_id] = check  # backwards compatibility for locally unique project IDs
                left = self._remaining(own, local)
                statuses.append(dict(workspace_id=p.workspace_id, research_id=p.research_id,
                                     remaining={key: min(shared[key], left[key]) for key in left},
                                     next_check=check, last_limit=hits.get((p.workspace_id, p.research_id))))
            return dict(settings=cfg.normalized(), revision=rev, preview=preview or cfg.normalized(),
                        effective=limits, usage=totals, entries=items, next_check=checks, project_usage=statuses,
                        paused=cfg.paused_until > now, enabled=cfg.frequency != "never", server_time=now,
                        manual_tasks="手动任务、聊天、Goal 与旧续跑单独计量")

    @staticmethod
    def _admit(cfg, project, quote, now, rows, limits, round_id, *, last=0):
        usage = ControlStore._totals(rows, now, limits)
        if usage["price_conflict"]:
            raise Blocked("price_conflict")
        new_round = not any(r["round_id"] == round_id and r["day_end"] > now for r in rows)
        if usage["requests"] + quote.requests > limits["max_requests"]:
            raise Blocked("request_limit")
        if usage["rounds"] + int(new_round) > limits["max_rounds"]:
            raise Blocked("round_limit")
        if quote.tokens + usage["tokens"] + usage["reserved_tokens"] > limits["max_tokens"]:
            raise Blocked("token_limit")
        if any(limits[k] is not None for k in MONEY_LIMITS):
            if quote.cost_micros is None or not quote.price_version:
                raise Blocked("price_unknown")
            single = limits["per_request_micros"]
            if single is not None and (not single or quote.cost_micros > single):
                raise Blocked("per_request_cost_limit")
            for key, prefix, reason in (("daily_micros", "daily_", "daily_cost_limit"),
                                        ("monthly_micros", "", "cost_limit")):
                if limits[key] is None:
                    continue
                if usage[prefix+"unknown_costs"]:
                    raise Blocked("price_unknown")
                if not usage[prefix+"available_micros"] or quote.cost_micros > usage[prefix+"available_micros"]:
                    raise Blocked(reason)
        if rows and now < rows[0]["created"]:
            raise Blocked("clock_changed")
        if last and new_round and now < last + limits["min_minutes"] * 60:
            raise Blocked("cooldown")

    def _check(self, db, scope, cfg, grants, now, quote):
        if cfg.frequency == "never" or cfg.paused_until > now or not grants:
            raise Blocked("paused")
        if db.execute(f"SELECT 1 FROM research_retired WHERE {ACCOUNT} AND workspace_id=? AND research_id=?",
                      (*self.owner, *scope)).fetchone():
            raise Blocked("retired")
        project = next((p for p in cfg.projects if (p.workspace_id, p.research_id) == scope), None)
        if not project:
            raise Blocked("project_not_allowed")
        if not within(datetime.fromtimestamp(now, ZoneInfo(cfg.timezone)), cfg.window_start, cfg.window_end):
            raise Blocked("outside_window")
        catalog = (quote.kind == "catalog" and quote.tokens == 0 and quote.cost_micros == 0
                   and quote.price_version in ("arxiv-atom/1", "paper-public/1"))
        if not quote.output_bounded or (quote.tokens <= 0 and not catalog) or quote.tokens > cfg.per_request_tokens:
            raise Blocked("unbounded_request")
        if quote.currency != cfg.currency:
            raise Blocked("currency_mismatch")
        if quote.cost_micros is None and not cfg.allow_unpriced:
            raise Blocked("price_unknown")
        if quote.model_revision != grants.get("model_revision"):
            raise Blocked("model_changed")
        # Respect provider backoff across rounds, workspace switches and restarts.
        # Both reserve and begin run this under the shared account write lock.
        if quote.paper_source and db.execute(
                f"SELECT 1 FROM research_usage WHERE {ACCOUNT} AND material LIKE 'paper:%' "
                "AND state='settled' AND json_extract(quote,'$.retry_at')>? "
                "AND json_extract(quote,'$.paper_source')=? LIMIT 1",
                (*self.owner, now, quote.paper_source)).fetchone():
            raise Blocked("paper_retry")
        return project

    def record_limit(self, scope, revision, reason, quote, now):
        # An admission failure isn't a billable request. Retain just the most
        # recent distinct reason and quote, without storing any source text.
        if reason not in LIMIT_REASONS:
            return
        with self.db(write=True) as db:
            cfg, current, _, _ = self._prefs(db)
            if revision != current or not any((p.workspace_id, p.research_id) == scope for p in cfg.projects):
                return
            db.execute("""INSERT INTO research_limit_hits VALUES(?,?,?,?,?,?,?,?)
                          ON CONFLICT(tenant_id,user_id,workspace_id,research_id) DO UPDATE SET
                          reason=excluded.reason, tokens=excluded.tokens, micros=excluded.micros, created=excluded.created
                          WHERE excluded.reason<>reason OR excluded.tokens<>tokens OR excluded.micros IS NOT micros""",
                       (*self.owner, *scope, reason, quote.tokens, quote.cost_micros, now))

    def reserve(self, scope, *, request_id, round_id, material, quote: Quote, revision, now=None):
        now = time.time() if now is None else now
        if not material or not request_id or not round_id:
            raise Blocked("no_change")
        with self.db(write=True) as db:
            cfg, version, _, grants = self._prefs(db)
            require_version(version, revision)
            project = self._check(db, scope, cfg, grants, now, quote)
            if material.startswith("paper:") != (quote.kind == "catalog" and quote.price_version == "paper-public/1"):
                raise Blocked("unbounded_request")
            if material.startswith("history:"):
                history = grants.get(digest(scope), {}).get("history")
                if not history or not history["model_sources"] or history["model_revision"] != quote.model_revision:
                    raise Blocked("revoked")
                if db.execute(f"SELECT 1 FROM research_usage WHERE {ACCOUNT} AND workspace_id=? AND research_id=? "
                              "AND material LIKE 'history:%' AND state<>'void' AND created>? LIMIT 1",
                              (*self.owner, *scope, now-86400)).fetchone():
                    raise Blocked("history_interval")
            existing = db.execute(f"SELECT * FROM research_usage WHERE {ACCOUNT} AND request_id=?",
                                  (*self.owner, request_id)).fetchone()
            if existing and existing["state"] != "void":
                raise Blocked("request_exists")
            if db.execute(f"SELECT 1 FROM research_usage WHERE {ACCOUNT} AND workspace_id=? AND research_id=? "
                          "AND material=? AND state<>'void'", (*self.owner, *scope, material)).fetchone():
                raise Blocked("unchanged")
            rows = self._rows(db, now)
            own = [r for r in rows if (r["workspace_id"], r["research_id"]) == scope]
            if any(r["state"] in ACTIVE_STATES and r["round_id"] == round_id for r in rows):
                raise Blocked("awaiting_receipt")
            if any(r["round_id"] == round_id and (r["workspace_id"], r["research_id"]) != scope for r in rows):
                raise Blocked("round_mismatch")
            self._admit(cfg, project, quote, now, rows, cfg.limits(), round_id)
            self._admit(cfg, project, quote, now, own, cfg.limits(project), round_id,
                        last=self.last_request(db, scope))
            db.execute(f"DELETE FROM research_limit_hits WHERE {ACCOUNT} AND workspace_id=? AND research_id=?",
                       (*self.owner, *scope))
            day, month = _boundaries(now, cfg.timezone)
            # A timezone change never opens a second quota inside an ongoing period.
            day = next((r["day_end"] for r in rows if r["day_end"] > now), day)
            month = next((r["month_end"] for r in rows if r["month_end"] > now), month)
            db.execute("""INSERT OR REPLACE INTO research_usage(
                tenant_id,user_id,request_id,workspace_id,research_id,round_id,material,revision,quote,
                reserved_tokens,reserved_micros,currency,state,created,day_end,month_end,updated)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'reserved',?,?,?,?)""",
                       (*self.owner, request_id, *scope, round_id, material, revision, quote.encoded(),
                        quote.tokens, quote.cost_micros, quote.currency, now, day, month, now))
            wake.stage(db, "ledger", self.owner)
            return request_id

    def begin(self, request_id, *, quote, now=None):
        """Cross the local send boundary exactly once immediately before provider I/O."""
        now = time.time() if now is None else now
        with self.db(write=True) as db:
            cfg, rev, _, grants = self._prefs(db)
            row = db.execute(f"SELECT * FROM research_usage WHERE {ACCOUNT} AND request_id=?",
                             (*self.owner, request_id)).fetchone()
            if not row or row["state"] != "reserved":
                raise Blocked("not_reserved")
            reason = ""
            try:
                scope = row["workspace_id"], row["research_id"]
                project = self._check(db, scope, cfg, grants, now, quote)
                if row["day_end"] <= now or row["month_end"] <= now or not 0 <= now - row["created"] <= 120:
                    raise Blocked("reservation_expired")
                if row["revision"] != rev or row["quote"] != quote.encoded():
                    raise Blocked("price_changed")
                # Recheck the shared and project ledgers without double counting this
                # reservation. A concurrent receipt may have exceeded its quote.
                peers = [r for r in self._rows(db, now) if r["request_id"] != request_id]
                own = [r for r in peers if (r["workspace_id"], r["research_id"]) == scope]
                self._admit(cfg, project, quote, now, peers, cfg.limits(), row["round_id"])
                self._admit(cfg, project, quote, now, own, cfg.limits(project), row["round_id"],
                            last=self.last_request(db, scope, exclude=request_id))
            except Blocked as exc:
                reason = str(exc)
            db.execute(f"UPDATE research_usage SET state=?,updated=?,reason=? WHERE {ACCOUNT} AND request_id=?",
                       ("void" if reason else "submitted", now, reason, *self.owner, request_id))
        if reason:
            raise Blocked(reason)

    def cancel(self, request_id, reason="withdrawn", *, now=None):
        with self.db(write=True) as db:
            db.execute(f"UPDATE research_usage SET state='void',updated=?,reason=? WHERE {ACCOUNT} "
                       "AND request_id=? AND state='reserved'",
                       (time.time() if now is None else now, reason, *self.owner, request_id))

    def reject_go_limit(self, request_id):
        """Only a definitive 429 on a native Go request can release an admitted reservation."""
        with self.db(write=True) as db:
            db.execute(f"UPDATE research_usage SET state='void',updated=?,reason='go_rate_limit' WHERE {ACCOUNT} "
                       "AND request_id=? AND state='submitted' AND json_extract(quote,'$.price_version')='go-balance-v1'",
                       (time.time(), *self.owner, request_id))

    def settle(self, request_id, *, tokens=None, micros=None, external_id="", now=None, requests=None,
               retry_after=0):
        """An ambiguous receipt stays committed. Only a matching original can settle it later."""
        now = time.time() if now is None else now
        for value in (tokens, micros):
            if value is not None and (type(value) is not int or value < 0 or value > 10**16):
                raise ValueError("用量回执无效")
        with self.db(write=True) as db:
            row = db.execute(f"SELECT * FROM research_usage WHERE {ACCOUNT} AND request_id=?",
                             (*self.owner, request_id)).fetchone()
            if not row or row["state"] not in {"submitted", "unknown", "settled"}:
                raise Conflict("找不到已提交请求")
            fields = [request_id, external_id, tokens, micros]
            if requests is not None:
                if (type(requests) is not int or not row["material"].startswith("paper:")
                        or not 1 <= requests <= _requests(row) or (tokens, micros) != (0, 0)):
                    raise Conflict("文献请求回执不符合预留")
                fields.append(requests)
            if type(retry_after) is not int or not 0 <= retry_after <= 10**9:
                raise Conflict("文献重试期限无效")
            if retry_after:
                if requests is None or not json.loads(row["quote"]).get("paper_source"):
                    raise Conflict("不适用文献退避")
                fields.append(retry_after)
            ref = digest(fields)
            if row["state"] == "settled":
                if row["receipt"] != ref:
                    raise Conflict("同号用量回执不一致")
                return "settled"
            good = tokens is not None and (micros is not None or row["reserved_micros"] is None)
            over = ((tokens is not None and tokens > row["reserved_tokens"]) or
                    (micros is not None and row["reserved_micros"] is not None and micros > row["reserved_micros"]))
            status = "settled" if good else "unknown"
            if retry_after:
                db.execute(f"UPDATE research_usage SET quote=json_set(quote,'$.retry_at',?) "
                           f"WHERE {ACCOUNT} AND request_id=?", (now+retry_after, *self.owner, request_id))
            if requests is not None and requests < _requests(row):
                db.execute(f"UPDATE research_usage SET quote=json_set(quote,'$.actual_requests',?) "
                           f"WHERE {ACCOUNT} AND request_id=?", (requests, *self.owner, request_id))
            db.execute(f"UPDATE research_usage SET state=?,updated=?,reason=?,tokens=?,micros=?,receipt=? "
                       f"WHERE {ACCOUNT} AND request_id=?",
                       (status, now, "overrun" if over else "" if good else "receipt_unknown",
                        tokens, micros, ref, *self.owner, request_id))
            wake.stage(db, "ledger", self.owner)
            return status

    def recover(self, now):
        with self.db(write=True) as db:
            db.execute(f"UPDATE research_usage SET state='void',reason='expired' WHERE {ACCOUNT} "
                       "AND state='reserved' AND created<?", (*self.owner, now-120))
            # A public metadata read has a fixed zero price. Count a crashed attempt once, even
            # when the HTTP response is unknown. Never infer a price for a model request.
            for row in db.execute(f"SELECT request_id,quote FROM research_usage WHERE {ACCOUNT} "
                                  "AND state='submitted' AND updated<? AND reserved_tokens=0 AND reserved_micros=0",
                                  (*self.owner,now-180)).fetchall():
                quote = json.loads(row["quote"])
                if quote.get("kind")=="catalog" and quote.get("price_version")=="arxiv-atom/1":
                    ref = digest([row["request_id"],"",0,0])
                    db.execute(f"UPDATE research_usage SET state='settled',tokens=0,micros=0,receipt=?,updated=?,"
                               f"reason='source_interrupted' WHERE {ACCOUNT} AND request_id=?",
                               (ref,now,*self.owner,row["request_id"]))
            db.execute(f"UPDATE research_usage SET state='unknown',reason='receipt_unknown' WHERE {ACCOUNT} "
                       "AND state='submitted' AND updated<?", (*self.owner, now-180))
            db.execute(f"DELETE FROM research_presence WHERE {ACCOUNT} AND expires<=?", (*self.owner, now))
            db.execute(f"UPDATE research_deliveries SET state='cancelled',updated=? WHERE {ACCOUNT} "
                       "AND state='queued' AND created<?", (now, *self.owner, now-120))
            db.execute(f"UPDATE research_deliveries SET state='unknown' WHERE {ACCOUNT} "
                       "AND state='sending' AND updated<?", (*self.owner, now-180))

    def retire(self, workspace_id, research_id, *, expected_location=None):
        if not self.path.is_file():
            return
        with self.db(write=True) as db:
            key = (*self.owner, workspace_id, research_id)
            if expected_location:
                binding = digest([workspace_id, research_id])
                locations = {self._prefs(db, kind)[3].get(binding, {}).get("location")
                             for kind in ("autonomy", "reminder")}
                if locations - {None} != {expected_location}:
                    # A newer, explicit subscription won the race.
                    return
            db.execute("INSERT OR IGNORE INTO research_retired VALUES(?,?,?,?)", key)
            wake.stage(db, "settings", self.owner)
            where = ACCOUNT + " AND workspace_id=? AND research_id=?"
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='research_wakeups'").fetchone():
                db.execute(f"DELETE FROM research_wakeups WHERE {where}", key)
            db.execute(f"DELETE FROM research_limit_hits WHERE {where}", key)
            db.execute(f"UPDATE research_usage SET state='void',reason='retired' WHERE {where} AND state='reserved'", key)
            db.execute(f"UPDATE research_deliveries SET state='cancelled' WHERE {where} AND state='queued'", key)
            for kind in ("autonomy", "reminder"):
                cfg, revision, preview, grants = self._prefs(db, kind)
                keep = [p for p in cfg.projects if (p.workspace_id, p.research_id) != key[2:]]
                in_preview = any((p["workspace_id"], p["research_id"]) == key[2:]
                                 for p in preview.get("projects", []))
                if len(keep) == len(cfg.projects) and not in_preview:
                    continue
                if kind == "reminder":
                    db.execute(f"UPDATE research_deliveries SET state='cancelled' WHERE {ACCOUNT} "
                               "AND state='queued' AND purpose='digest'", self.owner)
                cfg.projects = keep
                if preview:
                    preview["projects"] = [p for p in preview["projects"] if
                                           (p["workspace_id"], p["research_id"]) != key[2:]]
                grants.pop(research_id, None)
                grants.pop(digest([workspace_id, research_id]), None)
                if not keep:
                    if kind == "autonomy":
                        cfg.frequency = "never"
                    else:
                        cfg.desktop = cfg.feishu = False
                    # A non-authorizing reason lets the UI explain a replacement
                    # after restart, even though the active project list is empty.
                    grants = {"disabled_reason": "workspace_changed"} if expected_location else {}
                db.execute(f"UPDATE research_preferences SET config=?,preview=?,grants=?,revision=revision+1 "
                           f"WHERE {ACCOUNT} AND kind=?",
                           (canonical_json(cfg.model_dump()), canonical_json(preview),
                            canonical_json(grants), *self.owner, kind))


def retire_projects(tenant_id, user_id, workspace_id, workdir, research_id=""):
    """Revoke pending grants. Retain only accounting and immutable delivery receipts."""
    from ..server.state import ServerState
    from ..server.workdirs import resolve_user_workdir_path
    root = ServerState.get_workdir()
    if not (Path(root) / ".tcode" / "research-control.sqlite3").is_file():
        return
    if workdir and Path(workdir).resolve() != resolve_user_workdir_path(
            root, workspace_id, tenant_id=tenant_id, user_id=user_id):
        return
    control = ControlStore(root, tenant_id, user_id)
    if research_id:
        control.retire(workspace_id, research_id)
        return
    with control.db(write=True) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='research_wakeups'").fetchone():
            db.execute(f"DELETE FROM research_wakeups WHERE {ACCOUNT} AND workspace_id=?", (*control.owner, workspace_id))
    for kind in ("autonomy", "reminder"):
        cfg, _, preview, _ = control.preferences(kind)
        for p in [*cfg.model_dump()["projects"], *preview.get("projects", [])]:
            if p["workspace_id"] == workspace_id:
                control.retire(workspace_id, p["research_id"])
