"""Public MCP policy tests. No remote worker, private package or model is started."""
import json
from types import SimpleNamespace

import pytest

from test_compute import EXAMPLES, config
from test_site_files import operation, upload
from tcode_agent.maintenance import runtime
from tcode_agent.protocol.compute import input_fact
from tcode_agent.server.compute.clients import MCP, identify
from tcode_agent.server.compute.dispatch import Dispatcher
from tcode_agent.server.compute.gateway import Gateway, public_result
from tcode_agent.server.compute.catalog import Catalog, Rejected
from tcode_agent.server.compute.station import registered_output, verify_grant
from tcode_agent.server.compute.storage import find

API = "v1/integrations"
NAME = "fixture-new-420"


def test_standalone_site_client_private_ca(tmp_path, monkeypatch):
    """The CLI verifies the explicit issuer before prompting. It never disables TLS checks."""
    import getpass
    import runpy
    import ssl
    import sys

    import httpx

    from tcode_agent.server.self_host import SiteTLS

    cli = str(EXAMPLES / "site_client.py")
    origin = "https://192.168.1.37:8888"
    ca = SiteTLS(tmp_path, "192.168.1.37").ca
    values = []
    monkeypatch.setattr(getpass, "getpass", lambda _: values.append("prompt") or "tc1." + "x" * 43)
    monkeypatch.setattr(sys, "argv", [cli, origin, "--ca-file", str(tmp_path / "missing"), "targets"])
    with pytest.raises(FileNotFoundError):
        runpy.run_path(cli, run_name="__main__")
    assert not values

    def transport(*, verify, trust_env):
        assert not trust_env and verify.check_hostname and verify.verify_mode == ssl.CERT_REQUIRED
        assert verify.get_ca_certs(binary_form=True) == [ssl.PEM_cert_to_DER_cert(ca.read_text())]
        values.append("trusted")
        raise RuntimeError("transport configured")

    monkeypatch.setattr(httpx, "HTTPTransport", transport)
    monkeypatch.setattr(sys, "argv", [cli, origin, "--ca-file", str(ca), "targets"])
    with pytest.raises(RuntimeError, match="transport configured"):
        runpy.run_path(cli, run_name="__main__")
    assert values == ["trusted"]


def create(web, permissions=("submit", "files", "cancel"), status=200):
    return web.call(API, name="CI access", targets=[NAME], permissions=list(permissions), days=1, status=status)


def connect(s, info):
    return SimpleNamespace(client=s.client(), auth={"Authorization": "Bearer " + info["token"]})


def rpc(who, method, status=200, **params):
    result = who.client.post(MCP, headers=who.auth,
                             json={"id": 1, "jsonrpc": "2.0", "method": method, "params": params})
    assert result.status_code == status, result.text[:120]
    if status == 200:
        assert "result" in result.json(), result.text[:150]
        return result.json()["result"]


def invoke(who, name, fail=None, **params):
    result = rpc(who, "tools/call", name=name, arguments=params)
    assert result["isError"] is (fail is not None), str(result)[:200]
    data = result["structuredContent"]
    if fail:
        assert data["status"] == fail
    return data


def registry(home, reads=False, writes=False):
    env = config(home, files=reads)
    path = home / "compute.json"
    settings = json.loads(path.read_text())
    entry = settings["targets"][0]
    definition = json.loads((EXAMPLES / entry["declaration"]).read_text())
    target = definition["targets"][0]
    target["tools"][0]["output"]["contract"] = "artifact-bundle-v1" if writes else "json"
    entry.update(id=NAME, integrations=True, token_env="TCODE_COMPUTE_FIXTURE", declaration=str(home / "contract.json"))
    (home / "contract.json").write_text(json.dumps(definition))
    path.write_text(json.dumps(settings))
    return env


@pytest.fixture(autouse=True)
def no_dispatch(monkeypatch):
    async def describe(self, target, context, timeout, action, arguments, **kw):
        assert action == "describe"
        return {}

    monkeypatch.setattr(Gateway, "invoke", describe)
    monkeypatch.setattr(Dispatcher, "claim", lambda *args, **kw: None)


def test_station_reports_the_same_safe_field_before_admission(sites, tmp_path):
    with sites(**registry(tmp_path)) as station:
        web = station.owner()
        client = connect(station, create(web))
        spec = invoke(client, "describe_targets", target_id=NAME)
        req = dict(request_id="bad-data", target_id=NAME, target_version=spec["target_version"],
                   contract_digest=spec["contract_digest"], digest_profile="jcs-v1",
                   origin_ref="input", output_contract="json", inputs=[])
        for args, path in ((dict(numbers=[1, "private-value"]), "numbers.1"),
                           ({"numbers": [1, 2], "private-name": "private-value"}, "arguments"),
                           ({}, "numbers")):
            req["parameters"] = args
            a = invoke(client, "submit_job", fail=400, **req)
            b = web.call("v1/compute/jobs", status=400, **req)
            assert a["reason_code"] == b["reason_code"] == "invalid_request"
            assert a["argument_error"] == b["argument_error"]
            assert a["argument_error"]["field"] == path and a["argument_error"]["message"]
            assert "private-" not in str([a, b])
        denied = invoke(connect(station, create(web, ("files",))), "submit_job", fail=403, **req)
        assert "argument_error" not in denied
        assert not web.get("v1/compute/jobs")["jobs"]


@pytest.mark.parametrize("rule,values,reason", [
    ("anyOf", {}, "至少提供其中一项"),
    ("oneOf", {"document": "private-value", "text": "private-value"}, "只能提供其中一项"),
])
def test_choice_errors_explain_declared_alternatives_without_echoing_input(rule, values, reason):
    from tcode_agent.server.compute.catalog import FieldError, validate_parameters

    schema = {"type": "object", "properties": {"document": {}, "text": {}},
              rule: [{"required": ["document"]}, {"required": ["text"]}]}
    with pytest.raises(FieldError) as exc:
        validate_parameters(schema, values)
    message = exc.value.public()["message"]
    assert "document" in message and "text" in message and reason in message
    assert "private-" not in message
    schema[rule] = [{"required": ["undeclared"]}, {"required": ["other"]}]
    with pytest.raises(FieldError) as exc:
        validate_parameters(schema, {})
    assert "undeclared" not in str(exc.value.public())


def test_external_grants_rotate_revoke_and_cannot_use_account(sites, tmp_path):
    with sites(**registry(tmp_path)) as s:
        web = s.owner()
        issued = create(web, ())
        one = connect(s, issued)
        assert web.get(API)["clients"][0]["id"] == issued["id"]
        assert "token" not in web.get(API)["clients"][0]
        assert rpc(one, "initialize", protocolVersion="2025-06-18")["protocolVersion"] == "2025-06-18"
        assert {t["name"] for t in rpc(one, "tools/list")["tools"]} == {
            "describe_targets", "lookup_submission", "get_job"}
        invoke(one, "submit_job", fail=403)
        invoke(one, "cancel_job", fail=403)
        assert one.client.get("/api/auth/me", headers=one.auth).status_code >= 400
        assert one.client.get("/api/v1/compute/targets", headers=one.auth).status_code >= 400
        assert web.client.post(MCP, headers=one.auth, json={}).status_code == 401
        replacement = web.call(API + "/" + issued["id"] + "/rotate")
        rpc(one, "ping", status=401)
        two = connect(s, replacement)
        assert rpc(two, "ping") == {}
        web.call(API + "/" + issued["id"], "DELETE")
        rpc(two, "ping", status=401)
        assert web.get(API)["clients"] == []


@pytest.mark.parametrize("reads,writes", [(False, False), (False, True), (True, False), (True, True)])
def test_independent_input_and_output_rights(sites, tmp_path, reads, writes):
    env = registry(tmp_path, reads, writes)
    with sites(**env, TCODE_SITE_FILES="files") as s:
        web = s.owner()
        if reads or writes:
            create(web, ("submit",), 422)
        issued = create(web)
        who = connect(s, issued)
        peer = connect(s, create(web))
        target = invoke(who, "describe_targets", target_id=NAME)
        request = dict(request_id="orig", target_id=NAME, target_version=target["target_version"],
                       contract_digest=target["contract_digest"], digest_profile="jcs-v1",
                       output_contract=target["output"]["contract"], origin_ref="demo",
                       parameters=dict(numbers=[23, 47]), inputs=[])
        if reads:
            ref = upload(who, b"sample")
            other = upload(web, b"private", "private.txt")
            binding = operation(who, "open")["binding"]
            member = operation(who, "stat", binding=binding, ref=ref)
            operation(who, "stat", 403, binding=binding, ref=other)
            operation(peer, "stat", 403, binding=operation(peer, "open")["binding"], ref=ref)
            operation(who, "list", 403, binding=binding)
            request.update(parameters={"input_file": dict(kind="artifact", artifact_id=ref["artifact_id"])},
                           inputs=[input_fact("/input_file", member)])
        entry = invoke(who, "submit_job", **request)
        assert entry["source"] == "integration" and entry["file_required"] == (reads or writes)
        assert entry["allowed_actions"] == (["cancel"] if reads else [])
        key = entry["execution_id"]
        assert invoke(who, "submit_job", **request)["execution_id"] == key
        invoke(peer, "lookup_submission", fail=404, request_id="orig")
        invoke(peer, "get_job", fail=404, execution_id=key)
        invoke(who, "submit_job", fail=409, **{**request, "origin_ref": "changed"})
        if not reads and not writes:
            assert not (s.root / ".tcode/site-files").exists()
        else:
            service = runtime.current().compute
            with service.store.open() as db:
                row = find(db, key)
            spec = json.loads(row["approved_spec_ref"])
            assert (spec["grant"]["objects"] > 0) == writes
            from tcode_agent.server.compute.station import file_access, ownership
            access = file_access(ownership(row), expected=spec["grant"])
            with access.store._connection() as db:
                assert verify_grant(db, row, spec) == "reading"
        renewed = connect(s, web.call(API + "/" + issued["id"] + "/rotate"))
        assert invoke(renewed, "lookup_submission", request_id="orig")["execution_id"] == key
        web.call(API + "/" + issued["id"], "DELETE")
        rpc(renewed, "ping", status=401)
        assert web.get("v1/compute/jobs/" + key)["execution_id"] == key

def test_desktop_opt_in_does_not_grant_integrations(sites, tmp_path):
    env = registry(tmp_path)
    src = tmp_path / "compute.json"
    values = json.loads(src.read_text())
    values["targets"][0].pop("integrations")
    src.write_text(json.dumps(values))
    with sites(**env) as s:
        web = s.owner()
        assert web.get(API)["targets"] == []
        create(web, (), 403)


def test_desktop_site_session_preserves_station_ownership_and_submission_channel(sites, tmp_path):
    """Admission only. An isolated queue never invokes a compute tool."""
    from test_surface import start
    from test_workbench import desktop

    with sites(**registry(tmp_path)) as s:
        web = s.owner()
        _, sid = start(s, web)
        device = desktop(s, web)
        url = "/api/v1/compute/jobs"
        auth = {**device.headers, "X-TCode-Session": sid}
        target = web.get("v1/compute/targets/" + NAME)
        task = dict(request_id="via-device", target_id=NAME, target_version=target["target_version"],
                    contract_digest=target["contract_digest"], digest_profile="jcs-v1",
                    output_contract=target["output"]["contract"], origin_ref="session",
                    parameters={"numbers": [23, 47]}, inputs=[])
        missing = {**auth, "X-TCode-Session": "missing"}
        assert device.client.post(url, headers=missing, json=task).status_code == 404
        assert not web.get("v1/compute/jobs")["jobs"]
        result = device.client.post(url, headers=auth, json=task)
        assert result.status_code == 201, result.text[:150]
        key = result.json()["execution_id"]
        assert device.client.post(url, headers=auth, json=task).json()["execution_id"] == key
        item, = web.get("v1/compute/jobs")["jobs"]
        assert item["source"] == "site" and item["submitted_via"] == "desktop"
        assert item["execution_id"] == key
        assert web.get("v1/compute/jobs/" + key)["submitted_via"] == "desktop"


def numbers(who, request_id="once"):
    target = invoke(who, "describe_targets", target_id=NAME)
    return dict(request_id=request_id, target_id=NAME, target_version=target["target_version"],
                contract_digest=target["contract_digest"], digest_profile="jcs-v1",
                output_contract=target["output"]["contract"], origin_ref="demo",
                parameters=dict(numbers=[12, 7]), inputs=[])


def update_json(path, change):
    obj = json.loads(path.read_text())
    change(obj["targets"][0])
    path.write_text(json.dumps(obj))


def test_replay_uses_original_route_and_limits_but_checks_current_authority(sites, tmp_path):
    from tcode_agent.server.compute.clients import check_dispatch
    from fastapi import HTTPException

    env = registry(tmp_path)
    config_path = tmp_path / "compute.json"
    declaration = tmp_path / "contract.json"
    update_json(declaration, lambda t: t.update(dynamic_headers={
        "X-Project": {"variable": "project", "description": "authorized destination"}}))
    update_json(config_path, lambda t: t.update(values={"project": ["one", "two"]}, context_revision="r1"))
    with sites(**env) as s:
        web = s.owner()
        grant = create(web)
        who = connect(s, grant)
        context = dict(context_revision="r1", values={"project": "one"})
        request = dict(numbers(who), call_context=context, time_limits={"run_ms": 4000})
        row = invoke(who, "submit_job", **request)
        execution = row["execution_id"]
        info = runtime.current().compute
        with info.store.open() as db:
            recorded = find(db, execution)
            scope = tuple(recorded[k] for k in ("instance_id", "tenant_id", "user_id"))
        target = Catalog().entries[NAME]
        check_dispatch(grant["id"], scope, target)
        for patch in [dict(call_context=dict(context, values={"project": "two"})),
                      dict(time_limits={"run_ms": 4001})]:
            invoke(who, "submit_job", fail=409, **{**request, **patch})
        for values, code in [({"project": "undeclared"}, 403), ({"project": "one", "extra": "x"}, 400)]:
            bad = dict(request, request_id="new", call_context=dict(context, values=values))
            invoke(who, "submit_job", fail=code, **bad)
            invoke(who, "lookup_submission", fail=404, request_id="new")
        who = connect(s, web.call(API + "/" + grant["id"] + "/rotate"))
        check_dispatch(grant["id"], scope, target)
        update_json(config_path, lambda t: t.update(revision="r2", time_limits={"run_ms": 3000, "queue_ms": 1000, "total_ms": 5000}))
        again = invoke(who, "submit_job", **request)
        assert again["execution_id"] == execution and again["time_limits"] == row["time_limits"]
        assert again["reason_code"] == "contract_changed" and not again["allowed_actions"]
        invoke(who, "submit_job", fail=409, **dict(request, request_id="new"))
        clear = declaration.read_text()
        update_json(declaration, lambda t: t["tools"][0].pop("files"))
        assert invoke(who, "describe_targets") == {"targets": []}
        invoke(who, "describe_targets", fail=409, target_id=NAME)
        declaration.write_text(clear)
        assert invoke(who, "lookup_submission", request_id="once")["execution_id"] == execution
        update_json(config_path, lambda t: t.update(integrations=False))
        invoke(who, "get_job", fail=404, execution_id=execution)
        with pytest.raises(HTTPException):
            check_dispatch(grant["id"], scope, Catalog().entries[NAME])
        web.call(API + "/" + grant["id"], "DELETE")
        with pytest.raises(HTTPException):
            check_dispatch(grant["id"], scope, target)
        assert web.get("v1/compute/jobs/" + execution)["execution_id"] == execution


def test_only_one_registered_manifest_can_be_reported(sites, tmp_path, monkeypatch):
    from tcode_agent.server import site_files

    with sites(**registry(tmp_path, writes=True), TCODE_SITE_FILES="files") as s:
        web = s.owner()
        who = connect(s, create(web))
        req = numbers(who)
        row = invoke(who, "submit_job", **req)
        service = runtime.current().compute
        with service.store.open() as db:
            snapshot = dict(find(db, row["execution_id"]))
        receipt = dict(id="sample", size=3, ref={"version": "v1"}, count=1,
                       manifest={"kind": "artifact_bundle", "files": [{"name": "text"}]})
        actor = identify(who.auth["Authorization"].removeprefix("Bearer "))
        record = registered_output(receipt)
        snapshot.update(execution_state="succeeded", publication_state="published")
        def inspect(**patch):
            return service.view(dict(snapshot, result_ref=json.dumps(dict(record, **patch))), actor)

        # The actual file store has no matching grant publication, regardless of claimed success.
        assert not inspect()["result_available"]
        monkeypatch.setattr(site_files, "inspect_output", lambda actor, grant, publication: receipt)
        clean = inspect()
        assert clean["result_available"] and clean["artifact"] == record
        assert record["source"] == "site" and record["verification"] == "registered"
        assert record["conclusion"] == "unconfirmed"
        for patch in [dict(verification="verified"), dict(conclusion="confirmed"), dict(source="unregistered"),
                      dict(original_verified=True), dict(publication="other"), dict(size=4), dict(count=2),
                      dict(manifest_digest="mismatch"), dict(ref={"version": "v2"})]:
            bad = inspect(**patch)
            assert not bad["result_available"] and "artifact" not in bad
        snapshot["publication_state"] = "pending"
        assert not inspect()["result_available"]


def test_nested_member_names_require_the_same_sealed_input(monkeypatch):
    from tcode_agent.server.compute import station

    row = dict(instance_id="site", tenant_id="lab", user_id="one")
    actor = object()
    manifest = dict(name="folder", kind="artifact_bundle",
                    files=[dict(relative_path="reports/notes.txt", size=1, sha256="a" * 64)])
    ref = dict(kind="artifact_bundle", bundle_id="b1", version="v1")
    receipt = dict(ref=ref, manifest=manifest, size=1)
    item = input_fact("/folder", receipt)
    spec = dict(grant={"scope": "pinned"}, request=dict(inputs=[item]))
    calls = []

    def access(scope, **options):
        assert scope == ("site", "lab", "one") and options == dict(actor=actor, expected=spec["grant"])
        return "permitted"

    def stat(handle, method, **kw):
        assert handle == "permitted" and method == "stat" and kw == dict(ref=ref)
        calls.append(1)
        return receipt

    monkeypatch.setattr(station, "file_access", access)
    monkeypatch.setattr(station, "invoke", stat)
    project = lambda data: station.checked_json_result(row, spec, data, actor)
    data = {"reports": ["reports/notes.txt"] * 2}
    assert project({"count": 1}) == {"count": 1} and not calls
    assert project(data) == data and len(calls) == 1
    for bad in (data, {"reports/notes.txt": True}, {"path": "reports/notes.txt"},
                {"reports": ["not-authorized/notes.txt"]}):
        with pytest.raises(Rejected):
            public_result(bad)
        if bad != data:
            with pytest.raises(Rejected):
                project(bad)
    for bad in ("/absolute", "../bad", "d:/bad", r"dir\file", "dir//file", "https://x", "Bearer a/b"):
        with pytest.raises(Rejected):
            public_result({"reports": [bad]}, input_member=lambda _: True)
    receipt["ref"] = {**ref, "version": "v2"}
    with pytest.raises(Rejected):
        project(data)
    receipt["ref"] = ref
    manifest["files"][0]["sha256"] = "b" * 64
    with pytest.raises(Rejected):
        project(data)
    spec["request"]["inputs"] = []
    with pytest.raises(Rejected):
        project(data)


def test_json_tools_cannot_self_certify_evidence():
    assert public_result({"sum": 19})["sum"] == 19
    for field in ("verified", "verification", "ORIGINAL_VERIFIED", "evidence_verified", "verified_by"):
        with pytest.raises(Rejected, match="invalid_result"):
            public_result({"data": [{field: True}]})
