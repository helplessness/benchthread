"""Turn-scoped Job Protocol bindings. No network, models, or compute process."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from tcode_agent.mcp.agent_integration import MCPTool
from tcode_agent.mcp.manager_auto import MCPManager
from tcode_agent.mcp.site_targets import current_catalog, turn_catalog
from tcode_agent.protocol.compute import valid_inputs
from tcode_agent.runtime.async_resume import active_origin
from tcode_agent.server.compute import chat
from tcode_agent.tools.base import ToolContext


def item(name, oid):
    return {
        "size": 6,
        "manifest": {"kind": "artifact", "name": name, "files": [
            {"relative_path": name, "sha256": "d" * 64, "size": 6},
        ]},
        "ref": dict(kind="artifact", artifact_id=oid, version="a" * 64,
                    service_id="lab", space_id="e" * 64),
    }


@pytest.fixture
def target():
    def field(title, ext):
        return {"type": "object", "title": title, "x-file-extensions": ext,
                "properties": {"kind": {"const": "artifact"}, "artifact_id": {"type": "string"}}}
    props = {"source": field("原始文件", [".csv"]), "index": field("索引", [".csv", ".idx"])}
    return dict(target_id="pair", label="验证", target_version="v-1", contract_digest="sha256:" + "a" * 64,
                output={"contract": "artifact-bundle-v1"},
                files=[dict(pointer="/" + k, kind="file", transport="artifact") for k in props],
                input_schema=dict(type="object", properties=props, required=list(props)))


def test_match_unique_or_explain_only_missing(target):
    options, reason = chat.file_choices(target, ["A.idx", "B.csv"])
    assert not reason and list(options) == ["source", "index"]
    assert [pair[1] for pair in options.values()] == ["B.csv", "A.idx"]
    _, reason = chat.file_choices(target, ["A.idx"])
    assert "原始文件" in reason and "索引" not in reason
    for names in ([], ["A.csv", "B.csv"], ["A.csv", "A.idx", "B.idx"], ["A.csv"], ["A.txt", "B.txt"]):
        chosen, notice = chat.file_choices(target, names)
        assert not chosen and notice
    del target["input_schema"]["properties"]["source"]["x-file-extensions"]
    assert chat.file_choices(target, ["A.idx", "B.csv"]) is None


def test_exact_version_and_scope_only(monkeypatch):
    info = item("A.idx", "a")
    monkeypatch.setattr(chat, "subject", lambda actor: "scope")
    monkeypatch.setattr(chat, "file_access", lambda scope, *, actor: object())
    monkeypatch.setattr(chat, "invoke", lambda access, op, ref: info)
    ref = info["ref"]
    assert chat.selected_files("actor", [ref]) == {"A.idx": info}
    for invalid in ([{**ref, "path": "x"}], [{**ref, "space_id": "b" * 64}],
                    [{**ref, "version": "c" * 64}], [ref, ref], ["path"], [ref] * 9):
        with pytest.raises(chat.Rejected):
            chat.selected_files("actor", invalid)


def test_site_catalog_only_while_current_and_no_cross_session_or_implicit_grants(target, monkeypatch):
    monkeypatch.setattr(chat, "subject", lambda actor: ("site", "tenant", "subject"))
    monkeypatch.setattr(MCPManager, "_initialized", True)
    monkeypatch.setattr(MCPManager, "_clients", {})
    submitted = AsyncMock(return_value=({"execution_id": "exec-current"}, 201))
    service = SimpleNamespace(targets=lambda _: {"targets": [target]}, submit=submitted)
    actor = SimpleNamespace(check=lambda: True)
    origin = dict(session_id="s", request_id="r")
    selected = {"A.idx": item("A.idx", "id-i"), "B.csv": item("B.csv", "id-s")}
    turn = chat.Turn(actor, origin, selected, service)
    ctx = ToolContext("s", "m", "build", None)

    async def run():
        assert not await MCPManager.get_tools()
        stamp = active_origin.set(origin)
        token = turn_catalog.set(turn)
        try:
            [(key, desc)] = (await MCPManager.get_tools()).items()
            assert "artifact_id" not in str(desc) and "space_id" not in str(desc)
            adapter = MCPTool(desc["server"], desc["tool"], desc["description"], desc["inputSchema"], desc["_meta"])
            assert adapter.id == key and adapter.is_model_visible
            other = active_origin.set(dict(origin))
            assert current_catalog() is None and not await MCPManager.get_tools()
            active_origin.reset(other)
            args = dict(index="A.idx", source="B.csv")
            await turn.submit(adapter, dict(args, index="/local/fake"), ctx)
            await turn.submit(adapter, args, ToolContext("s2", "m", "build", None))
            assert not submitted.await_count
            result = await turn.submit(adapter, args, ctx)
            assert result.metadata["execution_id"] == "exec-current"
            [(passed_actor, task), kwargs] = submitted.call_args
            assert passed_actor is actor and kwargs == {"session": "s"}
            assert valid_inputs(target["files"], target["input_schema"], task)
            assert task.request_id == chat.Turn(actor, dict(origin), selected, service).choices[key][1].submission(
                args, selected, turn.stamp).request_id
            assert chat.Turn(actor, dict(origin, request_id="other"), selected, service).stamp != turn.stamp

            def expired():
                raise HTTPException(401)

            actor.check = expired
            await turn.submit(adapter, args, ctx)
            assert submitted.await_count == 1
            turn.active = False
            assert not await MCPManager.get_tools()
        finally:
            turn_catalog.reset(token)
            active_origin.reset(stamp)
        assert current_catalog() is None

    asyncio.run(run())
