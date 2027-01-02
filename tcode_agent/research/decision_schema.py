"""Additive v28–v34 migrations. No existing experiment or approval is reinterpreted."""
from __future__ import annotations

import sqlite3

# This order is shared by project retirement and workspace deletion. Hypothesis
# versions cascade from their owner. Account settings live outside project DBs.
PROJECT_TABLES = (
    "research_report_exports", "research_inquiry_branches", "research_paper_batches",
    "research_inquiry_steps", "research_inquiry_runs",
    "research_job_links", "research_followups", "research_history_terms",
    "research_history_sources", "research_history_progress", "research_history_checks",
    "research_execution_offers", "research_execution_preferences", "research_protocols",
    "research_observations", "research_review_notes", "research_subscriptions",
    "research_discoveries", "research_handoffs", "research_dependencies",
    "research_notice_state", "research_notices", "research_continuation_ops",
    "research_route_decisions", "research_decision_inputs", "research_plans",
    "research_questions", "research_continuations", "research_snapshots",
    "research_experiments", "research_hypotheses",
)

SCOPE_COLUMNS = "tenant_id,user_id,workspace_id,research_id"
SCOPE_WHERE = "tenant_id=? AND user_id=? AND workspace_id=? AND research_id=?"
_OWNER = """tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, workspace_id TEXT NOT NULL,
            research_id TEXT NOT NULL REFERENCES research_projects(research_id) ON DELETE CASCADE"""
_SCOPE = SCOPE_COLUMNS

_POLICY = {
    "generation": "INTEGER NOT NULL DEFAULT 1",
    "revision": "INTEGER NOT NULL DEFAULT 1",
    "plan_revision": "INTEGER NOT NULL DEFAULT 0",
    "phase": "TEXT NOT NULL DEFAULT 'legacy'",
    **{name: "TEXT NOT NULL DEFAULT ''" for name in (
        "started_at", "current_decision_id", "current_experiment_id", "source_run_id", "workspace_key",
    )},
}

# Individual statements so no executescript() can commit a partially upgraded DB.
_DDL = (
    f"""CREATE TABLE IF NOT EXISTS research_questions (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, {_OWNER}, question_id TEXT NOT NULL,
        revision INTEGER NOT NULL, content_revision INTEGER NOT NULL, text TEXT NOT NULL,
        purpose TEXT NOT NULL, origin_refs TEXT NOT NULL, missing_info TEXT NOT NULL,
        revisit_when TEXT NOT NULL, tracking_state TEXT NOT NULL, snoozed_until TEXT NOT NULL,
        actor TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE({_SCOPE},question_id,revision))""",
    f"""CREATE TABLE IF NOT EXISTS research_plans (
        {_OWNER}, continuation_id TEXT NOT NULL, generation INTEGER NOT NULL, plan_revision INTEGER NOT NULL,
        question_id TEXT NOT NULL, question_revision INTEGER NOT NULL, mode TEXT NOT NULL,
        root_experiment_id TEXT NOT NULL, source_run_id TEXT NOT NULL, body TEXT NOT NULL, digest TEXT NOT NULL,
        approved_by TEXT NOT NULL, confirmed_at TEXT NOT NULL,
        PRIMARY KEY({_SCOPE},continuation_id,generation,plan_revision))""",
    f"""CREATE TABLE IF NOT EXISTS research_decision_inputs (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, {_OWNER}, input_id TEXT NOT NULL UNIQUE,
        experiment_id TEXT NOT NULL, question_id TEXT NOT NULL, source_type TEXT NOT NULL,
        source_key TEXT NOT NULL, source_version TEXT NOT NULL, supersedes_id TEXT NOT NULL,
        payload TEXT NOT NULL, digest TEXT NOT NULL, captured_at TEXT NOT NULL,
        UNIQUE({_SCOPE},source_type,source_key,source_version,digest))""",
    f"""CREATE UNIQUE INDEX IF NOT EXISTS idx_decision_correction ON research_decision_inputs
        ({_SCOPE},supersedes_id) WHERE supersedes_id<>''""",
    f"""CREATE INDEX IF NOT EXISTS idx_decision_experiment ON research_decision_inputs
        ({_SCOPE},experiment_id,sequence)""",
    f"""CREATE INDEX IF NOT EXISTS idx_question_inputs ON research_decision_inputs
        ({_SCOPE},question_id,sequence)""",
    f"""CREATE TABLE IF NOT EXISTS research_route_decisions (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, {_OWNER}, decision_id TEXT NOT NULL UNIQUE,
        question_id TEXT NOT NULL, question_revision INTEGER NOT NULL, continuation_id TEXT NOT NULL,
        generation INTEGER NOT NULL, round_key TEXT NOT NULL, revision INTEGER NOT NULL,
        plan_revision INTEGER NOT NULL, input_digest TEXT NOT NULL, rules_version TEXT NOT NULL,
        kind TEXT NOT NULL, body TEXT NOT NULL, supersedes_id TEXT NOT NULL,
        actor TEXT NOT NULL, created_at TEXT NOT NULL,
        CHECK ((continuation_id='' AND question_id<>'' AND generation=0 AND plan_revision=0 AND round_key='')
               OR (continuation_id<>'' AND generation>0 AND plan_revision>0 AND round_key<>'')))""",
    f"""CREATE UNIQUE INDEX IF NOT EXISTS idx_route_revision ON research_route_decisions
        ({_SCOPE},generation,round_key,revision) WHERE continuation_id<>''""",
    f"""CREATE UNIQUE INDEX IF NOT EXISTS idx_question_revision ON research_route_decisions
        ({_SCOPE},question_id,question_revision,revision) WHERE continuation_id=''""",
    f"""CREATE INDEX IF NOT EXISTS idx_route_digest ON research_route_decisions
        ({_SCOPE},input_digest,kind)""",
    f"""CREATE INDEX IF NOT EXISTS idx_route_history ON research_route_decisions
        ({_SCOPE},sequence)""",
    f"""CREATE TABLE IF NOT EXISTS research_continuation_ops (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, {_OWNER}, operation_id TEXT NOT NULL, kind TEXT NOT NULL,
        question_id TEXT NOT NULL DEFAULT '', generation INTEGER NOT NULL DEFAULT 0,
        request_digest TEXT NOT NULL, round_key TEXT NOT NULL DEFAULT '', decision_id TEXT NOT NULL DEFAULT '',
        state TEXT NOT NULL, claim_epoch INTEGER NOT NULL DEFAULT 0, lease_until TEXT NOT NULL DEFAULT '',
        reserved_experiment_id TEXT NOT NULL DEFAULT '', reserved_run_id TEXT NOT NULL DEFAULT '',
        binding_digest TEXT NOT NULL DEFAULT '', response_ref TEXT NOT NULL,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE({_SCOPE},operation_id),
        CHECK (kind='dispatch' OR (reserved_run_id='' AND reserved_experiment_id='')))""",
    f"""CREATE UNIQUE INDEX IF NOT EXISTS idx_dispatch_round ON research_continuation_ops
        ({_SCOPE},generation,round_key) WHERE kind='dispatch' AND state<>'void'""",
    f"""CREATE UNIQUE INDEX IF NOT EXISTS idx_active_dispatch ON research_continuation_ops
        ({_SCOPE}) WHERE kind='dispatch' AND state NOT IN ('void','settled')""",
    f"""CREATE INDEX IF NOT EXISTS idx_pending_changes ON research_continuation_ops
        ({_SCOPE},round_key,sequence) WHERE kind='change' AND state='rebuild'""",
    f"""CREATE INDEX IF NOT EXISTS idx_op_events ON research_continuation_ops
        ({_SCOPE},kind,sequence)""",
    f"""CREATE TABLE IF NOT EXISTS research_notices (
        {_OWNER}, notice_id TEXT PRIMARY KEY, merge_key TEXT NOT NULL, question_id TEXT NOT NULL,
        decision_id TEXT NOT NULL, version INTEGER NOT NULL, level INTEGER NOT NULL,
        reason TEXT NOT NULL, action_id TEXT NOT NULL, pending INTEGER NOT NULL,
        signature TEXT NOT NULL, body TEXT NOT NULL, watermark INTEGER NOT NULL, updated_at TEXT NOT NULL,
        UNIQUE({_SCOPE},merge_key))""",
    """CREATE INDEX IF NOT EXISTS idx_notices_window ON research_notices
        (tenant_id,user_id,workspace_id,watermark DESC)""",
    f"""CREATE TABLE IF NOT EXISTS research_notice_state (
        {_OWNER}, notice_id TEXT NOT NULL REFERENCES research_notices(notice_id) ON DELETE CASCADE,
        recipient TEXT NOT NULL, read_version INTEGER NOT NULL DEFAULT 0, snoozed_until TEXT NOT NULL DEFAULT '',
        feedback TEXT NOT NULL DEFAULT '', revision INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY({_SCOPE},recipient,notice_id))""",
)


# The original operation journal holds leases and accounting receipts. Offers
# are separate: displaying or accepting a scientific judgment grants no lease.
_REVIEW_DDL = (
    f"""CREATE TABLE IF NOT EXISTS research_execution_preferences (
        {_OWNER}, revision INTEGER NOT NULL, mode TEXT NOT NULL,
        scope_json TEXT NOT NULL, used INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
        PRIMARY KEY({_SCOPE}))""",
    f"""CREATE TABLE IF NOT EXISTS research_execution_offers (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, {_OWNER}, offer_id TEXT NOT NULL UNIQUE,
        revision INTEGER NOT NULL, generation INTEGER NOT NULL, plan_revision INTEGER NOT NULL,
        decision_id TEXT NOT NULL, binding TEXT NOT NULL, specification TEXT NOT NULL,
        notice_id TEXT NOT NULL, state TEXT NOT NULL, reason TEXT NOT NULL,
        dispatch_id TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        UNIQUE({_SCOPE},binding))""",
    f"""CREATE INDEX IF NOT EXISTS idx_execution_offers ON research_execution_offers
        ({_SCOPE},state,sequence)""",
    f"""CREATE TABLE IF NOT EXISTS research_protocols (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, {_OWNER}, protocol_id TEXT NOT NULL UNIQUE,
        experiment_id TEXT NOT NULL, generation INTEGER NOT NULL, plan_revision INTEGER NOT NULL,
        revision INTEGER NOT NULL, locked_at TEXT NOT NULL, timing TEXT NOT NULL, body TEXT NOT NULL,
        digest TEXT NOT NULL, UNIQUE({_SCOPE},experiment_id,revision))""",
    f"""CREATE TABLE IF NOT EXISTS research_observations (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, {_OWNER}, dataset_id TEXT NOT NULL UNIQUE,
        protocol_id TEXT NOT NULL, source TEXT NOT NULL, digest TEXT NOT NULL, body TEXT NOT NULL,
        result TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE({_SCOPE},protocol_id,digest))""",
    f"""CREATE TABLE IF NOT EXISTS research_dependencies (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, {_OWNER}, source_type TEXT NOT NULL,
        source_id TEXT NOT NULL, source_version TEXT NOT NULL, consumer_type TEXT NOT NULL,
        consumer_id TEXT NOT NULL, consumer_version TEXT NOT NULL, relation TEXT NOT NULL,
        purpose TEXT NOT NULL, actor TEXT NOT NULL, created_at TEXT NOT NULL,
        UNIQUE({_SCOPE},consumer_type,consumer_id,consumer_version,source_type,source_id,relation))""",
    f"""CREATE INDEX IF NOT EXISTS idx_research_dependents ON research_dependencies
        ({_SCOPE},source_type,source_id,source_version,sequence)""",
    f"""CREATE TABLE IF NOT EXISTS research_review_notes (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, {_OWNER}, note_id TEXT NOT NULL UNIQUE,
        kind TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL,
        UNIQUE({_SCOPE},kind,subject))""",
    f"""CREATE TABLE IF NOT EXISTS research_subscriptions (
        {_OWNER}, revision INTEGER NOT NULL, config TEXT NOT NULL, binding TEXT NOT NULL,
        last_check REAL NOT NULL DEFAULT 0, cursor TEXT NOT NULL, updated_at TEXT NOT NULL,
        PRIMARY KEY({_SCOPE}))""",
    f"""CREATE TABLE IF NOT EXISTS research_discoveries (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, {_OWNER}, finding_id TEXT NOT NULL UNIQUE,
        signature TEXT NOT NULL, kind TEXT NOT NULL, revision INTEGER NOT NULL, state TEXT NOT NULL,
        body TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE({_SCOPE},signature))""",
    f"""CREATE TABLE IF NOT EXISTS research_handoffs (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, {_OWNER}, handoff_id TEXT NOT NULL UNIQUE,
        digest TEXT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE({_SCOPE},digest))""",
)


_HISTORY_DDL = (
    f"""CREATE TABLE IF NOT EXISTS research_history_sources (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, {_OWNER}, source_id TEXT NOT NULL,
        kind TEXT NOT NULL, locator TEXT NOT NULL, source_version TEXT NOT NULL, fact_root TEXT NOT NULL,
        essence TEXT NOT NULL, tags TEXT NOT NULL, topic TEXT NOT NULL, role TEXT NOT NULL,
        seen TEXT NOT NULL, status TEXT NOT NULL,
        UNIQUE({_SCOPE},source_id))""",
    f"""CREATE INDEX IF NOT EXISTS idx_history_scan ON research_history_sources
        ({_SCOPE},kind,status,sequence)""",
    f"""CREATE INDEX IF NOT EXISTS idx_history_facts ON research_history_sources
        ({_SCOPE},fact_root,sequence)""",
    f"""CREATE INDEX IF NOT EXISTS idx_history_topics ON research_history_sources
        ({_SCOPE},status,topic,role,sequence)""",
    f"""CREATE INDEX IF NOT EXISTS idx_history_priority ON research_history_sources
        ({_SCOPE},status,topic,role,json_extract(tags,'$[0]'),sequence)""",
    f"""CREATE INDEX IF NOT EXISTS idx_history_roles ON research_history_sources
        ({_SCOPE},status,role,sequence)""",
    f"""CREATE INDEX IF NOT EXISTS idx_history_inputs ON research_decision_inputs
        ({_SCOPE},input_id,supersedes_id)""",
    f"""CREATE TABLE IF NOT EXISTS research_history_progress (
        {_OWNER}, generation TEXT NOT NULL, revision INTEGER NOT NULL, cursor TEXT NOT NULL,
        stats TEXT NOT NULL, phase TEXT NOT NULL, due REAL NOT NULL, claim TEXT NOT NULL,
        lease_until REAL NOT NULL, updated REAL NOT NULL, PRIMARY KEY({_SCOPE}))""",
    f"""CREATE TABLE IF NOT EXISTS research_history_checks (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, {_OWNER}, check_id TEXT NOT NULL,
        family TEXT NOT NULL, purpose TEXT NOT NULL, refs TEXT NOT NULL, coverage TEXT NOT NULL,
        state TEXT NOT NULL, reason TEXT NOT NULL, due REAL NOT NULL, request_id TEXT NOT NULL,
        finding_id TEXT NOT NULL, updated REAL NOT NULL, UNIQUE({_SCOPE},check_id))""",
    f"""CREATE INDEX IF NOT EXISTS idx_history_due ON research_history_checks
        ({_SCOPE},state,due,sequence)""",
    f"""CREATE INDEX IF NOT EXISTS idx_history_angles ON research_history_checks
        ({_SCOPE},family,state)""",
    f"""CREATE INDEX IF NOT EXISTS idx_history_usage ON research_history_checks
        ({_SCOPE},request_id)""",
    f"""CREATE INDEX IF NOT EXISTS idx_history_findings ON research_discoveries
        ({_SCOPE},kind,sequence)""",
)


def empty_review_tables(conn: sqlite3.Connection) -> None:
    """v28 readers see no v29 records. Only the private, in-memory TEMP schema is used."""
    if not conn.in_transaction or conn.execute("PRAGMA temp_store").fetchone()[0] != 2:
        raise ValueError("只能在只读预览中创建临时视图")
    for sql in _REVIEW_DDL:
        if sql.startswith("CREATE TABLE "):
            conn.execute(sql.replace("CREATE TABLE ", "CREATE TEMP TABLE ", 1))
    conn.execute("PRAGMA query_only=ON")


_FOLLOW_DDL = (
    f"""CREATE TABLE IF NOT EXISTS research_followups (
        {_OWNER}, question_id TEXT NOT NULL, revision INTEGER NOT NULL, content_revision INTEGER NOT NULL,
        generation TEXT NOT NULL, finding_id TEXT NOT NULL, state TEXT NOT NULL, rule TEXT NOT NULL,
        baseline TEXT NOT NULL, cursor TEXT NOT NULL, due REAL NOT NULL, lease_until REAL NOT NULL DEFAULT 0,
        claim TEXT NOT NULL DEFAULT '', dirty INTEGER NOT NULL DEFAULT 1, last_digest TEXT NOT NULL DEFAULT '',
        decision_id TEXT NOT NULL DEFAULT '', result TEXT NOT NULL DEFAULT '{{}}', updated REAL NOT NULL,
        PRIMARY KEY({_SCOPE},question_id))""",
    f"""CREATE INDEX IF NOT EXISTS idx_follow_due ON research_followups
        ({_SCOPE},state,due,updated)""",
    f"""CREATE INDEX IF NOT EXISTS idx_follow_source ON research_followups
        ({_SCOPE},generation,finding_id)""",
    f"""CREATE TABLE IF NOT EXISTS research_history_terms (
        {_OWNER}, term TEXT NOT NULL, source_id TEXT NOT NULL, domain TEXT NOT NULL, role TEXT NOT NULL,
        sequence INTEGER NOT NULL, PRIMARY KEY({_SCOPE},source_id,term)) WITHOUT ROWID""",
    f"""CREATE INDEX IF NOT EXISTS idx_history_term ON research_history_terms
        ({_SCOPE},term,domain,role,sequence)""",
)

_JOB_DDL = (
    f"""CREATE TABLE IF NOT EXISTS research_job_links (
        {_OWNER}, offer_id TEXT NOT NULL, question_id TEXT NOT NULL, decision_id TEXT NOT NULL,
        binding TEXT NOT NULL, request_key TEXT NOT NULL UNIQUE, state TEXT NOT NULL, channel TEXT NOT NULL,
        accepted_id TEXT, job_id TEXT, receipt TEXT NOT NULL DEFAULT '{{}}', reservation TEXT NOT NULL DEFAULT '',
        event_seq INTEGER NOT NULL DEFAULT 0, claim TEXT NOT NULL DEFAULT '', lease_until REAL NOT NULL DEFAULT 0,
        created REAL NOT NULL, updated REAL NOT NULL, PRIMARY KEY({_SCOPE},offer_id),
        UNIQUE({_SCOPE},channel,accepted_id), UNIQUE({_SCOPE},channel,job_id))""",
    f"""CREATE UNIQUE INDEX IF NOT EXISTS idx_job_active ON research_job_links
        ({_SCOPE}) WHERE state NOT IN ('settled','cancelled','failed','void')""",
    f"""CREATE INDEX IF NOT EXISTS idx_job_question ON research_job_links
        ({_SCOPE},question_id,created)""",
)


_INQUIRY_DDL = (
    f"""CREATE TABLE IF NOT EXISTS research_inquiry_runs (
        {_OWNER}, run_id TEXT NOT NULL, question_id TEXT NOT NULL, follow_revision INTEGER NOT NULL,
        generation TEXT NOT NULL, objective TEXT NOT NULL, snapshot TEXT NOT NULL DEFAULT '',
        revision INTEGER NOT NULL DEFAULT 1, turn INTEGER NOT NULL DEFAULT 0,
        phase TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', idle INTEGER NOT NULL DEFAULT 0,
        claim TEXT NOT NULL DEFAULT '', lease_until REAL NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0,
        projection TEXT NOT NULL DEFAULT '{{}}', updated REAL NOT NULL,
        PRIMARY KEY({_SCOPE},run_id), UNIQUE({_SCOPE},question_id,follow_revision))""",
    f"""CREATE UNIQUE INDEX IF NOT EXISTS idx_inquiry_active ON research_inquiry_runs
        ({_SCOPE},question_id) WHERE phase<>'closed'""",
    f"""CREATE INDEX IF NOT EXISTS idx_inquiry_due ON research_inquiry_runs
        ({_SCOPE},phase,due) WHERE due>0""",
    f"""CREATE TABLE IF NOT EXISTS research_inquiry_steps (
        {_OWNER}, run_id TEXT NOT NULL, position INTEGER NOT NULL, parent INTEGER NOT NULL,
        operation TEXT NOT NULL, snapshot TEXT NOT NULL, direction TEXT NOT NULL,
        stage TEXT NOT NULL, refs TEXT NOT NULL, prediction TEXT NOT NULL,
        method TEXT NOT NULL, prior TEXT NOT NULL, decision TEXT NOT NULL DEFAULT '',
        result TEXT NOT NULL DEFAULT '{{}}', state TEXT NOT NULL, check_id TEXT NOT NULL DEFAULT '',
        request_id TEXT NOT NULL DEFAULT '', created REAL NOT NULL, sealed REAL NOT NULL DEFAULT 0,
        PRIMARY KEY({_SCOPE},run_id,position), UNIQUE({_SCOPE},operation),
        FOREIGN KEY({_SCOPE},run_id) REFERENCES research_inquiry_runs({_SCOPE},run_id) ON DELETE CASCADE)""",
    f"""CREATE INDEX IF NOT EXISTS idx_inquiry_snapshot ON research_inquiry_steps
        ({_SCOPE},run_id,snapshot,stage)""",
    f"""CREATE INDEX IF NOT EXISTS idx_inquiry_first ON research_inquiry_steps
        ({_SCOPE},run_id,position) WHERE json_type(result,'$.comparison')='object'""",
    f"""CREATE UNIQUE INDEX IF NOT EXISTS idx_inquiry_check ON research_inquiry_steps
        ({_SCOPE},check_id) WHERE check_id<>''""",
)


_INVESTIGATION_DDL = (
    f"""CREATE TABLE IF NOT EXISTS research_paper_batches (
        {_OWNER}, batch_id TEXT NOT NULL, run_id TEXT NOT NULL, question_id TEXT NOT NULL,
        generation TEXT NOT NULL, snapshot TEXT NOT NULL, position INTEGER NOT NULL,
        binding TEXT NOT NULL, revision INTEGER NOT NULL, plan TEXT NOT NULL, operation TEXT NOT NULL,
        state TEXT NOT NULL, claim TEXT NOT NULL DEFAULT '', lease_until REAL NOT NULL DEFAULT 0,
        due REAL NOT NULL DEFAULT 0, expires REAL NOT NULL, updated REAL NOT NULL,
        outcome TEXT NOT NULL DEFAULT '{{}}', attempts TEXT NOT NULL DEFAULT '[]',
        PRIMARY KEY({_SCOPE},batch_id), UNIQUE({_SCOPE},operation),
        FOREIGN KEY({_SCOPE},run_id) REFERENCES research_inquiry_runs({_SCOPE},run_id) ON DELETE CASCADE)""",
    f"""CREATE INDEX IF NOT EXISTS idx_paper_due ON research_paper_batches
        ({_SCOPE},state,due,lease_until)""",
    f"""CREATE INDEX IF NOT EXISTS idx_paper_run ON research_paper_batches
        ({_SCOPE},run_id,snapshot,updated)""",
    f"""CREATE TABLE IF NOT EXISTS research_inquiry_branches (
        {_OWNER}, run_id TEXT NOT NULL, position INTEGER NOT NULL, branch TEXT NOT NULL,
        batch_id TEXT NOT NULL, operation TEXT NOT NULL, snapshot TEXT NOT NULL, binding TEXT NOT NULL,
        dependencies TEXT NOT NULL, required INTEGER NOT NULL, deadline REAL NOT NULL,
        claim TEXT NOT NULL DEFAULT '', lease_until REAL NOT NULL DEFAULT 0, state TEXT NOT NULL,
        result TEXT NOT NULL DEFAULT '{{}}', request_id TEXT NOT NULL DEFAULT '', updated REAL NOT NULL,
        PRIMARY KEY({_SCOPE},run_id,position,batch_id,branch), UNIQUE({_SCOPE},operation),
        FOREIGN KEY({_SCOPE},batch_id) REFERENCES research_paper_batches({_SCOPE},batch_id) ON DELETE CASCADE)""",
    f"""CREATE INDEX IF NOT EXISTS idx_branch_claim ON research_inquiry_branches
        ({_SCOPE},state,deadline,lease_until)""",
    f"""CREATE TABLE IF NOT EXISTS research_report_exports (
        {_OWNER}, pack_id TEXT NOT NULL, question_id TEXT NOT NULL, binding TEXT NOT NULL,
        operation TEXT NOT NULL, created REAL NOT NULL,
        PRIMARY KEY({_SCOPE},pack_id), UNIQUE({_SCOPE},operation))""",
)


def upgrade(conn: sqlite3.Connection, version: int) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        columns = {r[1] for r in conn.execute("PRAGMA table_info(research_continuations)")}
        for name, definition in _POLICY.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE research_continuations ADD COLUMN {name} {definition}")
        if version >= 35:
            reviews = {r[1] for r in conn.execute("PRAGMA table_info(research_finding_reviews)")}
            if "follow_up_json" not in reviews:
                conn.execute("ALTER TABLE research_finding_reviews ADD COLUMN follow_up_json TEXT NOT NULL DEFAULT '{}'")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_finding_follow_up ON research_finding_reviews "
                         "(tenant_id, user_id, workspace_id, research_id) WHERE follow_up_json != '{}'")
        for since, statements in ((28, _DDL), (29, _REVIEW_DDL), (30, _HISTORY_DDL),
                                  (31, _FOLLOW_DDL), (32, _JOB_DDL), (33, _INQUIRY_DDL),
                                  (34, _INVESTIGATION_DDL)):
            if version >= since:
                for sql in statements:
                    conn.execute(sql)
        if conn.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("研究库存在失联引用，请先核对快照")
        conn.execute(
            "INSERT INTO research_schema_meta(key,value) VALUES('schema_version',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(version),),
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
