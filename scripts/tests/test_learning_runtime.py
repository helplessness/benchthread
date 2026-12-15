"""Workspace isolation, release controls, and the real native turn boundary."""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tcode_agent.learning.library import Conflict, Library, configure, tested_release
from tcode_agent.learning.manager import LearningManager as Learning
from tcode_agent.learning.runtime import (
    bind_turn,
    environment,
    shadow_report,
    start_study,
)
from tcode_agent.server import config_runtime_api as api
from tcode_agent.session.manager import SessionManager
from tcode_agent.session.store_sqlite import SessionSQLiteStore
from tcode_agent.types import AgentInfo, Message, ToolCall, ToolState


@pytest.fixture()
def workspace(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for key in ("WORKDIR", "CONFIG_ROOT"):
        monkeypatch.setenv("TCODE_" + key, str(tmp_path))
    monkeypatch.setattr("tcode_agent.skill.manager.SkillManager.catalog_snapshot",
                        lambda: {"snapshot_id": "catalog"})
    monkeypatch.setattr(SessionManager, "_sessions", {})
    monkeypatch.setattr(SessionManager, "_lock", None)
    session = NS(id="mine", tenant_id="tenant", user_id="alice", workspace_id="project",
                 workdir=str(tmp_path), metadata={"model": "A"}, messages=[])
    agent = NS(workdir=session.workdir, session_id=session.id, _existing_session=session,
               agent_info=AgentInfo(name="build"), messages=session.messages)
    return session, agent, Library(session)


def activate(lib, mode="auto"):
    prefs = configure(lib.owner["tenant_id"], lib.owner["user_id"], mode, lib.preference()["revision"])
    return lib.effective(lib.read(), prefs)


def test_authenticated_endpoint_is_strict_and_bound_to_a_live_session(workspace, monkeypatch):
    session, _, lib = workspace
    current = NS(tenant_id=session.tenant_id, user_id=session.user_id)
    monkeypatch.setattr(api, "require_current_user", lambda req: current)
    monkeypatch.setattr(SessionManager, "is_archived_session", lambda s: s.metadata.get("archived"))

    async def get(sid, **scope):
        return session if sid == session.id and all(getattr(session, k) == v for k, v in scope.items()) else None

    monkeypatch.setattr(SessionManager, "get", get)
    monkeypatch.setattr("tcode_agent.learning.manager.ensure_vector_index",
                        lambda *a, **kw: pytest.fail("offline review cannot call embeddings"))
    app = FastAPI()
    app.include_router(api.router)
    url = "/api/config/learning/improvements"
    params = {"session_id": session.id, "workspace_id": session.workspace_id}
    change = {"action": "evaluate", "revision": 0}
    with TestClient(app) as client:
        assert client.get(url).status_code == 422
        assert not client.get(url, params=params).json()["effective_active"] and not lib.path.exists()
        assert client.post(url, params=params, json=change).status_code == 405
        for k in ("session_id", "workspace_id"):
            assert client.get(url, params={**params, k: "other"}).status_code == 404
        current.user_id = "other"
        assert client.get(url, params=params).status_code == 404
        current.user_id = "alice"
        session.metadata["archived"] = True
        assert client.get(url, params=params).status_code == 404
        session.metadata.clear()
        state = activate(lib)
        result = client.get(url, params=params).json()
        assert result["revision"] == 1 and result["effective_active"] == state["active"]
        assert not result["reasoning"]["recent"] and "shadow" not in result
        assert session.workdir not in json.dumps(result)
        monkeypatch.setenv("TCODE_LEARNING_ENABLED", "0")
        paused = client.get(url, params=params).json()
        assert not paused["enabled"] and not paused["effective_active"]
        assert not lib.path.exists()


def test_account_rsi_needs_no_session_and_never_accepts_owner_or_policy_from_client(workspace, monkeypatch):
    from tcode_agent.agui.auth import APIKeyPrincipal

    session, _, lib = workspace
    user = NS(user_id=session.user_id, tenant_id=session.tenant_id)
    monkeypatch.setattr(api, "require_current_user", lambda req: user)
    app = FastAPI()
    app.include_router(api.router)
    url = "/api/config/rsi"
    key = None

    @app.middleware("http")
    async def identity(request, call_next):
        request.state.agui_api_key = key
        return await call_next(request)

    with TestClient(app) as client:
        empty = {"revision": 0, "mode": "off", "history": [], "release": ""}
        assert client.get(url).json() == empty
        change = {"revision": 0, "mode": "auto"}
        for bad in ({"revision": True}, {"revision": -1}, {"tenant_id": "x"}, {"user_id": "bob"},
                    {"mode": "model"}, {"scope": "all"}, {"release": "abc"}, {"policy": {}}):
            assert client.put(url, json={**change, **bad}).status_code == 422
        assert client.get(url).json() == empty
        key = APIKeyPrincipal("id", user, frozenset(), frozenset(), frozenset(), 1)
        assert client.put(url, json=change).status_code == 403
        assert client.get(url).status_code == 403
        assert client.get("/api/config/learning/improvements?session_id=mine&workspace_id=project").status_code == 403
        key = None
        result = client.put(url, json=change).json()
        assert result["mode"] == "auto" and result["revision"] == 1
        assert result["report"]["eligible"] and result["release"] == tested_release()[0]
        assert client.put(url, json=change).status_code == 409
        assert session.workdir not in json.dumps(result)
        user.user_id = "bob"
        assert client.get(url).json() == empty
        user.user_id, user.tenant_id = session.user_id, "other"
        assert client.get(url).json() == empty
        user.tenant_id = session.tenant_id
        assert client.get(url).json() == result
        assert not lib.path.exists()


def test_rsi_same_account_separate_workspaces_no_cross_learning_or_stale_writes(workspace, tmp_path, monkeypatch):
    session, agent, lib = workspace
    second = NS(**{**vars(session), "id": "two", "workspace_id": "second", "workdir": str(tmp_path / "two")})
    other = NS(**{**vars(agent), "workdir": second.workdir, "_existing_session": second})
    assert not start_study(agent, session, "核验交接单")
    pref = configure(session.tenant_id, session.user_id, "auto", 0)
    first = start_study(agent, session, "核验交接单")
    next_one = start_study(other, second, "核验交接单")
    assert first.version == next_one.version == pref["release"]
    assert not first.shadow and first.library.path != next_one.library.path
    receipt = {"key": "x", "tokens": 30, "ms": 90, "decision": "declined"}
    lib.record_shared_review(first.state, receipt)
    assert len(lib.read()["review_costs"]) == 1 and not next_one.library.read().get("review_costs")
    configure(session.tenant_id, session.user_id, "observe", 1)
    shadow = start_study(agent, session, "核验交接单")
    shadow.start = "u"
    assert shadow.shadow and not shadow.guidance([Message(id="u", role="user", content=shadow.objective)])
    assert shadow.differences and not shadow.delivered and not lib.current(first.state)
    with pytest.raises(Conflict):
        lib.record_shared_review(first.state, {**receipt, "key": "too-late"})
    assert len(lib.read()["review_costs"]) == 1
    monkeypatch.setenv("TCODE_LEARNING_ENABLED", "0")
    assert not start_study(other, second, "核验交接单", goal=True)
    monkeypatch.delenv("TCODE_LEARNING_ENABLED")
    configure(session.tenant_id, session.user_id, "off", 2)
    assert not start_study(agent, session, "核验交接单", goal=True)
    assert not start_study(other, second, "核验交接单")
    assert len(lib.read()["review_costs"]) == 1


def test_rsi_revision_concurrent_writes_and_failed_recheck_preserve_last_choice(workspace, monkeypatch):
    session, _, lib = workspace

    def save(mode):
        try:
            return configure(session.tenant_id, session.user_id, mode, 0)
        except ValueError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(save, ("observe", "auto")))
    current = lib.preference()
    assert responses.count(None) == 1 and current in responses and current["revision"] == 1
    monkeypatch.setattr("tcode_agent.learning.library.experiment", lambda *args: {"eligible": False})
    with pytest.raises(Conflict, match="复验"):
        configure(session.tenant_id, session.user_id, "auto", 1)
    assert lib.preference() == current
    assert configure(session.tenant_id, session.user_id, "off", 1)["mode"] == "off"


def test_rsi_does_not_destroy_or_silently_reactivate_older_manual_release(workspace, monkeypatch):
    session, agent, lib = workspace
    from tcode_agent.learning.observations import digest

    previous = lib.read()
    _, report = tested_release()
    old_id = "a" * 32
    row = {"id": old_id, "report": report, "state": "approved", "parent": "",
           "checksum": digest([lib.key, old_id, "", report])}
    previous.update(revision=2, versions=[row], active=old_id, scope="all")
    lib.path.parent.mkdir(parents=True, exist_ok=True)
    lib._save(previous)
    assert not start_study(agent, session, "check")
    monkeypatch.setattr(api, "require_current_user", lambda req: session)
    monkeypatch.setattr(api, "_owned_session", AsyncMock(return_value=session))
    monkeypatch.setattr(SessionManager, "is_archived_session", lambda s: False)
    app = FastAPI()
    app.include_router(api.router)
    url = "/api/config/learning/improvements?session_id=mine&workspace_id=project"
    with TestClient(app) as client:
        assert not client.get(url).json()["effective_active"]
        pref = configure(session.tenant_id, session.user_id, "observe", 0)
        record = client.get(url).json()
        assert record["revision"] == 1 and record["effective_active"] == pref["release"]
        assert record["shadow"]["turns"] == 0 and "reasoning" not in record
        assert client.post(url, json={"action": "evaluate", "revision": previous["revision"]}).status_code == 405
        configure(session.tenant_id, session.user_id, "off", 1)
        assert not client.get(url).json()["effective_active"] and not start_study(agent, session, "check")
        assert lib.read() == previous


def test_stable_environment_does_not_confuse_task_ids_with_configuration(workspace, monkeypatch):
    session, agent, _ = workspace
    session.metadata.update(config_snapshot_id="temporary-a", config_fingerprint="f1")
    first = environment(agent, session)
    session.metadata.update(config_snapshot_id="temporary-b")
    assert first and environment(agent, session) == first
    for key in ("model", "config_fingerprint"):
        saved = session.metadata[key]
        session.metadata[key] = "other"
        assert environment(agent, session) != first
        session.metadata[key] = saved
    agent._execution_profile = "read-only"
    assert environment(agent, session) != first
    agent._execution_profile = None
    monkeypatch.setattr("tcode_agent.skill.manager.SkillManager.catalog_snapshot",
                        lambda: {"snapshot_id": "new-catalog"})
    assert environment(agent, session) != first


def test_unified_scope_new_instruction_and_real_off_switch(workspace, tmp_path):
    session, agent, lib = workspace
    prompt = Message("user", "请核对文献", id="request")
    assert not start_study(agent, session, prompt.content)
    state = activate(lib)
    assert start_study(agent, session, prompt.content).version == state["active"]
    assert start_study(agent, session, prompt.content, goal=True).version == state["active"]
    for meta in ({"internal": True}, {"async_completion_receipt": True}, {"subtask_resume_origin": "x"}):
        bind_turn(agent, session, replace(prompt, metadata=meta), in_goal=False, supplied_contract=None)
        assert agent._improvement is None
    bind_turn(agent, session, prompt, in_goal=False, supplied_contract=object())
    assert not agent._improvement
    bind_turn(agent, session, prompt, in_goal=False, supplied_contract=None)
    study = agent._improvement
    assert "缺少支持" in study.guidance([prompt])
    assert not study.guidance([prompt, Message("user", "别继续了", id="new")])
    assert not study.guidance([])
    (tmp_path / "tcode.json").write_text('{"learning":{"enabled":false}}')
    assert not start_study(agent, session, prompt.content, goal=True)
    assert not start_study(agent, session, prompt.content)
    (tmp_path / "tcode.json").write_text("{}")
    lib.path.parent.mkdir(exist_ok=True, parents=True)
    lib.path.write_text("broken")
    bind_turn(agent, session, prompt, in_goal=False, supplied_contract=None)
    assert agent._improvement is None and lib.path.read_text() == "broken"


def skill_rows(second="检查引用"):
    return [{"name": "links", "route_decision": "clarify", "trigger_keywords": ["引用"]},
            {"name": "papers", "route_decision": "clarify", "trigger_keywords": [second]}]


def _tool(tool, name, **meta):
    return Message("tool", "original data", [ToolCall(tool, name, {"name": name},
                                                     state=ToolState.COMPLETED, metadata=meta)])


def test_procedures_distinguish_depth_even_when_source_url_is_identical(workspace, monkeypatch):
    from tcode_agent.learning.feedback import before_request
    from tcode_agent.providers.base import ChatMessage

    session, agent, lib = workspace
    activate(lib)
    url = "https://example.org/private-path"
    user = Message("user", f"核对文献 {url}", id="u")
    study = start_study(agent, session, user.content)
    study.start = user.id
    receipt = _tool("webfetch", "x", observed_source_url=url, observed_source_levels=["abstract", "body"])
    text = study.guidance([user, receipt])
    assert "正文片段" in text and "用户指定" in text and "逐条" in text and "第 1" not in text
    assert url not in text and "original data" not in text
    failed = _tool("webfetch", "y", observed_source_url=url, observed_source_levels=["body"], isError=True)
    text = study.guidance([user, failed])
    assert "尚未全部匹配" in text and "正文片段" not in text
    # Recovery advice is chosen at request time, after source checks.
    agent._improvement = study
    agent.messages = [user, failed]
    monkeypatch.setattr(SessionManager, "get", AsyncMock(return_value=session))
    visible = [ChatMessage("system", text), ChatMessage("user", user.content)]
    assert asyncio.run(before_request(agent, visible, 4096)) is study
    assert "定位上次失败" in visible[0].content and "正文片段" not in visible[0].content


def test_wiki_locator_is_not_a_read_and_degraded_sources_cannot_be_upgraded(workspace):
    session, agent, lib = workspace
    activate(lib)
    session.metadata["wiki_context"] = {"schema": "tcode.wiki-chat-context.v1",
                                            "page": {"page_id": "x", "source_id": "shared", "title": "PRIVATE"}}
    user = Message("user", "这个页面的结论有什么依据", id="user")
    study = start_study(agent, session, user.content)
    study.start = user.id
    valid = {"effective_support_status": "supported", "evidence_state": "complete",
                 "source_anchors": [{"page": 8}], "statement": "PRIVATE"}

    def check(ident, **extra):
        receipt = _tool("paper_wiki_get_page", "read", page_id="x", source_id=ident, user_notes="PRIVATE", **extra)
        text = study.guidance([user, receipt])
        assert "PRIVATE" not in text
        return text

    assert "定位" in study.guidance([user])
    assert "定位" in check("other", claims=[valid])
    assert "定位" in check("shared", summary="PRIVATE")
    for change in ({"evidence_warnings": ["old"]}, {"effective_support_status": "stale"},
                   {"effective_support_status": "conflicting"}, {"source_anchors": []}):
        assert "证据缺口" in check("shared", claims=[valid, {**valid, **change}])
    assert "逐条核对结论与原始证据锚点" in check("shared", claims=[valid])
    assert "PRIVATE" not in str(study.record())


@pytest.mark.parametrize("request_text", ["DOI: 10.1000/abc", "PMID 1234", "https://doi.org/10.1000/abc"])
def test_named_source_must_be_an_exact_observed_record(workspace, request_text):
    session, agent, lib = workspace
    activate(lib)
    user = Message("user", "核验 " + request_text, id="u")
    study = start_study(agent, session, user.content)
    study.start = user.id
    other = _tool("webfetch", "x", observed_source_url="https://doi.org/10.1000/abc1",
                  observed_source_levels=["body"])
    assert "尚未全部匹配" in study.guidance([user, other])
    target = _tool("mcp_paper-search-mcp_search_papers", "y", structuredContent={"papers": [
        {"title": "exact", "doi": "10.1000/ABC", "pmid": "1234", "abstract": "only the abstract"}]})
    checks = study.guidance([user, other, target])
    assert "用户指定来源的摘要" in checks and "正文片段" not in checks


def test_order_is_only_a_suggestion_and_history_requires_distinct_verified_tasks(workspace, monkeypatch):
    session, agent, lib = workspace
    activate(lib)
    rows = skill_rows()
    primary = start_study(agent, session, "检查引用")
    assert primary.recommendations(rows)[0]["name"] == "papers"
    assert rows[0]["name"] == "links"
    for key in ("selected", "auto_load_eligible"):
        fixed = [{**rows[0], key: True}, rows[1]]
        assert primary.recommendations(fixed) == fixed

    def example(sid, **data):
        strategy = {"task": primary.inputs.task, "environment": primary.environment, "shadow": False}
        row = NS(session_id=sid, scope_kind="global", scope_key="global", updated_at="", id=sid,
                 success=True, toolchain=["skill"], execution={"strategy": {**strategy, **data}, "skills": ["papers"]})
        return row

    invalid = example("bad")
    invalid.success = False
    history = [example("one"), example("one"), example("two", shadow=True),
               example("three", environment="foreign"), example("four", task="other"),
               example(session.id), invalid]
    monkeypatch.setattr(Learning, "_load_reflections", lambda *args, **kw: history)
    tie = skill_rows("引用")
    assert start_study(agent, session, "检查引用").recommendations(tie) == tie
    history.append(example("second"))
    assert start_study(agent, session, "检查引用").recommendations(tie)[0]["name"] == "papers"


def test_damaged_history_preserves_native_order_and_does_not_block_a_turn(workspace):
    session, agent, lib = workspace
    activate(lib)
    path = Learning._reflections_path(session.workdir)
    path.write_text('{"truncated"', encoding="utf-8")
    user = Message("user", "检查引用", id="request")
    agent.messages.append(user)
    bind_turn(agent, session, user, in_goal=False, supplied_contract=None)
    rows = skill_rows()
    assert agent._improvement.recommendations(rows) == rows
    assert [name for name, *_ in Learning.build_prompt_sections(agent, user.content)] == ["Execution checks"]
    with pytest.raises(ValueError):
        Learning._load_reflections(session.workdir)
    assert path.read_text(encoding="utf-8") == '{"truncated"'


def test_native_skill_router_lexical_hits_remain_usable_without_embeddings(workspace, monkeypatch):
    from tcode_agent.skill.manager import SkillInfo
    from tcode_agent.skill.router import SkillRouter

    session, agent, lib = workspace
    activate(lib)
    query = "检查表格里的 CSV 格式"
    skills = [SkillInfo(name, "测试", "/fixture/" + name, "",
                        metadata={"trigger_keywords": [term], "priority": 100 if name == "basic" else 1})
              for name, term in (("basic", "表格"), ("csv-check", "CSV 格式"))]
    monkeypatch.setattr("tcode_agent.skill.router.load_skill_routing_config", lambda _: {
        "routing": {"weights": {"rule": 0.6}, "selection_min_margin": 0.08}, "trace": {"enabled": False}})
    route = SkillRouter.route(query=query, skills=skills, workdir=session.workdir, use_vector=False)
    assert route.decision == "clarify"
    assert not any(row["scoring_complete"] for row in route.recommendations)
    rows = route.recommendations
    assert rows[0]["name"] == "basic"
    study = start_study(agent, session, query)
    assert study.recommendations(rows)[0]["name"] == "csv-check"
    assert not any(row["selected"] or row["auto_load_eligible"] for row in rows)
    rows[1]["component_states"]["rule"] = "unavailable"
    assert study.recommendations(rows)[0]["name"] == "basic"


def test_shadow_does_not_change_prompt_and_refreshes_verification(workspace, tmp_path, monkeypatch):
    session, agent, lib = workspace
    state = activate(lib, "observe")
    user = Message("user", "检查引用", id="request")
    bind_turn(agent, session, user, in_goal=False, supplied_contract=None)
    study = agent._improvement
    rows = skill_rows()
    assert study.shadow and study.recommendations(rows) == rows
    assert study.guidance([user]) == ""
    assert {"skill", "evidence"} <= study.differences and not study.delivered
    proof = {"verification_status": "VERIFIED", "contract_id": "c", "contract_version": 1,
                 "required_proof_level": "P1", "achieved_proof_level": "P1", "validator": "semantic", "confidence": 0.9}
    answer = Message("assistant", "final", id="reply", verification=proof)
    canonical = {"workdir": session.workdir,
                     "messages": [{"id": answer.id, "role": "assistant", "content": answer.content, "verification": proof}]}
    (tmp_path / ".tcode" / "sessions.sqlite").touch()
    monkeypatch.setattr(SessionSQLiteStore, "get", lambda *a, **kw: canonical)
    monkeypatch.setattr("tcode_agent.learning.manager.ensure_vector_index", lambda *a, **k: None)
    entry = Learning.capture_turn(agent=agent, user_message=user.content, final_message=answer,
                                  turn_messages=[user, _tool("skill", "papers"), answer])
    assert entry.success
    monkeypatch.setattr("tcode_agent.learning.manager.ensure_vector_index",
                        lambda *a, **kw: pytest.fail("review must not index"))
    summary = shadow_report(session, state)
    assert summary["changed"] == summary["turns"] == summary["verified"] == 1
    assert summary["candidate"] == summary["comparable"] == 1 and summary["native"] == 0
    assert shadow_report(NS(**{**vars(session), "user_id": "other"}), state)["turns"] == 0
    proof["superseded"] = True
    assert shadow_report(session, state)["comparable"] == 0
    assert shadow_report(session, state)["verified"] == 0


@pytest.mark.parametrize("scope,expected", [("off", False), ("observe", False), ("auto", True)])
def test_actual_native_ordinary_chat(workspace, monkeypatch, scope, expected):
    from tcode_agent.agent.agent import Agent
    from tcode_agent.guard.outcome_guard import OutcomeValidationResult
    from tcode_agent.providers.base import ChatResponse

    async def execute():
        directory = workspace[0].workdir
        session = await SessionManager.create(workdir=directory, agent_name="build")
        lib = Library(session)
        state = activate(lib, scope)
        agent = Agent(AgentInfo(name="build", steps=5), NS(name="fixture", model="local"), session.id, directory)
        engine = agent._engine
        seen = []
        monkeypatch.setattr(engine, "_safe_get_tool_definitions", AsyncMock(return_value=[]))

        async def actor(**kwargs):
            study = agent._improvement
            seen.append((study.version if study else "", "Execution checks" in str(kwargs.get("messages", ""))))
            return ChatResponse(content="收到", finish_reason="stop")

        agent.provider.chat = actor
        monkeypatch.setattr(engine, "_validate_outcome_candidate", AsyncMock(return_value=OutcomeValidationResult("pass")))
        await engine.run("请核对文献中的日期。")
        assert agent._improvement is None
        assert seen == [(state["active"], expected)]
        activate(lib, "off")
        await engine.run("请核对文献中的编号。")
        assert seen[-1] == ("", False)

    asyncio.run(execute())
