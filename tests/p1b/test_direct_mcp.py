"""Direct tools are scoped to an authenticated turn, even without a job runner."""
import asyncio
import base64
import hashlib
import json
import secrets
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace as Box

import pytest

from tcode_agent.mcp.agent_integration import MCPTool
from tcode_agent.mcp.site_targets import reserved, turn_catalog
from tcode_agent.runtime.async_resume import active_origin
from tcode_agent.server import job_protocol, site_identity, site_files
from tcode_agent.server.compute import chat
from tcode_agent.tools.base import ToolContext


NAME = "read-only"
PATH = "mcp/config/" + NAME
KEY = "mcp_" + NAME + "_lookup"
URL = "http://127.0.0.1:17803/mcp"
PDF = b"%PDF-1.7\n" + b" " * 1500 + b"\n%%EOF\n"


def settings(**overrides):
    return {**dict(site_direct=True, url=URL, token="station." + secrets.token_urlsafe(36),
                   enabled=True, members=["*"]), **overrides}


def pdf_reply(*names, content=PDF):
    digest = hashlib.sha256(content).hexdigest()
    blocks = [Box(type="resource", resource=Box(mimeType="application/pdf", blob=base64.b64encode(content).decode(),
                  uri=f"tcode-output://pdf/{digest}/{i}")) for i, _ in enumerate(names)]
    files = [dict(name=name, size=len(content), sha256=digest) for name in names]
    return Box(is_error=False, structured_content=dict(ok=True, files=files, total=len(names),
                                                       downloaded=len(names)), content=blocks)


@pytest.fixture
def provider(monkeypatch):
    meta = {"version": 1, "server": NAME, "output": "json"}
    method = Box(name="lookup", description="查找条目。", meta={"tcode/direct": meta},
                 inputSchema=dict(type="object", properties={"query": {"type": "string"}}, required=["query"]))
    state = Box(calls=[], methods=[method], meta=meta, hook=None, checks=0, url=URL, prefix="station.",
                reply=Box(is_error=False, structured_content=dict(ok=True, answer="yes"), content=[Box(type="text")]))

    @asynccontextmanager
    async def connect(destination, *, station, timeout):
        assert station and destination["url"] == state.url and destination["token"].startswith(state.prefix)
        state.last_timeout = timeout

        async def discover():
            state.checks += 1
            return state.methods

        async def call(name, args, raise_on_error):
            assert name == "lookup" and not raise_on_error
            state.calls.append(args)
            if state.hook:
                state.hook()
            return state.reply

        yield Box(list_tools=discover, call_tool=call)

    monkeypatch.setattr(job_protocol, "_client", connect)
    return state


def actor(account):
    return site_identity.identify(account.client.cookies[site_identity.COOKIE])


@contextmanager
def active(account):
    origin = dict(session_id="s", request_id="r")
    turn = chat.catalog(actor(account), origin, [])
    info = turn.definitions()[KEY]
    tool = MCPTool(info["server"], info["tool"], info["description"], info["inputSchema"], info["_meta"])
    stamp, catalog = active_origin.set(origin), turn_catalog.set(turn)
    try:
        def call(session="s", **args):
            return asyncio.run(tool.execute({"query": "hello", **args}, ToolContext(session, "m", "build", None)))
        yield call
    finally:
        turn.active = False
        turn_catalog.reset(catalog)
        active_origin.reset(stamp)


def test_remote_direct_revoke_during_call_no_replay_or_new_jobs(sites, tmp_path, provider, monkeypatch):
    config = tmp_path / "lab/mcp.json"
    provider.url, provider.prefix = "https://10.34.0.5:17532/published/mcp", "api."
    payload = settings(url=provider.url, token="api." + secrets.token_urlsafe(36))
    with sites(TCODE_MCP_CONFIG=str(config), TCODE_SITE_MCP_PRIVATE_ENDPOINTS=provider.url) as lab:
        owner = lab.owner()
        owner.call(PATH, "PUT", **payload)
        assert provider.last_timeout == 30
        assert reserved("third", provider.url + "?alias")
        assert not reserved("third", provider.url + "/another")
        with active(owner) as call:
            assert not call().error
            provider.hook = lambda: monkeypatch.delenv("TCODE_SITE_MCP_PRIVATE_ENDPOINTS")
            assert call().error and len(provider.calls) == 2
            assert call().error and len(provider.calls) == 2
        assert not owner.call("v1/workbench", action="direct_tools")["result"]
        owner.call(PATH, "PUT", **settings(url=provider.url, enabled=False, token=""))
        owner.call(PATH, "DELETE")
        assert not reserved(NAME)


def test_direct_registry_visibility_no_file_service_and_no_job_runner(sites, tmp_path, provider):
    config = tmp_path / "lab/mcp.json"
    payload = settings()
    with sites(TCODE_MCP_CONFIG=str(config)) as lab:
        admin = lab.owner()
        admin.create("reader@example.test")
        reader = lab.web("reader@example.test")
        reader.call(PATH, "PUT", status=403, **payload)
        assert not provider.checks
        result = admin.call(PATH, "PUT", **{**payload, "members": [reader.uid]})
        assert result["server"]["site_direct"] and result["server"]["tools"] == ["lookup"]
        assert payload["token"] not in repr([result, admin.get("mcp/config")])
        assert reserved(NAME) and reserved("alias", URL)
        assert admin.call(PATH + "/test")["tools"] == ["lookup"]
        assert provider.last_timeout == 10
        assert not admin.call("v1/workbench", action="direct_tools")["result"]
        listed, = reader.call("v1/workbench", action="direct_tools")["result"]
        assert listed["name"] == "lookup" and not listed["files"] and "url" not in listed
        with active(reader) as call:
            assert call(session="wrong").error and call(unexpected=True).error
            assert not provider.calls
            reply = call()
            assert not reply.error and json.loads(reply.output)["answer"] == "yes"
            assert provider.last_timeout == 40
            admin.call(PATH, "PUT", **settings(token="", enabled=False))
            assert call().error
        assert len(provider.calls) == 1 and reserved(NAME)
        admin.call(PATH, "DELETE")
        assert not reserved(NAME)


def test_file_grant_is_separate_from_direct_service_membership(sites, tmp_path, provider):
    policy = tmp_path / "policy.json"
    provider.meta["output"] = "pdf"
    with sites(TCODE_MCP_CONFIG=str(tmp_path / "lab/mcp.json"), TCODE_SITE_FILES="lab",
               TCODE_SITE_FILE_POLICY=str(policy)) as lab:
        owner = lab.owner()
        owner.call(PATH, "PUT", **settings())

        def set_access(mode):
            policy.write_text(json.dumps({owner.tid: {owner.uid: dict(access=mode, revision=mode)}}))
            return owner.call("v1/workbench", action="direct_tools")["result"]

        assert set_access("owner")[0]["files"]
        with active(owner) as call:
            assert not set_access("read")
            assert call().error and not provider.calls
        # A policy outage must not suppress an independent text operation.
        provider.meta["output"] = "json"
        owner.call(PATH, "PUT", **settings(token=""))
        policy.unlink()
        with active(owner) as call:
            assert not call().error


def test_no_implicit_pdf_capability_or_stale_method(sites, tmp_path, provider):
    with sites(TCODE_MCP_CONFIG=str(tmp_path / "lab/mcp.json")) as lab:
        admin = lab.owner()
        admin.call(PATH, "PUT", **settings())
        with active(admin) as call:
            provider.meta["output"] = "pdf"
            assert call().error and not provider.calls
        admin.call(PATH + "/test", status=409)
        admin.call(PATH, "PUT", **settings(token=""))
        assert not admin.call("v1/workbench", action="direct_tools")["result"]


@pytest.mark.parametrize("change", ["job", "provider", "output", "workspace", "duplicate", "unmarked"])
def test_unmanaged_or_ambiguous_declarations_cannot_be_saved(sites, tmp_path, provider, change):
    method, = provider.methods
    if change == "job":
        method.name = "submit_job"
    if change == "provider":
        provider.meta["server"] = "another"
    if change == "output":
        provider.meta["output"] = "arbitrary"
    if change == "workspace":
        method.inputSchema["properties"]["workspace_root"] = {"type": "string"}
    if change == "duplicate":
        provider.methods += [method]
    if change == "unmarked":
        method.meta = None
    with sites(TCODE_MCP_CONFIG=str(tmp_path / "lab/mcp.json")) as lab:
        admin = lab.owner()
        admin.call(PATH, "PUT", status=502, **settings())
        assert not admin.get("mcp/config")["servers"]


def listed(account):
    access = site_files._resolve(actor(account))
    return access.invoke("list", dict(binding=access.binding))["entries"]


@pytest.mark.parametrize("names", [("first.pdf",), ("first.pdf", "second.pdf")])
def test_direct_pdf_commits_one_verified_version_to_callers_space(sites, tmp_path, provider, names):
    provider.meta["output"] = "pdf"
    provider.reply = pdf_reply(*names)
    with sites(TCODE_MCP_CONFIG=str(tmp_path / "lab/mcp.json"), TCODE_SITE_FILES="lab") as lab:
        admin = lab.owner()
        admin.create("reader@example.test")
        reader = lab.web("reader@example.test")
        admin.call(PATH, "PUT", **settings())
        with active(reader) as call:
            reply = call()
        assert not reply.error
        assert provider.last_timeout == 290
        assert json.loads(reply.output)["files"] == list(names)
        info = reply.metadata["site_direct_files"]
        assert info["names"] == list(names) and "tcode-output" not in reply.output
        assert info["ref"]["space_id"] not in reply.output and not listed(admin)
        item, = listed(reader)
        assert item["ref"] == info["ref"] and len(provider.calls) == 1
        access = site_files._resolve(actor(reader))
        assert access.invoke("read", dict(binding=access.binding, ref=info["ref"], index=0, offset=0)) == PDF


@pytest.mark.parametrize("names", [("one.pdf",), ("one.pdf", "two.pdf")])
def test_repeat_keeps_original_and_returns_clickable_version(sites, tmp_path, provider, names):
    provider.meta["output"] = "pdf"
    with sites(TCODE_MCP_CONFIG=str(tmp_path / "lab/mcp.json"), TCODE_SITE_FILES="lab") as lab:
        admin = lab.owner()
        admin.create("reader@example.test")
        reader = lab.web("reader@example.test")
        admin.call(PATH, "PUT", **settings())
        changed = PDF.replace(b"1.7", b"1.6")
        with active(reader) as call:
            provider.reply = pdf_reply(*names)
            original, repeated = call(), call()
            assert not original.error and not repeated.error
            reuse = json.loads(repeated.output)
            assert reuse["reused"] and reuse["downloaded"] == len(names)
            assert "重新取得" in reuse["message"] and "没有重复保存" in reuse["message"]
            assert "重新取得" not in json.loads(original.output)["message"]
            assert original.metadata == repeated.metadata and len(listed(reader)) == 1
            provider.reply = pdf_reply(*names, content=changed)
            new, again = call(), call()
            assert not new.error and not again.error
            assert not json.loads(new.output)["reused"] and json.loads(again.output)["reused"]
            assert new.metadata == again.metadata and len(listed(reader)) == 2
            if len(names) == 1:
                new_name, = json.loads(new.output)["files"]
                assert new_name.startswith("one-") and new_name.endswith(".pdf")
        access = site_files._resolve(actor(reader))
        for reply, data in [(original, PDF), (new, changed)]:
            ref = reply.metadata["site_direct_files"]["ref"]
            assert access.invoke("read", dict(binding=access.binding, ref=ref, index=0, offset=0)) == data
        assert not listed(admin)
        with active(admin) as call:
            other = call()
            assert not other.error and not json.loads(other.output)["reused"]
            assert json.loads(other.output)["files"] == list(names)
            assert other.metadata != new.metadata


def test_unavailable_source_returns_an_explicit_empty_result(sites, tmp_path, provider):
    provider.meta["output"] = "pdf"
    provider.reply = pdf_reply()
    provider.reply.structured_content.update(ok=False, total=1, results=[
        dict(index=1, ok=False, reason="source_timeout", detail="/private/user/path")])
    with sites(TCODE_MCP_CONFIG=str(tmp_path / "lab/mcp.json"), TCODE_SITE_FILES="lab") as lab:
        user = lab.owner()
        user.call(PATH, "PUT", **settings())
        with active(user) as call:
            reply = call()
        data = json.loads(reply.output)
        assert not data["ok"] and not data["files"] and data["downloaded"] == 0
        assert data["missing"] == [dict(index=1, reason="来源响应超时")] and "/private" not in reply.output
        assert not listed(user) and len(provider.calls) == 1


def test_partial_batch_reports_only_the_missing_index_and_verified_file(sites, tmp_path, provider):
    provider.meta["output"] = "pdf"
    provider.reply = pdf_reply("kept.pdf")
    provider.reply.structured_content.update(ok=False, total=2, results=[
        dict(index=1, ok=False, reason="/untrusted/host"), dict(index=2, ok=True, name="ignored.pdf")])
    with sites(TCODE_MCP_CONFIG=str(tmp_path / "lab/mcp.json"), TCODE_SITE_FILES="lab") as lab:
        user = lab.owner()
        user.call(PATH, "PUT", **settings())
        with active(user) as call:
            reply = call()
        data = json.loads(reply.output)
        assert data["files"] == ["kept.pdf"] and not data["ok"] and data["downloaded"] == 1
        assert data["missing"] == [dict(index=1, reason="未取得公开 PDF")]
        assert "ignored.pdf" not in reply.output and "/untrusted" not in reply.output
        assert len(listed(user)) == len(provider.calls) == 1


def test_followup_pdf_links_use_only_unique_visible_prior_versions(sites):
    from test_site_files import operation, upload
    from test_site_workflows import signed
    from test_surface import start
    from tcode_agent.session.manager import SessionManager
    from tcode_agent.types import Message, ToolCall, ToolState

    name = "paper.pdf"
    with sites(TCODE_SITE_FILES="lab") as lab:
        web = lab.owner()
        web.create("peer@example.test")
        peer = lab.web("peer@example.test")
        ref = upload(web, PDF, name)
        upload(peer, PDF, name)
        _, sid = start(lab, web)

        def append(*turns):
            def update(current):
                for tid, file_ref in turns:
                    calls = []
                    if file_ref:
                        meta = dict(site_direct_files=dict(ref=file_ref, names=[name]))
                        calls = [ToolCall(KEY, "call-" + tid, {}, state=ToolState.COMPLETED, metadata=meta)]
                    current.messages.append(Message("user", "文献", id="u-" + tid))
                    current.messages.append(Message("assistant", "请查看 `paper.pdf`", id=tid,
                                                    parent_id="u-" + tid, tool_calls=calls))
                return True
            with signed(web):
                assert asyncio.run(SessionManager.mutate(sid, update))
                SessionManager.clear_projection_cache()
                return asyncio.run(SessionManager.get(sid)).metadata["workspace_generation"]

        generation = append(("before", None), ("download", ref), ("echo", None),
                            ("same", ref), ("again", None))

        def resolve(mid, account=web):
            body = dict(action="attachment", message_id=mid, name=name, workspace_id="demo",
                        generation=generation, session_id=sid)
            return account.client.post("/api/v1/workbench", headers=account.headers, json=body)

        assert resolve("before").json()["result"] is None
        assert resolve("u-echo").json()["result"] is None
        for mid in ("download", "echo", "again"):
            assert resolve(mid).json()["result"] == dict(direct=True, ref=ref, member=0)
        assert resolve("echo", peer).status_code in (403, 404, 409)
        operation(web, "delete", binding=operation(web, "open")["binding"], ref=ref)
        changed = upload(web, PDF + b"\n", name)
        append(("newer", changed), ("ambiguous", None))
        assert resolve("echo").status_code == 409
        assert resolve("newer").json()["result"] == dict(direct=True, ref=changed, member=0)
        assert resolve("ambiguous").status_code == 409
        assert resolve("ambiguous").json()["detail"] == "ambiguous_member"


@pytest.mark.parametrize("fault", ["checksum", "uri", "path", "duplicate", "body", "mime", "revoke"])
def test_direct_bad_file_or_membership_change_does_not_publish(sites, tmp_path, provider, fault):
    provider.meta["output"] = "pdf"
    reply = provider.reply = pdf_reply("one.pdf", "two.pdf")
    item = reply.structured_content["files"][-1]
    blob = reply.content[-1].resource
    if fault == "checksum":
        item["sha256"] = "0" * 64
    if fault == "uri":
        blob.uri = "file:///invalid"
    if fault == "path":
        item["name"] = "../escape.pdf"
    if fault == "duplicate":
        item["name"] = "ONE.pdf"
    if fault == "body":
        blob.blob = base64.b64encode(PDF.replace(b" ", b"x")).decode()
    if fault == "mime":
        blob.mimeType = "text/html"
    with sites(TCODE_MCP_CONFIG=str(tmp_path / "lab/mcp.json"), TCODE_SITE_FILES="lab") as lab:
        admin = lab.owner()
        admin.call(PATH, "PUT", **settings())
        if fault == "revoke":
            provider.hook = lambda: admin.call(PATH, "PUT", **settings(token="", enabled=False))
        with active(admin) as call:
            assert call().error
        assert len(provider.calls) == 1 and not listed(admin)
