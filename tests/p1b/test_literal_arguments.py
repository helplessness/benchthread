"""The same public method must retain ordinary data on a local invocation."""
import asyncio
from contextlib import asynccontextmanager
import copy
import json
from types import SimpleNamespace

import pytest

from tcode_agent.mcp import _proxy, personal_binding
from tcode_agent.mcp.artifact_boundary import prepare_mcp_artifact_arguments
from tcode_agent.server.job_protocol import JobProtocol, _file_contract, _published_arguments
from tcode_agent.workspace.input_resources import pin_input_file_contract, declared_resource_paths


def test_installed_local_target_is_an_explicit_personal_job_not_a_global_url_exception(monkeypatch):
    from tcode_agent.server.desktop_config import remote_url

    url = 'http://127.0.0.1:43210/mcp'
    monkeypatch.setenv('TCODE_DESKTOP_MANAGED', '1')
    monkeypatch.delenv('TCODE_DESKTOP_DEV_LOCAL_SERVICES', raising=False)
    monkeypatch.delenv('TCODE_DESKTOP_SINGLE_USER', raising=False)
    target = dict(personal_artifact_id='example', personal_artifact_owner=['lab', 'user'],
                  invocation_mode='async', transport='streamable-http', url=url)
    assert not personal_binding.personal_transport_allowed(target)
    monkeypatch.setenv('TCODE_DESKTOP_SINGLE_USER', '1')
    assert not remote_url(url)
    assert personal_binding.personal_transport_allowed(target)
    for change in ({'invocation_mode':'direct'}, {'invocation_mode':'auto'}, {'transport':'sse'},
                   {'url':url + '?r=1'}, {'url':url + '/admin'}, {'url':url.replace('43210','22')},
                   {'url':url.replace('127.0.0.1','localhost')}, {'url':url.replace('127.0.0.1','127.0.0.2')}):
        assert not personal_binding.personal_transport_allowed({**target, **change})
    for key in ('TCODE_INTERNAL_JOB_PROTOCOL_URL', 'TCODE_TRACKER_API_BASE'):
        monkeypatch.setenv(key, url)
        assert not personal_binding.personal_transport_allowed(target)
        monkeypatch.delenv(key)


def pinned(files=()):
    ctx = SimpleNamespace(extra={"tenant_id": "lab", "user_id": "user", "workspace_id": "test"})
    row = _file_contract("math", "format", list(files))
    pin_input_file_contract(ctx, "math", "format", dict(
        row, literal_arguments=True, binding_fingerprint="f" * 64, target_version="current",
    ))
    return ctx


def test_adding_first_async_service_asks_only_desktop_owner_to_start(monkeypatch):
    from fastapi import HTTPException
    from tcode_agent.server.mcp_config_api import _activate_desktop_jobs

    calls = []

    async def ready():
        calls.append(True)
        return len(calls) == 1

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(ensure_desktop_jobs=ready)))
    entry = dict(url='https://example.test/mcp', invocation_mode='async')
    config = {'sample': entry}
    monkeypatch.delenv('TCODE_DESKTOP_MANAGED', raising=False)
    asyncio.run(_activate_desktop_jobs(request, config))
    monkeypatch.setenv('TCODE_DESKTOP_MANAGED', '1')
    for patch in ({'enabled': False}, {'invocation_mode': 'direct'}):
        asyncio.run(_activate_desktop_jobs(request, {'sample': {**entry, **patch}}))
    assert not calls
    asyncio.run(_activate_desktop_jobs(request, config))
    assert len(calls) == 1
    with pytest.raises(HTTPException) as failure:
        asyncio.run(_activate_desktop_jobs(request, config))
    assert failure.value.status_code == 503


def test_personal_job_uses_the_claimed_workspace_without_a_special_run(tmp_path, monkeypatch):
    from tcode_agent.runtime.bridge_worker import _personal_workspace

    root = tmp_path.resolve() / 'workdirs'
    folder = root / 'local' / 'owner' / 'notes'
    folder.mkdir(parents=True)
    monkeypatch.setenv('TCODE_USER_WORKDIRS_ROOT', str(root))
    scope = dict(tenant_id='local', user_id='owner', workspace_id='notes')
    workspace = dict(**scope, input_file_contract={'binding_fingerprint': 'a' * 64})
    assert _personal_workspace(workspace, scope, tmp_path) == folder
    assert _personal_workspace({}, None, tmp_path) is None
    for bad in (None, dict(scope, tenant_id='other'), dict(scope, user_id='other'), dict(scope, workspace_id='x')):
        with pytest.raises(ValueError):
            _personal_workspace(workspace, bad, tmp_path)
    with pytest.raises(ValueError):
        _personal_workspace({**workspace, 'protein_run': {'control_workdir': str(tmp_path)}}, scope, tmp_path)
    folder.rmdir()
    with pytest.raises(ValueError):
        _personal_workspace(workspace, scope, tmp_path)
    assert not folder.exists()


def test_json_is_not_a_file_grant(monkeypatch):
    def unused(*_):
        pytest.fail("pure JSON may not resolve any file credentials")

    monkeypatch.setattr(personal_binding, "async_file_endpoint", unused)
    business = dict(input_config=dict(source="sub/file"), payload='{"v":0}',
                    arguments={"kind": "artifact", "artifact_id": "report", "space_id": "text"})
    data, uploaded = asyncio.run(prepare_mcp_artifact_arguments("math", "format", business, pinned()))
    assert data == business and not uploaded


def test_only_declared_references_are_collected():
    ctx = pinned([dict(pointer="/references", kind="file", transport="artifact")])
    content = {"kind": "artifact", "artifact_id": "a"}
    business = dict(input_config={"references": ["not selected"]}, arguments={"references": ["ignore"]},
                    payload={"kind": "artifact", "artifact_id": "text"}, references=["chosen", content])
    references = []
    paths = declared_resource_paths("math", "format", business, context=ctx, references=references)
    assert paths == {("references", 0): "file"} and references == [content]
    query = dict(input_config=dict(target_server="math", target_tool="format", **business))
    paths = declared_resource_paths("job-protocol-mcp", "submit_job", query, context=ctx)
    assert paths == {("input_config", "references", 0): "file"}


@pytest.mark.parametrize("outer", [None, "input_config", "input", "payload"])
def test_desktop_proxy_preserves_data_and_does_not_reroute(monkeypatch, outer):
    context = pinned()
    monkeypatch.setattr(personal_binding, "async_entry", lambda name: name == "math")
    monkeypatch.setattr(_proxy, "get_agent_allowed_routed_servers", lambda c: {"math"})

    async def present(**kwargs):
        return None

    async def capture(**kwargs):
        return kwargs

    monkeypatch.setattr(_proxy, "_validate_target_tool", present)
    monkeypatch.setattr(_proxy, "_submit_authorized_job", capture)
    values = dict(arguments=[False, [], None], payload='{"x":1}', input_config={"text": "x"},
                  input={"target_server": "somewhere", "number": 0}, retry_policy={"schedule": "daily"})
    params = dict(target_server="math", target_tool="format", **copy.deepcopy(values))
    result = asyncio.run(_proxy._proxy_submit_job(
        SimpleNamespace(), {outer: params} if outer else params, context))
    assert (result["target_server"], result["target_tool"]) == ("math", "format")
    assert result["tool_args"] == values


def test_local_declaration_is_selected_per_method_and_legacy_keeps_its_grammar(monkeypatch, tmp_path):
    from tcode_artifacts.compute import Tool, declaration

    def convert(input_config: dict):
        return input_config

    def count(input: str):
        return {"length": len(input)}

    broker = JobProtocol(tmp_path)
    live = declaration("provider", [Tool(convert, files={})], "1")
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    entries = {"math": dict(url="https://math.example/mcp", invocation_mode="async", personal_artifact_id="x")}
    monkeypatch.setattr(broker, "configured_entries", lambda: entries)
    monkeypatch.setattr(broker, "personal_target", lambda t, pin: dict(t, credential_fingerprint="2"*64))

    @asynccontextmanager
    async def connection(*_):
        async def read(path):
            return [SimpleNamespace(text=json.dumps(live))]

        async def methods():
            return [SimpleNamespace(name=x) for x in live["execution"].values()]

        yield SimpleNamespace(read_resource=read, list_tools=methods)

    monkeypatch.setattr(broker, "target_client", connection)
    query = {"target_server": "math", "target_tool": "convert", "tenant_id": "t", "user_id": "u"}
    observed = asyncio.run(broker.describe(query))
    assert observed["ok"] and observed["literal_arguments"] and observed["files"] == []
    live["toolDescriptions"] = {"convert": "Convert the supplied rows.", "unknown": "not published"}
    assert asyncio.run(broker.describe(query)) == {**observed, "description": "Convert the supplied rows."}
    connection_info = asyncio.run(broker.describe({**query, "target_tool": None, "detail": "connection"}))
    assert connection_info["tool_descriptions"] == {"convert": "Convert the supplied rows."}
    _, bound = asyncio.run(broker.tool({**query, "target_version": observed["target_version"]}, submitting=True))
    assert "description" not in bound
    del live["toolDescriptions"]
    live["tools"].insert(0, declaration("provider", [Tool(count, files={})], "1")["tools"][0])
    assert asyncio.run(broker.describe(query)) == observed
    live["tools"].reverse()
    assert asyncio.run(broker.describe(query)) == observed
    live["tools"][0]["inputSchema"]["x-execution-revision"] = "2"
    assert asyncio.run(broker.describe(query))["target_version"] != observed["target_version"]
    live["tools"][0].pop("files")
    assert not asyncio.run(broker.describe(query))["ok"]
    live["tools"][0]["inputSchema"].pop("x-tcode-arguments")
    old = asyncio.run(broker.describe(query))
    assert old["ok"] and "literal_arguments" not in old
    target = dict(server="provider", credential_binding="provider")
    original = {"input_config": {"text": "value"}}
    definition = dict(name="legacy_mcp_server", inputSchema={"properties":{"text": {"type":"string"}}})
    assert _published_arguments(target, definition, original) == original["input_config"]
    definition["inputSchema"]["x-tcode-arguments"] = "literal"
    assert _published_arguments(target, definition, original) == original


def test_local_recovery_never_switches_to_an_unrelated_remote_task(monkeypatch, tmp_path):
    broker = JobProtocol(tmp_path)
    job = dict(job_id="request-a", process_id="first", status="running", submitted_at=1,
               context={}, deadline=None, tool={"inputSchema": {"x-tcode-arguments": "literal"}},
               target={"execution": {"mode": "remote-job", "lookupTool": "find", "statusTool": "get",
                                     "cancelTool": "cancel", "resultTool": "read"}})
    with broker.db() as db:
        broker.save(db, job)
    calls = []
    lookup = {"request_id": "request-b", "job_id": "two"}
    observed = {"job_id": "two", "status": "completed"}

    @asynccontextmanager
    async def connection(*_):
        async def invoke(method, args, **_):
            calls.append((method, args))
            return SimpleNamespace(is_error=False, structured_content=lookup if method == "find" else observed)
        yield SimpleNamespace(call_tool=invoke)

    monkeypatch.setattr(broker, "target_client", connection)

    def current():
        with broker.db() as db:
            return broker.load(db, job["job_id"])

    with pytest.raises(ValueError, match="不匹配"):
        asyncio.run(broker._query(current(), "cancel"))
    assert calls == [("find", {"request_id": "request-a"})]
    assert not current().get("remote_id")
    lookup.update(request_id="request-a", job_id="one")
    for action in ("result", "cancel"):
        with pytest.raises(ValueError, match="不匹配"):
            asyncio.run(broker._query(current(), action))
        assert current()["status"] == "running"
    assert current()["remote_id"] == "one" and not any(m == "read" for m, _ in calls)
    observed.update(job_id="one", status="publishing")
    assert asyncio.run(broker._query(current(), "status"))["status"] == "running"
    observed.update(status="completed")
    assert asyncio.run(broker._query(current(), "status"))["status"] == "completed"
    assert [m for m, _ in calls] == ["find", "find", "get", "cancel", "get", "get"]
    assert all(q == {"job_id": "one"} for m, q in calls if m != "find")


def test_legacy_optional_echo_and_business_data_are_not_transport_fields():
    from tcode_agent.server.job_protocol import _check_receipt
    _check_receipt({}, {"status": "running"}, "job_id", "x")
    with pytest.raises(ValueError, match="不匹配"):
        _check_receipt({}, {"job_id": "y"}, "job_id", "x")
    with pytest.raises(ValueError, match="不匹配"):
        _check_receipt({"tool": {"inputSchema": {"x-tcode-arguments": "literal"}}},
                       {"status": "completed"}, "job_id", "x")
