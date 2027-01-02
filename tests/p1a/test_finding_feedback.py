"""Human-only decisions, immutable version checks and recovery on a disposable journal."""
import asyncio
import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace

import pytest

from tcode_agent.evidence import EvidenceStore, build_evidence_record
from tcode_agent.evidence.assets import check_assets
from tcode_agent.harness.model.research_sections import finding_instructions, finding_passage
from tcode_agent.harness.turn.preparation import prepare_tools
from tcode_agent.harness.turn.response import _restrict_calls
from tcode_agent.research import ResearchTopicStore, finding_feedback as feedback
from tcode_agent.research.finding_reviews import FindingReviews, ReviewConflict
from tcode_agent.research.knowledge import ResearchKnowledgeManager
from tcode_agent.research.models import canonical_json
from tcode_agent.research.schema import initialize_schema, schema_version
from tcode_agent.types import Message

LINES = ["id,range,n", "A,past,3", "B,weekly,unknown", "C,next,1"]


@pytest.fixture
def journal(home, monkeypatch):
    for flag in ("ENABLED", "ATTRIBUTION_ENABLED", "TOPICS_ENABLED", "EPISODES_ENABLED", "KNOWLEDGE_LINKS_ENABLED"):
        monkeypatch.setenv("TCODE_RESEARCH_" + flag, "1")
    for flag in ("BACKGROUND_INDEX", "SEMANTIC_SEARCH"):
        monkeypatch.setenv("TCODE_EVIDENCE_" + flag, "0")
    scope = dict(tenant_id="lab", user_id="owner", workspace_id="weekly")
    workdir = home / "weekly"
    workdir.mkdir()
    owner = dict(**scope, workdir=str(workdir))
    project, _ = ResearchTopicStore.ensure_project(title="Weekly", research_id="study", **owner)
    reviews = FindingReviews(project.research_id, ResearchKnowledgeManager(**owner))
    session = SimpleNamespace(**owner, id="session", metadata={"mode": "research", "research_id": "study"}, messages=[])
    with closing(reviews._connect()) as db, db:
        db.execute(
            "INSERT INTO research_findings(finding_id,schema_version,tenant_id,user_id,workspace_id,research_id,"
            "statement,provenance,evidence_ids_json,created_by,created_at,updated_at,idempotency_key) "
            "VALUES ('trend',1,?,?,?,?,'long-term trend','user_stated','[\"table\"]','owner','','','weekly')",
            reviews.scope)
    def publish(lines=LINES, status="active", locator="weekly.csv"):
        item = build_evidence_record(evidence_id="table", title="Table", source_type="user",
                                     source_id="weekly", content="\n".join(lines), locator=locator,
                                     workdir=reviews.workdir, defer_embedding=True)
        item.status = status
        EvidenceStore.save([item], workdir=reviews.workdir)
        return item.source_version

    version = publish()

    def record(link=True, expected="", decision="revise", current=version):
        return reviews.record("trend", finding_revision=1, statement_excerpt="long-term trend",
                              source_key="evidence:table", source_version=current, relation="context_only",
                              decision=decision, reason="verify", expected_review_id=expected,
                              request_session_id=session.id if link else "", source_line=3 if link else 0)["review_id"]

    def pending(who=session, request_id=""):
        return feedback.pending_requests([who], reviews.manager.settings, {who.id: request_id})

    return SimpleNamespace(reviews=reviews, s=session, publish=publish, record=record, pending=pending, version=version)


def send(journal, rid):
    data = dict(schema="finding-feedback.v1", session_id=journal.s.id, research_id="study",
                review_id=rid, workspace_id="weekly", source_version=journal.version, revision=1,
                comments=[{"id": "C1", "comment": "scope"}, {"id": "C2", "comment": "sample size"}])
    raw = "\n" + feedback.MARKER + "2 条\n" + canonical_json(data) + "\n:::"
    assert feedback.parse_feedback("普通对话提及 [C1] 已修改") is None
    assert feedback.parse_feedback(raw) == data
    for bad in (raw + raw, raw.replace("C2", "C1"), raw[:-2]):
        with pytest.raises(ValueError):
            feedback.parse_feedback(bad)
    passage = feedback.admit(journal.reviews, journal.s, data, "user-msg", "request")
    assert passage["依据"] == LINES[2] and passage["表头"] == LINES[0]
    with pytest.raises(ReviewConflict):
        feedback.admit(journal.reviews, journal.s, data, "retry", "retry")
    journal.s.messages.append(Message(role="user", content=raw, id="user-msg"))


def test_v34_upgrade_scope_and_changed_sources(journal, monkeypatch):
    j = journal
    old = j.record(False)
    with closing(j.reviews._connect()) as db:
        db.execute("DROP INDEX idx_finding_follow_up")
        db.execute("ALTER TABLE research_finding_reviews DROP COLUMN follow_up_json")
        db.execute("UPDATE research_schema_meta SET value='34' WHERE key='schema_version'")
        assert j.pending()["finding_requests"] == [] and schema_version(db) == 34
        initialize_schema(db)
        initialize_schema(db)
        assert schema_version(db) >= 35
        assert db.execute("SELECT review_id,follow_up_json FROM research_finding_reviews").fetchone()[:] == (old, "{}")
    assert "follow_up" not in j.reviews.list()["reviews"][0]
    with pytest.raises(ValueError):
        j.record(expected=old, decision="keep")
    rid = j.record(expected=old)
    other = SimpleNamespace(**vars(j.s))
    for key, value in (("id", "foreign"), ("workspace_id", "elsewhere"), ("user_id", "other"),
                       ("tenant_id", "other"), ("metadata", {"mode": "research", "research_id": "elsewhere"})):
        assert not j.pending(SimpleNamespace(**{**vars(j.s), key: value}))["finding_requests"]
    other.id = "foreign"
    with pytest.raises(LookupError):
        feedback.detail(j.reviews, other, rid)
    j.publish([LINES[i] for i in (0, 2, 3, 1)])
    found = feedback.detail(j.reviews, j.s, rid)
    assert found["source"]["line"] == 2 and found["source"]["content"] == LINES[2]
    assert found["source_version"] == j.version != found["source"]["version"]
    for changed in (dict(lines=LINES + [LINES[2]]), dict(lines=LINES[:-1] + ["new,weekly,8"]),
                    dict(lines=["new,range,n"] + LINES[1:]), dict(status="retracted"), dict(locator="elsewhere")):
        version = j.publish(**changed)
        blocked = feedback.detail(j.reviews, j.s, rid)
        assert blocked["notice"] and "source" not in blocked
        with pytest.raises(ReviewConflict):
            send(j, rid)
        if "lines" in changed and len(changed["lines"]) == 5:
            with pytest.raises(ReviewConflict):
                j.record(expected=rid, current=version)
    assert j.pending()["finding_requests"][0]["revision"] == 1
    feedback.decide(j.reviews, j.s, rid, revision=1, action="withdraw")
    assert not j.pending()["finding_requests"]
    monkeypatch.setattr(feedback.ResearchEventStore, "read_connection", lambda *a, **kw: (_ for _ in ()).throw(OSError()))
    assert not j.pending()["finding_requests_complete"]


def test_reply_binding_and_concurrent_human_decisions(journal):
    j = journal
    rid = j.record()
    send(j, rid)
    def detail():
        return feedback.detail(j.reviews, j.s, rid)

    assert j.pending(request_id="request")["finding_requests"][0]["running"]
    summary = j.pending(request_id="unrelated")["finding_requests"][0]
    assert not summary["running"] and summary["done"] == 0 and summary["total"] == 2
    assert not {"message_id", "statement_excerpt", "comments", "request_id"}.intersection(summary)
    assistant = Message(role="assistant", id="a", content="[C1] 已修改：仅本周", metadata={"native_chat_request_id": "else"})
    j.s.messages.append(assistant)
    assert not detail()["answer_id"]
    assistant.metadata["native_chat_request_id"] = "request"
    first = detail()
    assert first["comments"][0]["reply"] and not first["comments"][1]["reply"]
    assistant.content += "\n[C1] 已修改：另一版"
    assert not detail()["comments"][0]["reply"]

    def confirm(view, comment="C1", reason=""):
        return feedback.decide(j.reviews, j.s, rid, revision=view["revision"], action="confirm",
                               comment_id=comment, answer_id=view["answer_id"], answer_version=view["answer_version"],
                               reason=reason)
    with pytest.raises(ReviewConflict):
        confirm(first, reason="answer changed in place")
    assistant.content = "[C2] 需补充：缺少样本数\n[C1] 已修改（草案）：仅本周"
    j.s.messages.extend([Message(role="user", content="next", id="other"),
                         Message(role="assistant", content="[C2] 已修改：不能误认", id="later")])
    current = detail()
    assert current["answer_id"] == "a" and current["comments"][1]["reply"]["kind"] == "需补充"
    assert current["comments"][0]["reply"] == {"kind": "已修改", "text": "仅本周"}
    assert feedback._tagged_replies("[C1] 修订建议：仅本周")["C1"] == current["comments"][0]["reply"]
    assert not feedback._tagged_replies("[C1] 修订建议：范围\n[C1] 已修改：另一版")["C1"]
    assert not feedback._tagged_replies("[C1] 已修改（未核实）：缺少材料")["C1"]
    assert not feedback._tagged_replies("[C1] 已修改：范围\n[C1] 我还没处理")["C1"]
    with pytest.raises(ValueError, match="补充人工"):
        confirm(current, "C2")
    def submit(_):
        try:
            return confirm(current)["done"]
        except ReviewConflict:
            return "conflict"
    with ThreadPoolExecutor(2) as pool:
        assert set(pool.map(submit, range(2))) == {1, "conflict"}
    partial = detail()
    assert partial["done"] == 1 and not partial["closed"]
    assert not partial["comments"][1]["confirmation"]
    with pytest.raises(ReviewConflict):
        confirm(current, "C2", "stale")
    assert confirm(partial, "C2", "omit n") == {"done": 2, "total": 2}
    assert not j.pending()["finding_requests"]
    assert detail()["comments"][1]["confirmation"]["reason"] == "omit n"
    with closing(j.reviews._connect()) as db:
        assert db.execute("SELECT statement,current_revision FROM research_findings").fetchone()[:] == ("long-term trend", 1)
        state = db.execute("SELECT follow_up_json FROM research_finding_reviews").fetchone()[0]
    assert "sample size" not in state and "仅本周" not in state

    # A handoff keeps only a warning for the specific version, never the private reference.
    from tcode_agent.research.finding_reviews import add_review_advisories
    from tcode_agent.research.pack import ResearchPackRedactor

    owner = dict(tenant_id="lab", user_id="owner", workspace_id="weekly", workdir=j.reviews.workdir)
    saved = dict(research_id="study", finding_id="trend", current_revision=1, status="active")
    copies = [saved.copy(), dict(saved, current_revision=2), dict(saved, research_id="other")]
    add_review_advisories(copies, **dict(owner, user_id="other"))
    assert not any("review_advisory" in item for item in copies)
    add_review_advisories(copies, **owner)
    assert copies[0] == dict(saved, review_advisory="revise")
    assert all("review_advisory" not in item for item in copies[1:])
    raw = j.s.messages[0].content
    redactor = ResearchPackRedactor()
    for reference in (raw, raw[:-22], feedback.parse_feedback(raw)):
        portable = canonical_json(redactor.value({"preview": reference, "ordinary": "retained"}))
        assert "retained" in portable and rid not in portable and "comments" not in portable and "sample size" not in portable
    assert redactor.stats.categories["finding_feedback"] == 3
    preview = canonical_json({"scope": {"session_id": "private-session"}})
    for embedded in (preview, preview[:-2], canonical_json(preview)):
        assert "private-session" not in redactor.text(embedded)
    assert redactor.text("实验 session_id 字段说明") == "实验 session_id 字段说明"
    assistant.content = "[C1] 已修改：后来改写的版本"
    assert not detail()["comments"][0]["reply"] and detail()["done"] == 2
    j.s.messages[0].content = "replaced"
    assert "comments" not in detail()
    j.record(False, expected=rid, decision="keep")
    add_review_advisories([saved], **owner)
    assert "review_advisory" not in saved


def test_replaced_file_and_read_only_turn(journal):
    j = journal
    path = j.reviews.manager.workdir / "source.csv"
    path.write_text("\n".join(LINES))
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    item = build_evidence_record(
        evidence_id="table", title="Table", content=path.read_text(), locator="row 3", source_type="user",
        source_path=path.name, metadata={"asset_sha256": {path.name: digest}}, workdir=j.reviews.workdir,
        defer_embedding=True)
    EvidenceStore.save([item], workdir=j.reviews.workdir)
    j.version = item.source_version
    assert check_assets(item, workdir=j.reviews.workdir, verify=True)["verified_file_count"] == 1
    rid = j.record(current=j.version)
    before = path.stat()
    path.write_text(path.read_text().replace("weekly", "yearly"))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert path.stat().st_size == before.st_size and path.stat().st_mtime_ns == before.st_mtime_ns
    assert "source" not in feedback.detail(j.reviews, j.s, rid)
    with pytest.raises(ReviewConflict):
        send(j, rid)
    path.write_text("\n".join(LINES))
    send(j, rid)
    user = j.s.messages[-1]
    agent = object()
    turn = SimpleNamespace(engine=SimpleNamespace(agent=agent), user=user)
    step = SimpleNamespace()
    token = finding_passage.set((id(agent), user.id, {"row": LINES[2]}))
    try:
        assert LINES[2] in finding_instructions(agent, user)
        assert not finding_instructions(object(), user)
        assert not finding_instructions(agent, Message(role="user", id="next", content="follow-up"))
        asyncio.run(prepare_tools(turn, step, []))
        assert not step.tools
        reply = SimpleNamespace(calls=[{"function": {"name": "write"}}], content="")
        _restrict_calls(turn, step, reply)
        assert reply.partial and not reply.calls
    finally:
        finding_passage.reset(token)
    assert not finding_instructions(agent, user)
