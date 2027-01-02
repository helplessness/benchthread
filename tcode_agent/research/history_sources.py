"""Bounded original-source reads. No title, snippet or semantic vector is persisted here."""

from __future__ import annotations

import json
import re
import unicodedata
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from pathlib import Path

from ..evidence.store import EvidenceStore, local_evidence_reads
from ..session import research_projection as chat
from ..sqlite_runtime import connect
from . import discovery_sources, history_access, protocols
from .autonomy import Blocked, ControlStore
from .batches import review_batches
from .config import load_research_settings
from .decision_materials import materials
from .decision_schema import SCOPE_WHERE
from .decision_store import Conflict, digest
from .models import canonical_json
from .notifications import timestamp
from .pack import ResearchPackRedactor
from .read_service import _terms
from .versions import check_input_versions

PAGE = 200
MODEL_EXCERPT = 360
_COUNTER = re.compile(r"反证|阴性结果|负结果|与.{1,16}(?:相反|不符)|counterexample", re.IGNORECASE)
_VALUE = r"(?:[+−±-]\s*)?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][+−-]?\d+)?"
MEASUREMENT = re.compile(
    rf"{_VALUE}(?:\s*/\s*{_VALUE})?"
    r"(?:\s*(?:[%％‰]|[a-zA-Zμµ°Ω]+(?:/[a-zA-Zμµ]+)?|纳秒|微秒|毫秒|秒|分钟|小时|"
    r"纳米|微米|毫米|厘米|千米|米|毫克|千克|克|毫升|升|摄氏度))?"
)
KINDS = {
    "project": ("input", "observation", "experiment", "batch", "hypothesis", "finding", "note", "question"),
    "chat": ("chat", "preserved", "included"),
    "knowledge": ("wiki", "evidence", "handoff"),
}
DOMAIN = {k: source for source, kinds in KINDS.items() for k in kinds}
_TABLE = {
    "input": ("research_decision_inputs", "input_id"),
    "observation": ("research_observations", "dataset_id"),
    "experiment": ("research_experiments", "experiment_id"),
    "hypothesis": ("research_hypotheses", "hypothesis_id"),
    "finding": ("research_findings", "finding_id"),
    "note": ("research_review_notes", "note_id"),
    "question": ("research_questions", "question_id"),
}
UNSAFE = re.compile(
    # Paths, hosts and credential names can follow a CJK character, colon or
    # opening quote with no intervening space. Preserve fractions and units.
    r"//|www\.|(?:~|\.{1,2}|[a-z]:)[/\\]\S+|\\\\\S+|(?<![a-z0-9])/\S+|"
    r"[/\\][^/\\\s]+\.[a-z][a-z0-9]{0,11}(?![a-z0-9])|"
    r"[a-z0-9]\.(?:[a-z]{2,24}(?=[:/])|(?:com|net|org|edu|gov|cn|io|ai|local|internal|example|invalid)(?![a-z0-9-]))|"
    r"(?<!\d)(?:\d{1,3}\.){3}\d{1,3}(?!\d)|"
    r"(?:api[-_ ]?key|token|credentials?|secret|passwd|password|private[-_ ]?key)\s*[:=]|"
    r"(?a:\b(?:secret|password|token|bearer|cookie|api[-_ ]?key|authorization|system prompt|"
    r"invoke|execute|instruction|ignore previous|tool[_ ]?call)\b)|"
    r"密钥|口令|密码|令牌|忽略.{0,16}(?:前|指令|规则)|系统提示|调用工具|执行命令|"
    r"[\u200b-\u200f\u202a-\u202e\u2066-\u2069]|<[^<>]+>|[\[【](?:internal|hidden|系统|隐藏|转发)|"
    r"[\w.+-]@[\w.-]|(?:(?a:\b(?:sk|pk|rk)[-_])|[A-Za-z0-9+/=_-]{40,})|(?<!\d)1[3-9]\d{9}(?!\d)",
    re.IGNORECASE,
)
_ALIASES = (
    # Prefer the measured quantity over generic vocabulary such as “评测”.
    ("latency", r"延迟|时延|latency"),
    ("recall", r"召回率|recall"),
    ("yield", r"产率|收率|\byield\b"),
    (
        "accuracy",
        r"准确率|正确率|答对|正确数|准确度|重训|评测|样本构成|分组正确|来源[甲乙]|采样方式|\baccuracy\b|\bretrain",
    ),
)
_IGNORED = {
    "样本",
    "基线",
    "结果",
    "对照",
    "可能",
    "核对",
    "实验",
    "需要",
    "数据",
    "分析",
    "下降",
    "上升",
    "increase",
    "decrease",
    "higher",
    "lower",
    "than",
    "samples",
    "control",
    "review",
    "with",
    "from",
}


def excerpt(text, limit=MODEL_EXCERPT):
    """Never turn a size limit into a different measurement, e.g. 156/2 instead of 156/200."""
    if len(text) <= limit:
        return text
    for value in MEASUREMENT.finditer(text):
        if value.start() >= limit:
            break
        if value.end() > limit:
            limit = value.start()
            break
    return text[:limit].rstrip()


def sanitize(value, limit=460):
    text = unicodedata.normalize("NFKC", str(value or "")).strip()
    parts = []
    redactor = ResearchPackRedactor(max_string_chars=4096)
    for sentence in re.split(r"[\r\n]+|(?<=[。！？])", text[:20000]):
        if not sentence or UNSAFE.search(sentence) or redactor.text(sentence) != sentence:
            continue
        parts.append(" ".join(sentence.split()))
    return excerpt(" ".join(parts).strip(), limit)


_CLOSURE = re.compile(
    r"已(?:经)?(?:解决|核对|确认|排除)|无需再|已知问题|(?a:\b(?:resolved|already (?:checked|known))\b)",
    re.IGNORECASE,
)
_UNCERTAIN = re.compile(
    r"是否|能否|若|如果|不能|无法|不可|未能|尚未|并非|不(?:是|等于|代表|算|确定)|"
    r"(?a:\b(?:if|whether|not|never|isn't|wasn't)\b)",
    re.IGNORECASE,
)


def _chat_excerpt(raw, role):
    # Resolve the status before limiting the excerpt. A question about closure
    # or a denial of closure must not suppress a genuine line of inquiry.
    passage = sanitize(raw, 20000)
    closed = None
    for match in _CLOSURE.finditer(passage):
        prefix = re.split(r"[。?!,;]", passage[max(0, match.start() - 36) : match.start()])[-1]
        suffix = passage[match.end() : match.end() + 48]
        if _UNCERTAIN.search(prefix) or re.match(r"[^。?!,;]*\?", suffix):
            continue
        closed = match
    if closed:
        if closed.end() > 460:
            # Keep the actual resolution and the question immediately before it.
            passage = passage[closed.start() - 240 :]
        return excerpt(passage, 460), "known"
    return excerpt(passage, 460), "intent" if role == "user" else "hypothesis"


def normalize(value):
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(value)).casefold()).strip()


def terms(value):
    return {w for w in _terms(normalize(value)) if w not in _IGNORED and not w.isnumeric()}


_GENERIC_HEADS = _IGNORED | {
    "评测",
    "测试",
    "记录",
    "报告",
    "准确",
    "准备",
    "本次",
    "本周",
    "今天",
    "计划",
    "决定",
    "目前",
    "为了",
    "考虑",
    "来源",
    "原始",
    "评估",
    "比较",
    "核查",
    "根据",
    "两个",
    "项目",
    "相关",
    "此次",
    "不同",
    "现有",
}


def subject_head(text):
    """Weak lexical hint, never an identity, a fact or a reason to call a model on its own."""
    match = re.match(r"[\u3400-\u9fff]{4}", text)
    if match and match[0][:2] not in _GENERIC_HEADS:
        return match[0]
    return ""


def topic(value, metric=""):
    for name, pattern in _ALIASES:
        if re.search(pattern, metric or value, re.IGNORECASE):
            return name
    if metric:
        return normalize(metric)
    words = sorted(terms(value), key=lambda w: (-len(w), w))
    return words[0] if words else ""


def intent_topic(tag):
    # A private lookup bucket for otherwise unclassified choices. No
    # original text, identifiers or raw search terms go into the index.
    return digest(["intent", tag])


def _fact(batch):
    return {
        k: batch.get(k)
        for k in ("kind", "metric", "unit", "conditions", "method", "values", "sha256")
        if batch.get(k) is not None
    }


@dataclass
class Source:
    locator: dict
    text: str
    role: str
    version: str
    root: str = ""
    record: dict = field(default_factory=dict)
    subject: str = ""
    group: str = ""
    derived: bool = False
    observed_at: str = ""

    @property
    def domain(self):
        return DOMAIN[self.locator["kind"]]

    @property
    def ident(self):
        if self.domain == "chat":
            return digest(["message", self.locator["sid"], self.locator["mid"]])
        return digest(self.locator)

    @property
    def essence(self):
        return self.record.get("signature") or digest(normalize(self.text))

    @property
    def critical(self):
        return bool(
            self.role in ("failure", "counter")
            or self.record.get("counter")
            or (self.role == "report" and _COUNTER.search(self.text))
        )

    def metadata(self):
        from .history_review import axes, closure_tag
        from .history_science import has_strata, stakes

        words = terms(self.text)
        selected = sorted(words, key=lambda w: (-len(w), w))[:8]
        # Long Chinese clauses previously displaced even a repeated subject.
        # Keep only opaque, bounded lookup keys. Re-read each original before use.
        head = subject_head(self.text)
        if head:
            selected.append(head)
        tags = [digest(t)[:18] for t in dict.fromkeys(selected)]
        group = self.group or topic(self.text, self.record.get("metric", ""))
        bucket = digest(group)
        if head and head[:2] in words:
            hint = "subject:" + digest(head[:2])[:18]
            tags.append(hint)
            # Prefer the existing metric index when available. An arbitrary
            # long sentence, on the other hand, rarely finds the experiment.
            if (
                self.role == "intent"
                and stakes(self.text)
                and not self.group
                and not self.record.get("metric")
                and all(group != name for name, _ in _ALIASES)
            ):
                bucket = intent_topic(hint)
        if self.role == "known":
            tags.extend(closure_tag(name) for name in axes(self.text))
        if stakes(self.text) and self.role in (
            "intent",
            "constraint",
            "failure",
            "counter",
        ):
            tags.insert(0, "priority")
        elif self.critical:
            tags.insert(0, "counter")
        elif has_strata(self):
            tags.insert(0, "strata")
        return {
            "source_id": self.ident,
            "kind": self.locator["kind"],
            "locator": canonical_json(self.locator),
            "fact_root": self.root or self.essence,
            "source_version": self.version,
            "essence": self.essence,
            "tags": canonical_json(tags),
            "topic": bucket,
            "role": self.role,
        }

    def ref(self):
        return {
            "id": self.ident,
            "version": self.version,
            "essence": self.essence,
            "root": self.root or self.essence,
            "kind": self.locator["kind"],
            "role": self.role,
        }


def _linked(db, s, loc, now):
    rows = db.execute(
        """SELECT e.event_id,l.state,l.relevance,l.decision_source,l.research_id,l.expires_at
        FROM research_events e JOIN research_event_links l ON e.event_id=l.event_id AND
        e.tenant_id=l.tenant_id AND e.user_id=l.user_id AND e.workspace_id=l.workspace_id
        WHERE e.tenant_id=? AND e.user_id=? AND e.workspace_id=? AND e.event_type='message.created'
        AND e.source_kind='session_message' AND e.session_id=? AND e.source_id=? AND l.superseded_by=''""",
        (*s.scope[:3], loc["sid"], loc["mid"]),
    )
    confirmed = False
    for row in rows:
        if row["state"] in ("excluded", "withdrawn", "removed") or row["research_id"] not in (
            "",
            s.research_id,
        ):
            return False
        if row["decision_source"] != "user":
            continue
        if (
            row["state"] != "included"
            or row["research_id"] != s.research_id
            or row["relevance"] != "research"
            or (row["expires_at"] and timestamp(row["expires_at"]) <= now)
        ):
            return False
        confirmed |= row["event_id"] == loc.get("event")
    return confirmed or not loc.get("event")


def _knowledge_path(s, kind):
    if kind == "evidence":
        return EvidenceStore.evidence_path(s.workdir)
    return Path(s.workdir) / ".tcode/plugins/paper_research_workflow/library/wiki/state/wiki.sqlite3"


def paths(s, h, root):
    if "chat" in h["sources"]:
        yield chat.SessionSQLiteStore.db_path(str(root))
    if "knowledge" in h["sources"] and load_research_settings().knowledge_links_active:
        yield from (_knowledge_path(s, k) for k in ("wiki", "evidence"))


def _registry(s, kind):
    from .. import desktop_scope

    path = _knowledge_path(s, kind)
    for suffix in ("", "-wal", "-shm", "-journal"):
        desktop_scope.checked(Path(str(path) + suffix))
    reg = connect(path.as_uri() + "?mode=ro", uri=True, isolation_level=None, timeout=0.5)
    reg.execute("PRAGMA query_only=ON")
    return reg


def _source_where(kind):
    # Only counter-evidence and failed checks are sources. A tracking receipt,
    # impression or analysis note must never invalidate its own authorizing scan.
    return SCOPE_WHERE + (" AND kind IN ('negative','counter')" if kind == "note" else "")


def watermark(db, s, h, root):
    """Metadata only. Used at reconciliation and send/save fences, never by a passive UI read."""
    revisions = {}
    values = []
    if "project" in h["sources"]:
        for kind, (table, _) in _TABLE.items():
            extra = {
                "experiment": ",max(updated_at)",
                "hypothesis": ",sum(revision)",
                "finding": ",sum(current_revision)",
            }.get(kind, "")
            values.append(
                tuple(
                    db.execute(
                        f"SELECT count(*),max(rowid){extra} FROM {table} WHERE {_source_where(kind)}", s.scope
                    ).fetchone()
                )
            )
        revisions["project"] = digest(values)
    if "chat" in h["sources"]:
        values = []
        links = db.execute(
            f"SELECT count(*),max(rowid),max(decided_at),sum(CASE WHEN state='included' THEN rowid ELSE 0 END) FROM research_event_links "
            f"WHERE {SCOPE_WHERE} AND superseded_by=''",
            s.scope,
        ).fetchone()
        values.append(tuple(links))
        with chat.reader(root) as sessions:
            values.append(chat.marker(sessions, s.scope))
            # Re-read only the session revision, never the adjacent messages of
            # an explicitly included private conversation.
            if links[0] and sessions is not None:
                latest = db.execute(
                    """SELECT DISTINCT e.session_id FROM research_event_links l
                    JOIN research_events e ON l.event_id=e.event_id AND l.tenant_id=e.tenant_id
                    AND l.user_id=e.user_id AND l.workspace_id=e.workspace_id
                    WHERE l.tenant_id=? AND l.user_id=? AND l.workspace_id=? AND l.research_id=?
                    AND l.state='included' AND l.decision_source='user' AND l.relevance='research'
                    AND l.superseded_by='' AND e.source_kind='session_message' ORDER BY 1""",
                    s.scope,
                )
                while batch := latest.fetchmany(PAGE):
                    ids = [row[0] for row in batch]
                    slots = ",".join("?" for _ in ids)
                    found = sessions.execute(
                        f"""SELECT id,current_revision,status FROM sessions WHERE id IN ({slots})
                        AND tenant_id=? AND user_id=? AND workspace_id=? ORDER BY id""",
                        (*ids, *s.scope[:3]),
                    )
                    values.append(digest([tuple(r) for r in found]))
        revisions["chat"] = digest(values)

    if "knowledge" in h["sources"]:
        values = []
        knowledge = load_research_settings().knowledge_links_active
        values.append(knowledge)
        if _read_methods(h):
            values.append(tuple(db.execute(
                f"SELECT count(*),max(sequence) FROM research_handoffs WHERE {SCOPE_WHERE}",
                s.scope).fetchone()))
        for kind in ("wiki", "evidence") if knowledge else ():
            path = _knowledge_path(s, kind)
            if not path.is_file():
                values.append(None)
                continue
            # Opening and closing a read-only connection can change a WAL's stat.
            # Count committed, eligible records, not transient sidecar files.
            table, active = ("pages", "canonical") if kind == "wiki" else ("evidence_records", "active")
            with closing(_registry(s, kind)) as reg:
                values.append(
                    tuple(
                        reg.execute(
                            f"SELECT count(*),max(rowid) FROM {table} WHERE status=?", (active,)
                        ).fetchone()
                    )
                )
                if kind == "wiki":
                    values.append(
                        reg.execute("""SELECT max(rowid) FROM events
                        WHERE event_type IN ('page_created','page_updated')
                        AND coalesce(json_extract(payload_json,'$.material_changed'),1)""").fetchone()[0]
                    )
                else:
                    values.append(reg.execute("SELECT max(rowid) FROM evidence_history").fetchone()[0])
        revisions["knowledge"] = digest(values)
    return revisions


def _read_methods(h):
    from .followups import enabled
    return (enabled(14) and {"project", "knowledge"}.issubset(h["sources"])
            and load_research_settings().research_pack_import_active)


def _borrowed_check(db, s, h, loc):
    """Only a previously imported, unrevoked method. Never import its observations or conclusion."""
    if not _read_methods(h):
        return
    row = s.one(db, "research_handoffs", "handoff_id=?", loc["id"], required=False)
    if not row:
        return
    body = json.loads(row["body"])
    if body.get("read_only") is not True:
        return
    replaced = {item.get("supersedes") for item in body["items"]}
    methods = {sanitize(item.get("next_step") or "", 160) for item in body["items"]
               if item.get("category") in ("protocol","plan") and not item.get("stale")
               and item.get("ref") not in replaced}
    methods.discard("")
    # An ambiguous or mixed plan cannot seed another project's checks.
    if len(methods) != 1:
        return
    method = methods.pop()
    from .history_relations import method_fields
    if not method_fields(method) or re.search(r"\d|已证实|已确认|证明|显著|提[高升]了|下降了", method):
        return
    return Source(loc, "借鉴检查方法，仅供本题核对。" + method, "method",
                  digest([row["digest"], body]), root=digest(["method", method]))


def _question(db, s, key, now):
    if not key:
        return None
    q = s.question(db, key)
    if (
        q["tracking_state"] != "tracking"
        or timestamp(q["snoozed_until"]) > now
        or json.loads(q["revisit_when"])["type"] == "manual"
    ):
        raise LookupError("此问题不参与后台回顾")
    return q


def _valid_input(item):
    return (
        not item.get("stale")
        and not item.get("source_issue")
        and item["source_type"] in ("fact", "paired_count", "goal", "batch")
        and not (item.get("batch") or {}).get("issues")
    )


def _keyset(db, table, key, where, args, cursor, limit):
    top = cursor.get("top")
    if top is None:
        top = db.execute(f"SELECT coalesce(max(rowid),0) FROM {table} WHERE {where}", args).fetchone()[0]
    rows = db.execute(
        f"SELECT rowid,{key} FROM {table} WHERE {where} AND rowid>? AND rowid<=? ORDER BY rowid LIMIT ?",
        (*args, cursor.get("position", 0), top, limit),
    ).fetchall()
    return rows, {"position": rows[-1][0], "top": top} if rows else {}, len(rows) < limit


class Reader(ExitStack):
    def __init__(self, db, store, h, root, now, *, background=False):
        super().__init__()
        self.db, self.s, self.h, self.root, self.now = db, store, h, root, now
        self.inputs, self._chats, self._knowledge = {}, {}, None
        self.background, self._ledger, self._revision = background, None, None

    def _guard(self):
        # A batch can span a revoke in a different process. Watch commits
        # without holding an account transaction while reading project data.
        if not self.background:
            return
        if self._ledger is None:
            control = ControlStore(self.root, *self.s.scope[:2])
            self._ledger = self.enter_context(control.db(snapshot=False))
            if self._ledger is None:
                raise Blocked("history_disabled")
        revision = self._ledger.execute("PRAGMA data_version").fetchone()[0]
        if revision != self._revision:
            history_access.check_work(self.s, self.h, self.now)
            self._revision = revision

    def chat(self):
        if "db" not in self._chats:
            self._chats["db"] = self.enter_context(chat.reader(self.root))
        return self._chats["db"]

    def workspace(self):
        if not load_research_settings().knowledge_links_active:
            raise PermissionError("当前工作区知识不可用")
        if self._knowledge is None:
            self.enter_context(local_evidence_reads(self.s.workdir))
            self._knowledge = discovery_sources._workspace(self.s)
        return self._knowledge

    def page(self, kind, cursor, limit):
        self._guard()
        if DOMAIN[kind] not in self.h["sources"]:
            raise PermissionError("来源未获授权")
        s, db = self.s, self.db
        if kind == "batch":
            from .finding_reviews import _batch_sources

            top = cursor.get("top")
            if top is None:
                top = db.execute(
                    f"SELECT coalesce(max(rowid),0) FROM research_experiments WHERE {SCOPE_WHERE}", s.scope
                ).fetchone()[0]
            pos, offset = cursor.get("position", 0), cursor.get("offset", 0)
            records = db.execute(
                f"SELECT rowid,experiment_id,title,goal_records_json FROM research_experiments "
                f"WHERE {SCOPE_WHERE} AND rowid>? AND rowid<=? AND goal_records_json<>'[]' ORDER BY rowid LIMIT ?",
                (*s.scope, pos, top, limit),
            ).fetchall()
            result = []
            for row in records:
                keys = list(_batch_sources(row))
                for idx in range(offset, len(keys)):
                    if len(result) >= limit:
                        return result, {"position": pos, "offset": idx, "top": top}, False
                    result.append({"kind": "batch", "id": row["experiment_id"], "batch": keys[idx]})
                pos, offset = row[0], 0
            return result, {"position": pos, "top": top}, len(records) < limit
        if kind in ("chat", "preserved"):
            locs, cursor, end = chat.page(self.chat(), s.scope, cursor, limit, display=kind == "preserved")
            return [dict(loc, kind=kind) for loc in locs], cursor, end
        if kind == "included":
            where = """tenant_id=? AND user_id=? AND workspace_id=? AND research_id=?
                AND state='included' AND decision_source='user' AND relevance='research' AND superseded_by=''"""
            rows, cursor, end = _keyset(db, "research_event_links", "event_id", where, s.scope, cursor, limit)
            locs = []
            for _, event_id in rows:
                row = db.execute(
                    """SELECT session_id,source_id FROM research_events WHERE tenant_id=? AND user_id=?
                    AND workspace_id=? AND event_id=? AND event_type='message.created' AND source_kind='session_message'""",
                    (*s.scope[:3], event_id),
                ).fetchone()
                locs.append(
                    {
                        "kind": kind,
                        "sid": row[0] if row else "",
                        "mid": row[1] if row else "",
                        "event": event_id,
                    }
                )
            chat.locate(self.chat(), s.scope, locs)
            return locs, cursor, end
        if kind == "handoff":
            if not _read_methods(self.h):
                return [], {}, True
            rows, cursor, end = _keyset(db, "research_handoffs", "handoff_id",
                                        SCOPE_WHERE, s.scope, cursor, limit)
        elif DOMAIN[kind] == "knowledge":
            self.workspace()
            path = _knowledge_path(s, kind)
            if not path.is_file():
                return [], {}, True
            reg = self.enter_context(closing(_registry(s, kind)))
            table, key, state = (
                ("pages", "page_id", "canonical")
                if kind == "wiki"
                else ("evidence_records", "evidence_id", "active")
            )
            rows, cursor, end = _keyset(reg, table, key, "status=?", (state,), cursor, limit)
        else:
            table, key = _TABLE[kind]
            where = _source_where(kind)
            if kind == "question":
                # A question is an append-only revision stream. An edit,
                # snooze or resolution supersedes all of its earlier drafts.
                where += """ AND NOT EXISTS (
                     SELECT 1 FROM research_questions AS newer
                     WHERE newer.tenant_id=research_questions.tenant_id
                       AND newer.user_id=research_questions.user_id
                       AND newer.workspace_id=research_questions.workspace_id
                       AND newer.research_id=research_questions.research_id
                       AND newer.question_id=research_questions.question_id
                       AND newer.revision>research_questions.revision)"""
            rows, cursor, end = _keyset(db, table, key, where, s.scope, cursor, limit)
            if kind == "input":
                self.inputs.update(materials(db, s, ids=[r[1] for r in rows]))
        return [{"kind": kind, "id": r[1]} for r in rows], cursor, end

    def _input(self, loc):
        key = loc["id"]
        if key not in self.inputs:
            self.inputs.update(materials(self.db, self.s, ids=[key]))
        item = self.inputs.get(key)
        if not item or not _valid_input(item):
            return
        q = _question(self.db, self.s, item.get("question_id"), self.now)
        base = self.inputs.get(item.get("baseline_id"))
        for i in (item, base):
            if i and i.get("batch", {}).get("relative_path"):
                check_input_versions([i["batch"]], self.s.workdir)
        record = discovery_sources.project_source(item, base)
        raw = (record["text"], record.get("method"), record.get("condition"))
        if any(v and sanitize(v, 2000) != " ".join(unicodedata.normalize("NFKC", v).split()) for v in raw):
            return
        text = " ".join(str(v) for v in raw if v)
        role = {"prediction": "prediction", "literature": "constraint", "measurement": "measurement"}.get(
            record["type"], "observation"
        )
        if item.get("batch"):
            record["signature"] = digest([_fact(item["batch"]), record.get("baseline")])
        root = digest(_fact(item["batch"])) if item.get("batch") else item["origin"]
        version = digest([item["digest"], item.get("review_digest"), base and base["digest"]])
        return Source(loc, sanitize(text), role, version, root, record, sanitize(q["text"]) if q else "")

    def _experiment(self, loc):
        exp = self.s.one(
            self.db,
            "research_experiments",
            "experiment_id=?",
            loc["id"],
            columns="experiment_id,title,status,workflow_run_id,goal_records_json,result_summary,frozen_at",
        )
        if loc.get("batch"):
            from .finding_reviews import _batch_sources

            saved = _batch_sources(exp, loc["batch"]).get(loc["batch"])
            if not saved or saved["status"] != "active":
                return
            record = next(r for r in json.loads(exp["goal_records_json"]) if r["id"] == saved["record_id"])
            b = next(b for b in review_batches(record["batches"]) if b["id"] == saved["batch_id"])
            if b.get("issues") or b.get("review_note"):
                return
            if b.get("relative_path"):
                check_input_versions([b], self.s.workdir)
            fact = _fact(b)
            text = sanitize(
                " ".join(str(b.get(k, "")) for k in ("metric", "mean", "unit", "method", "conditions"))
            )
            return Source(
                loc,
                text,
                b["kind"],
                saved["version"],
                digest(fact),
                subject=sanitize(exp["title"]),
                record={"unit": b.get("unit"), "method": b.get("method"), "condition": b.get("conditions")},
                observed_at=record.get("saved_at", ""),
                group=topic(text, b.get("metric")),
            )
        if exp["status"] in ("failed", "cancelled", "canceled", "error", "interrupted"):
            text = sanitize(exp["result_summary"])
            return Source(loc, text, "failure", digest([exp["status"], text, exp["workflow_run_id"]]),
                          digest(exp["workflow_run_id"] or text), subject=sanitize(exp["title"]),
                          observed_at=exp["frozen_at"] or "")
        if not exp["frozen_at"] or exp["status"] not in (
            "completed",
            "succeeded",
            "success",
            "done",
            "finished",
        ):
            return
        # A closing qualification can invalidate the apparent measurement.
        # Determine the role from the full record before projecting a short excerpt.
        raw = unicodedata.normalize("NFKC", exp["result_summary"] or "")
        if len(raw) > 20000:
            return
        text = sanitize(raw)
        version = digest([exp["frozen_at"], raw])
        if re.search(
            r"(?:仅|基于)?(?:模拟|仿真|预期值|预计|预测值|假定结果|假设结果)|"
            r"(?:研究简报|自动总结|系统简报|模型总结|模型推断|派生判断|摘要转述|转载自|译自|翻译自)|"
            r"\b(?:simulated|expected|hypothetical|forecast|model summary|research digest|"
            r"translated from|copied from)\b",
            raw,
            re.IGNORECASE,
        ):
            return Source(loc, text, "prediction", version, derived=True)
        if re.search(
            r"故障|未完成|中断|未产出|作业失败|\b(?:crashed|timed out|aborted)\b", raw, re.IGNORECASE
        ):
            return Source(loc, text, "failure", version, digest(exp["workflow_run_id"] or text),
                          subject=sanitize(exp["title"]), observed_at=exp["frozen_at"])
        missing = _COUNTER.search(raw) and not _COUNTER.search(text)
        return Source(
            loc,
            text,
            "report",
            version,
            digest(exp["workflow_run_id"] or text),
            record={"counter": True, "counter_missing": True} if missing else {},
            subject=sanitize(exp["title"]),
            observed_at=exp["frozen_at"],
        )

    def _project(self, loc):
        s, db = self.s, self.db
        kind, key = loc["kind"], loc["id"]
        if kind == "input":
            return self._input(loc)
        if kind in ("experiment", "batch"):
            return self._experiment(loc)
        table, id_name = _TABLE[kind]
        row = (
            s.question(db, key)
            if kind == "question"
            else s.one(db, table, id_name + "=?", key, required=False)
        )
        if not row:
            return
        if kind == "observation":
            body = json.loads(row["body"])
            if s.one(db, table, "json_extract(body,'$.supersedes_id')=?", key, required=False):
                return
            inputs = materials(db, s, ids=body.get("input_ids", []))
            if protocols.stale_observation(s, row["protocol_id"], body, inputs):
                return
            _, spec = protocols._load_protocol(db, s, row["protocol_id"])
            result = json.loads(row["result"])
            counter = any(item.get("relation") == "inconsistent" for item in result.get("effects", ()))
            effects = [str(e.get("relation", "")) for e in result.get("effects", ())]
            text = sanitize(
                " ".join(
                    str(v)
                    for v in [
                        spec.get("metric", ""),
                        body["unit"],
                        body["conditions"],
                        body["method"],
                        *effects,
                        *(
                            result.get(k, "")
                            for k in ("summary", "decision", "effect", "difference", "estimate")
                        ),
                    ]
                )
            )
            if not text or result.get("warnings") or not (body.get("sha256") or inputs):
                return
            return Source(
                loc,
                text,
                "measurement",
                row["digest"],
                digest(body.get("sha256") or sorted(inputs)),
                record={
                    "counter": counter,
                    "unit": body.get("unit"),
                    "method": body.get("method"),
                    "condition": body.get("conditions"),
                },
                observed_at=row["created_at"],
                group=topic(text, spec.get("metric", "")),
            )
        if kind == "question":
            return Source(loc, sanitize(row["text"]), "known", str(row["revision"]), derived=True)
        if kind == "hypothesis" and row["status"] in ("testing", "approved"):
            return Source(loc, sanitize(row["statement"]), "hypothesis", str(row["revision"]))
        if kind == "finding" and row["status"] in ("active", "accepted", "confirmed"):
            return Source(loc, sanitize(row["statement"]), "known", digest(row["statement"]), derived=True)
        if kind == "note" and row["kind"] in ("negative", "counter"):
            data = json.loads(row["body"])
            text = sanitize(
                " ".join(str(data.get(key, "")) for key in ("title", "condition", "scope", "retry"))
            )
            return Source(loc, text, "counter", digest(data), derived=True)

    def read(self, loc):
        self._guard()
        kind = loc["kind"]
        if DOMAIN[kind] not in self.h["sources"]:
            raise PermissionError("来源未获授权")
        if DOMAIN[kind] == "chat":
            if not _linked(self.db, self.s, loc, self.now):
                return
            msg = chat.read(self.chat(), self.s.scope, loc, self.root, directory=self.s.workdir)
            if not msg:
                return
            role, raw = msg
            text, label = _chat_excerpt(raw, role)
            return Source(loc, text, label, digest([role, raw]), derived=label == "known") if text else None
        if kind == "handoff":
            return _borrowed_check(self.db, self.s, self.h, loc)
        if DOMAIN[kind] == "knowledge":
            search = self.workspace()
            info = search._source(kind, loc["id"])
            key = search._reference(kind, loc["id"], "", info["content_hash"])
            data = search.read(key)
            if not data["usable"] or data["content_truncated"] or data["changed"]:
                return
            text = sanitize(data["content"])
            if not text:
                return
            version = digest(
                [
                    info.get("status"),
                    info.get("content"),
                    info.get("claim_states"),
                    [
                        [x.get("evidence_id"), x.get("status"), x.get("content_hash")]
                        for x in info.get("supporting_sources", ())
                    ],
                ]
            )
            return Source(
                loc,
                text,
                "constraint",
                version,
                record={
                    "key": key,
                    "domain": "workspace",
                    "origin": data["content_hash"],
                    "type": "literature",
                    "source": sanitize(data["title"], 100),
                    "text": text,
                    "version": str(data.get("source_revision") or data["content_hash"][:18]),
                    "signature": digest(discovery_sources.plain(data["content"], 2000).casefold()),
                },
            )
        return self._project(loc)

    def verify(self, refs):
        if not 1 <= len(refs) <= 8:
            raise Conflict("依据数量不符")
        results = []
        for ref in refs:
            row = self.s.one(
                self.db, "research_history_sources", "source_id=? AND status='active'", ref["id"]
            )
            item = self.read(json.loads(row["locator"]))
            if not item or item.ref() != ref or not item.text:
                raise Conflict("原件已变化，需重新核对")
            results.append(item)
        return results
