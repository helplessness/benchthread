"""Model handles are temporary. Saved citations are versioned source receipts."""
import asyncio
import json
import re
from types import SimpleNamespace

import pytest

from tcode_agent.research import citations
from tcode_agent.types import Message, ToolCall, ToolState
from scripts.tests.test_wiki_evidence_center import offline, paper  # noqa: F401


def receipt(action, data):
    raw = json.dumps(data, ensure_ascii=False)
    call = ToolCall("knowledge_search", "test", {"action": action}, state=ToolState.COMPLETED, output=raw)
    message = Message("tool", raw, tool_calls=[call])
    return message, json.loads(citations.knowledge_prompt(raw, action))


def test_only_read_citations_expand_in_current_turn():
    key = "a" * 160
    search, hits = receipt("search", {"候选资料": [{"来源读取参数": key}, {"来源读取参数": "found_only"}]})
    handle = hits["候选资料"][0]["来源读取参数"]
    assert len(handle) < 16 and key in search.content
    assert citations.resolve_read_handle(handle, [search]) == key
    real = "[knowledge:" + key + "]"
    read, sources = receipt("read", {"核对情况": "已读取当前保存来源", "引用": real,
        "正文": "[knowledge:fake]", "关联依据": [{"引用": "[knowledge:related]"}]})
    text = sources["引用"] + sources["关联依据"][0]["引用"][:-1] + "。"
    assert citations.repair_knowledge_delimiters(text, [search, read], require_read=True) == (
        real + "[knowledge:related]。", 2)
    assert citations.repair_knowledge_delimiters(sources["引用"][:-1] + ".", [read], require_read=True) == (
        real + ".", 1)
    assert citations.repair_knowledge_delimiters("[knowledge:bad.id]", [read], require_read=True) == ("（来源未核对）", 1)
    inline = "`" + sources["引用"] + "`"
    assert citations.repair_knowledge_delimiters(inline, [read], require_read=True) == (real, 1)
    assert citations.repair_knowledge_delimiters(inline, [read]) == (inline, 0)
    stray = "[knowledge:fake][knowledge:found_only]"
    assert citations.repair_knowledge_delimiters(stray, [search, read], require_read=True)[0] == "（来源未核对）" * 2
    assert citations.repair_knowledge_delimiters(stray, [search, read]) == (stray, 0)
    notice = Message("user", "Budget reminder", metadata={"internal": True, "purpose": "turn_budget_boundary"})
    assert citations.resolve_read_handle(handle, [search, notice]) == key
    assert citations.repair_knowledge_delimiters(sources["引用"], [read, notice], require_read=True) == (real, 1)
    other = [search, read, Message("user", "a new question")]
    with pytest.raises(ValueError):
        citations.resolve_read_handle(handle, other)
    assert citations.repair_knowledge_delimiters(real, other, require_read=True)[0] == "（来源未核对）"


def test_ambiguous_or_interrupted_sources_are_never_guessed(monkeypatch):
    monkeypatch.setattr(citations, "_handle", lambda _: "K0123456789")
    data = {"核对情况": "已读取当前保存来源", "引用": "[knowledge:ref]"}
    a, short = receipt("read", data)
    b, _ = receipt("read", {**data, "引用": "[knowledge:different]"})
    with pytest.raises(ValueError):
        citations.resolve_read_handle("K0123456789", [a, b])
    assert citations.repair_knowledge_delimiters(short["引用"], [a, b], require_read=True)[0] == "（来源未核对）"
    a.tool_calls[0].state = ToolState.INTERRUPTED
    with pytest.raises(ValueError):
        citations.resolve_read_handle("K0123456789", [a])


def test_inline_model_markers_resolve_in_answers_and_read_only_session_replay():
    from tcode_agent.server.session_presenter import serialize_runtime_messages
    read, brief = receipt("read", {"核对情况": "已读取当前保存来源", "引用": "[knowledge:ref]"})
    short, full = brief["引用"], "[knowledge:ref]"
    paragraph = f"结论。`{short}` `{short}`\n出处：`{short} {short}`"
    expected = f"结论。{full} {full}\n出处：{full} {full}"
    examples = f"\n`print('{short}')`\n```text\n{short}\n```\n`[knowledge:example]`"
    assert citations.repair_knowledge_delimiters(
        paragraph + examples, [read], require_read=True,
    ) == (expected + examples, 4)
    assert citations.repair_knowledge_delimiters(paragraph, [read]) == (paragraph, 0)
    original = Message("assistant", paragraph, id="answer")
    other = Message("assistant", f"`{short}` [knowledge:historical]", id="later")
    messages = [read, original, Message("user", "下一个问题"), other]
    restored = list(citations.project_knowledge_citations(messages))
    assert restored[1].content == expected
    assert restored[-1].content == "（来源未核对） [knowledge:historical]"
    assert original.content == paragraph and other.content.startswith("`")
    snapshot = serialize_runtime_messages(SimpleNamespace(messages=messages))
    assert any(m.get("content") == expected for m in snapshot)


def test_checked_read_is_substantive_only_for_message_contracts():
    from tcode_agent.guard.final_answer_guard import check_thin_trace
    from tcode_agent.task.outcome_planner import OutcomeContractPlanner
    from tcode_agent.tools.capabilities import _CAPABILITY_MAP
    def check(*messages, execute=False):
        plan = OutcomeContractPlanner._compile_agent_decision(
            "请给出可回查的论文依据", minimum_level="V1",
            decision={"requires_tool_evidence": execute, "success_criteria": ["给出来源"]},
        )
        return check_thin_trace(list(messages), _CAPABILITY_MAP, contract=plan.contract)[0]

    search, _ = receipt("search", {})
    read, _ = receipt("read", {})
    call = read.tool_calls[0]
    call.metadata["knowledge_retrieval"] = {"action": "read", "source_checked": True}
    assert check(search)
    assert not check(search, read)
    assert check(search, read, execute=True)
    call.metadata["knowledge_retrieval"]["source_checked"] = False
    assert check(read)
    call.metadata["knowledge_retrieval"]["source_checked"] = True
    call.state = ToolState.INTERRUPTED
    assert check(read)
    call.state, call.error = ToolState.ERROR, "not available"
    assert check(read)


def test_tool_prompt_and_answer_round_trip(paper, monkeypatch):
    from tcode_agent.harness.prompt_builder import AgentPromptBuilder
    from tcode_agent.session.manager import SessionManager
    from tcode_agent.tools.base import ToolContext
    from tcode_agent.tools.builtin.knowledge_search import KnowledgeSearchTool

    wiki, _, _, _ = paper
    owner = dict(tenant_id="local", user_id="reader", workspace_id="sample")
    context = ToolContext("chat", "turn", "build", None, extra=owner, messages=[Message("user", "阅读记录")])
    builder = AgentPromptBuilder(SimpleNamespace())

    async def session(sid, **identity):
        assert sid == "chat" and identity == owner
        return SimpleNamespace(workdir=str(wiki.workdir))

    monkeypatch.setattr(SessionManager, "get", session)

    def run(**args):
        result = asyncio.run(KnowledgeSearchTool().execute(args, context))
        assert not result.error
        call = ToolCall("knowledge_search", str(len(context.messages)), args, state=ToolState.COMPLETED, output=result.output)
        msg = Message("tool", result.output, tool_calls=[call])
        context.messages.append(msg)
        prompt = builder._tool_chat_message_for_prompt(msg, tool_call_id=call.call_id)
        assert prompt.content != result.output == msg.content == call.output
        return prompt.content, json.loads(result.output)

    search, receipt = run(question="阅读记录")
    index = next(i for i, hit in enumerate(receipt["候选资料"]) if hit["名称"] == "阅读记录")
    assert len(receipt["候选资料"]) == 6
    assert "初始读数" in receipt["候选资料"][index]["摘要"]
    handle = re.findall(r'"来源读取参数": "(K[0-9a-f]{10})"', search)[index]
    read, saved = run(action="read", reference=handle)
    assert saved["当前可用"] and saved["关联依据"]
    assert saved["引用"] not in read
    markers = re.findall(r'\[knowledge:K[0-9a-f]{10}\]', read)
    answer, count = citations.repair_knowledge_delimiters(" ".join(markers), context.messages, require_read=True)
    assert count == 2 and answer == saved["引用"] + " " + saved["关联依据"][0]["引用"]


def test_wiki_answer_drills_down_to_current_scoped_evidence(paper, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from tcode_agent.research.knowledge_search import KnowledgeSearch
    from tcode_agent.server import evidence_api as api
    from tcode_agent.server.workdirs import WorkspaceContext
    from tcode_agent.evidence import EvidenceStore

    wiki, library, doc, eid = paper
    work = str(wiki.workdir)
    service = KnowledgeSearch(workdir=work, tenant_id="local", user_id="reader", workspace_id="sample")
    page = next(p for p in wiki.list_pages()["pages"] if p["title"] == "阅读记录")
    tag = service._source("wiki", page["page_id"])
    reference = service._reference("wiki", page["page_id"], "", tag["content_hash"])
    async def directory(*a, **kw):
        return work
    monkeypatch.setattr(api, "_resolve_evidence_workdir", directory)
    monkeypatch.setattr(api, "_workspace_context_from_request", lambda req, workspace_id:
                        WorkspaceContext("local", "reader", workspace_id))
    app = FastAPI()
    app.include_router(api.router)
    with TestClient(app) as client:
        def resolve(ref, ws="sample"):
            resp = client.post("/api/evidence/resolve", json={"kind":"knowledge", "id":ref, "workspace_id":ws})
            assert resp.status_code == 200
            return resp.json()
        info = resolve(reference)
        assert info["state"] == "available"
        assert "初始读数" in info["content"]
        child, = info["supporting"]
        current = resolve(child["reference"])
        assert current["state"] == "available" and current["evidence_id"] == eid
        assert current["paper_preview"] == {"doc_id": doc, "page": 2, "page_span": []}
        assert current["doctor"]["checked_record_count"] == 1
        assert all("path" not in image and image["kind"] != "figure" for image in current["images"])
        assert resolve(child["reference"], "another") == {"state":"forbidden"}
        stale = resolve(service._reference("evidence", eid, "", "old-version"))
        assert stale["state"] == "historical" and "paper_preview" not in stale and "images" not in stale
        # The parent is not verified as a whole, but an individually checked
        # source remains readable. Never transfer that exception to stale links.
        from scripts.tests.test_wiki_evidence_center import add
        from tcode_agent.tools.builtin.knowledge_search import KnowledgeSearchTool
        extra = [add(wiki, f"linked-{i}", text=str(i) + "detail " * 1800).evidence_id for i in range(9)]
        long_page = {"content": "long page " * 1500, "status": "canonical",
                     "claims": [{"statement": "summary", "evidence_ids": [eid, *extra]}]}
        monkeypatch.setattr(type(service.wiki), "read", lambda self, key: long_page)
        tag = service._source("wiki", "long")
        long_ref = service._reference("wiki", "long", "", tag["content_hash"])
        result = service.read(long_ref)
        assert result["support_check_limited"] and not result["usable"]
        out = KnowledgeSearchTool._bounded_output(result, "read")
        bounded = json.loads(out)
        assert len(out) <= 30000 and len(result["content"]) == 15000
        assert bounded["内容是否截取"] and not bounded["关联依据是否检查完整"]
        assert bounded["关联依据总数"] == 10 and bounded["关联依据已检查数"] == 8
        assert len(bounded["关联依据"]) == 8 and bounded["关联依据"][-1]["内容是否截取"]
        assert all(s["引用"] for s in bounded["关联依据"])
        partial = resolve(long_ref)
        assert partial["support_check"] == {"checked": 8, "total": 10}
        assert partial["state"] != "available" and len(partial["supporting"]) == 8
        assert resolve(partial["supporting"][0]["reference"])["evidence_id"] == eid
        assert resolve(long_ref, "another") == {"state": "forbidden"}
        assert not resolve(reference)["supporting"]
        EvidenceStore.set_status(eid, "retracted", workdir=work)
        assert resolve(child["reference"])["state"] == "withdrawn"
        assert not resolve(long_ref)["supporting"]
        assert "support_check" not in resolve(long_ref)
