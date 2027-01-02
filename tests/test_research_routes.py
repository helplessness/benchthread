"""No URL discovery or external providers. Exercise the workspace's real route policy."""
import asyncio
from types import SimpleNamespace

import pytest

from tcode_agent.harness.turn.policy import _goal_alternative_tools
from tcode_agent.mcp.manager_auto import MCPManager as manager
from tcode_agent.mcp.research_roles import bindings, source_stamp
from tcode_agent.research import paper_requests
from tcode_agent.research.decision_store import Conflict
from tcode_agent.runtime.goal_evidence import verified_repair_sources
from tcode_agent.runtime.goal_source_followup import followup_call_allowed, source_followup_plan
from tcode_agent.runtime.source_receipts import observed_source_records
from tcode_agent.runtime.workspace_registry import registry_workspace
from tcode_agent.server import research_papers as wire
from tcode_agent.types import Message, ToolCall, ToolState


@pytest.fixture
def index(tmp_path):
    s = SimpleNamespace(scope="scope", workdir=tmp_path, owner=("tenant", "reader"))
    with registry_workspace(tmp_path):
        terms = {"research_limit": {}, "research_tariff": {"const": wire.PRICE}, "sources": {}}
        server = "user_catalog_42"
        client = SimpleNamespace(
            url="https://fixtures.invalid/mcp", session=SimpleNamespace(closed=False), extra_headers={},
            tools=[{"name": name, "inputSchema": {"properties": {**terms, **extra}}} for name, extra in (
                ("query_now", {"query": {}, "max_results": {}}),
                ("get_row", {"doi": {}, "pmid": {}, "relation": {}}),
            )],
        )
        cfg = dict(enabled=True, invocation_mode="direct", url=client.url, research_sources=["crossref"],
                   research_operations={"search": "query_now", "resolve": "get_row"})
        try:
            manager._server_configs = {server: cfg}
            manager._server_sources = {server: str(tmp_path / "mcp.json")}
            manager._clients = {server: client}
            manager._initialized = True
            yield s, server, cfg, client
        finally:
            manager._workspace_states.pop(str(tmp_path.resolve()), None)


def test_names_are_not_authority_and_receipts_survive_disconnect(index):
    s, server, cfg, client = index
    name = f"mcp_{server}_query_now"
    tool = SimpleNamespace(name=name, provider_id=f"mcp:{server}")
    assert _goal_alternative_tools([tool], set(), {}) == {name}
    assert _goal_alternative_tools([tool], set(), {"scope": "supplied_only"}) == set()
    tool.provider_id = "mcp:user"
    assert not _goal_alternative_tools([tool], set(), {})
    paper = {"title": "Two clocks", "doi": "10.1234/test", "abstract": "Both clocks agree on the observed duration."}
    body = {"ok": True, "papers": [paper]}
    meta = {"structuredContent": body, **source_stamp(server, "query_now")}
    call = ToolCall(name, "a", {}, ToolState.COMPLETED, metadata=meta)
    messages = [Message(role="tool", content=str(body), tool_calls=[call])]
    hints = [{"quote": paper["abstract"], "call_id": "a"}]
    assert observed_source_records(call)[0]["level"] == "abstract"
    assert verified_repair_sources(hints, messages) == hints
    assert not verified_repair_sources([{"quote": "Both clocks agree", "call_id": "a"}], messages)
    manager._clients.clear()
    assert not wire.routes(s) and not bindings()
    assert verified_repair_sources(hints, messages) == hints
    for change in ({"isError": True}, {"raw_mcp_result": {"isError": True}},
                   source_stamp(server, "query_now"), {"synthetic": True}):
        call.metadata = {**meta, **change}
        assert not observed_source_records(call)
        assert not verified_repair_sources(hints, messages)
    call.tool_name = "mcp_paper-search-mcp_search_papers"
    call.metadata = {**meta, **source_stamp("paper-search-mcp", "search_papers")}
    assert not observed_source_records(call)


def test_followup_requires_a_unique_live_binding(index):
    s, server, cfg, client = index
    def plan():
        return source_followup_plan([], "", tool_names=set(bindings()), pins={("doi", "10.1234/test")})
    row = plan()[0]
    assert row["routes"] == [f"mcp_{server}_get_row"]
    call = SimpleNamespace(tool_name=row["routes"][0], arguments={"doi": "10.1234/test"})
    assert followup_call_allowed(call, [row])
    assert not followup_call_allowed(call, [row], user_supplied_only=True)
    manager._clients["other"] = client
    manager._server_configs["other"] = cfg
    assert not plan()
    assert not paper_requests.proposal(s, next(iter(paper_requests.facts.TOPICS)), "metadata", [], 5)
    cfg["research_operations"] = {}
    assert not bindings() and not followup_call_allowed(call, [row])


def test_bounded_routes_pin_schema_identity_and_owner(index):
    s, server, cfg, client = index
    route = wire.routes(s)[server]
    assert route["operations"] == {"search": "query_now", "resolve": "get_row"}
    assert route["sources"] == ["crossref"]
    client.tools[0]["inputSchema"]["description"] = "new version"
    with pytest.raises(Conflict):
        wire._require(s, route)
    route = wire.routes(s)[server]
    args = dict(research_tariff=wire.PRICE, research_limit=1, sources=["crossref"])
    for change in ({"research_limit": True}, {"research_limit": 3}, {"sources": ["openalex"]},
                   {"sources": ["crossref", "crossref"]}, {"research_tariff": "changed"}):
        with pytest.raises(Conflict):
            asyncio.run(wire.call(s, route, "query_now", {**args, **change}))
    with pytest.raises(Conflict):
        asyncio.run(wire.call(s, route, "unregistered", args))
    for change in ({"enabled": False}, {"invocation_mode": "async"}, {"url": "https://other.invalid/mcp"},
                   {"personal_artifact_owner": ["tenant", "someone"]}, {"research_sources": []},
                   {"research_operations": {"search": "query_now", "resolve": "query_now"}}):
        manager._server_configs[server] = {**cfg, **change}
        assert not wire.routes(s)
    manager._server_configs[server] = cfg
    manager._server_sources[server] = "plugin:spoof"
    assert not wire.routes(s) and not bindings()
    manager._server_sources[server] = "mcp.json"
    client.tools[0]["inputSchema"]["properties"]["research_tariff"] = {"const": "different"}
    assert not wire.routes(s)


def test_generic_final_review_does_not_apply_a_single_paper_schema(monkeypatch):
    from tcode_agent.harness.turn.verification import check_final_answer_guards
    monkeypatch.setenv("TCODE_FINAL_ANSWER_GUARD", "true")
    answer = '{"kinetics_records": [], "warnings": ["Table 3", "Table 4"]}'
    reply = Message(role="assistant", content=answer)
    events = []
    engine = SimpleNamespace(agent=SimpleNamespace(messages=[]),
                             _append_session_event=lambda *a, **k: events.append(a))
    asyncio.run(check_final_answer_guards(engine, reply, turn_start_index=0,
                                          turn_id="turn", user_message_id="user", iteration=1))
    assert reply.content == answer and not events
    assert "validation_warnings" not in (reply.metadata or {})
