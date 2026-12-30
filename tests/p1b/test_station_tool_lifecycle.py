"""Station-admin lifecycle. No real tokens, tool processes or private code."""
import json
from types import SimpleNamespace

import pytest

from test_compute import action, call, data
from test_integration_access import API, connect, invoke, rpc
from test_site_files import operation
from test_mcp_registry import discovery, settings
from tcode_agent.server.compute.catalog import Catalog
from tcode_agent.server.compute.dispatch import Dispatcher
from tcode_agent.server.compute.station import output_budget

PATH = "mcp/config/sum"
TARGETS = "v1/compute/targets"
TOOL = "sum_numbers"


@pytest.fixture
def station(sites, tmp_path, monkeypatch, discovery):
    monkeypatch.setattr(Dispatcher, "claim", lambda *a, **kw: None)
    definition, observed = discovery
    definition["execution"]["cancelTool"] = "cancel_sum"
    cfg = dict(TCODE_MCP_CONFIG=str(tmp_path.resolve() / "lab/mcp.json"))
    with sites(**cfg, TCODE_SITE_FILES="files") as lab:
        yield lab, lab.owner(), definition, observed


def ids(admin):
    return {t["tool"]: t["target_id"] for t in admin.get(TARGETS)["targets"]}


def configure(admin, tool=TOOL, *, status=200, **changes):
    server, = admin.get("mcp/config")["servers"]
    row = server["tool_policies"][tool]
    policy = {k: row[k] for k in ("paused", "integrations", "output_budget")}
    policy.update(changes)
    return admin.call(PATH, "PUT", status=status, **settings(token="", policy_version=server["policy_version"],
                                                           tool_policies={tool: policy}))


@pytest.mark.parametrize("with_budget", [False, True])
def test_rediscovery_never_reopens_a_retired_tool_or_its_old_grants(station, with_budget):
    _, admin, spec, _ = station
    spec["tools"].append(dict(spec["tools"][0], name="stays"))
    if with_budget:
        spec["tools"][0]["output"]["contract"] = "artifact-bundle-v1"
    limit = dict(bytes=2048, members=2) if with_budget else None
    admin.call(PATH, "PUT", **settings())
    keys = ids(admin)
    configure(admin, integrations=True, paused=True, output_budget=limit)
    original = spec["tools"].pop(0)
    admin.call(PATH, "PUT", **settings(token=""))
    spec["tools"].append(original)
    admin.call(PATH, "PUT", **settings(token=""))
    assert ids(admin) == {"stays": keys["stays"]}
    policy = admin.get("mcp/config")["servers"][0]["tool_policies"][TOOL]
    assert policy["paused"] and not policy["integrations"]
    assert policy["output_budget"] == limit
    configure(admin, paused=False)
    assert ids(admin) == keys and admin.get(API)["targets"] == []


def test_whole_service_delete_preserves_retired_methods_terminal_history(station):
    _, admin, spec, _ = station
    spec["tools"].append(dict(spec["tools"][0], name="another"))
    admin.call(PATH, "PUT", **settings())
    previous = ids(admin)
    row = call(admin, "jobs", data(admin, "before-removal", previous["another"]), 201)
    ref = "jobs/" + row["execution_id"]
    call(admin, ref + "/actions", action(row))
    final = call(admin, ref)
    spec["tools"].pop()
    admin.call(PATH, "PUT", **settings(token=""))
    assert "another" not in ids(admin)
    admin.call(PATH, "DELETE", status=409)
    assert ids(admin)[TOOL] == previous[TOOL]
    assert call(admin, ref) == final


def test_presentation_metadata_changes_preserve_contract_and_grants(station):
    lab, admin, spec, _ = station
    admin.call(PATH, "PUT", **settings())
    configure(admin, integrations=True)
    old, = admin.get(TARGETS)["targets"]
    spec["toolDescriptions"] = {TOOL: "Add a list of whole numbers.", "ghost": "unknown"}
    admin.call(PATH, "PUT", **settings(token=""))
    current, = admin.get(TARGETS)["targets"]
    assert current == {**old, "description": "Add a list of whole numbers."}
    assert admin.get("mcp/config")["servers"][0]["tool_policies"][TOOL]["integrations"]
    spec["toolDescriptions"] = {TOOL: {"unexpected": "unsupported"}}
    admin.call(PATH, "PUT", **settings(token=""))
    assert admin.get(TARGETS)["targets"] == [old]


def test_revision_change_pauses_only_replaced_method_until_review(station):
    _, admin, spec, _ = station
    spec["tools"].append(dict(spec["tools"][0], name="another"))
    admin.call(PATH, "PUT", **settings())
    keys = ids(admin)
    configure(admin, integrations=True)
    old = spec["tools"][0]
    spec["tools"][0] = dict(old, inputSchema={**old["inputSchema"], "x-execution-revision": "b" * 64})
    admin.call(PATH, "PUT", **settings(token=""))
    assert ids(admin) == {"another": keys["another"]}
    assert admin.get(API)["targets"] == []
    configure(admin, paused=False)
    assert ids(admin) == keys
    assert admin.get(API)["targets"] == []


def test_one_two_one_history_and_removed_read_only(station):
    lab, admin, spec, _ = station
    admin.call(PATH, "PUT", **settings())
    first = data(admin, "original", "sum")
    row = call(admin, "jobs", first, 201)
    call(admin, "jobs/" + row["execution_id"] + "/actions", action(row))
    spec["tools"].insert(0, dict(spec["tools"][0], name="other"))
    admin.call(PATH, "PUT", **settings(token=""))
    assert ids(admin) == {TOOL: "sum"}
    assert admin.get("mcp/config")["servers"][0]["tool_policies"]["other"]["paused"]
    configure(admin, "other", paused=False)
    mapping = ids(admin)
    assert mapping[TOOL] == "sum"
    assert call(admin, "jobs", first)["execution_id"] == row["execution_id"]
    sibling = data(admin, "sibling", mapping["other"])
    other = call(admin, "jobs", sibling, 201)
    spec["tools"].reverse()
    admin.call(PATH, "PUT", **settings(token=""))
    assert ids(admin) == mapping
    spec["tools"].pop()
    admin.call(PATH, "PUT", status=409, **settings(token=""))
    call(admin, "jobs/" + other["execution_id"] + "/actions", action(other, op="cancel-other"))
    admin.call(PATH, "PUT", **settings(token=""))
    assert ids(admin) == {TOOL: "sum"}
    assert {r["execution_id"] for r in call(admin, "jobs")["jobs"]} == {row["execution_id"], other["execution_id"]}
    assert call(admin, "jobs", sibling)["execution_id"] == other["execution_id"]
    call(admin, "jobs", dict(sibling, request_id="another"), 409)
    admin.create("peer@example.test")
    call(lab.web("peer@example.test"), "jobs/" + other["execution_id"], status=404)


def test_two_to_one_after_restart_and_old_format(sites, tmp_path, discovery):
    spec, _ = discovery
    spec["tools"].append(dict(spec["tools"][0], name="second"))
    path = tmp_path.resolve() / "lab/mcp.json"
    cfg = dict(TCODE_MCP_CONFIG=str(path))
    with sites(**cfg) as lab:
        admin = lab.owner()
        admin.call(PATH, "PUT", **settings())
        original = ids(admin)
        old = json.loads(path.read_text())
        old["sum"]["site_async"].pop("tool_ids", None)
        path.write_text(json.dumps(old))
    with sites(**cfg) as lab:
        admin = lab.owner()
        spec["tools"].pop()
        admin.call(PATH, "PUT", **settings(token=""))
        assert ids(admin) == {TOOL: original[TOOL]}
        assert original["second"] in Catalog().readers
    with sites(**cfg) as lab:
        assert ids(lab.owner()) == {TOOL: original[TOOL]}


def test_pause_only_one_without_rediscovery_but_new_admissions_verify_identity(station):
    lab, admin, spec, observed = station
    spec["tools"].append(dict(spec["tools"][0], name="second"))
    admin.call(PATH, "PUT", **settings())
    keys = ids(admin)
    first = data(admin, "first", keys[TOOL])
    r = call(admin, "jobs", first, 201)
    before = len(observed)
    original = spec["server"]
    spec["server"] = "offline"
    configure(admin, paused=True)
    assert ids(admin) == {"second": keys["second"]}
    assert call(admin, "jobs", first)["execution_id"] == r["execution_id"]
    call(admin, "jobs", dict(first, request_id="new"), 409)
    assert len(observed) == before
    # Changing policy and replaying receipts are local operations. A new
    # admission, even for the unpaused sibling, must verify its provider.
    other = data(admin, "other", keys["second"])
    assert call(admin, "jobs", other, 409)["reason_code"] == "contract_changed"
    assert len(observed) > before
    assert [job["execution_id"] for job in call(admin, "jobs")["jobs"]] == [r["execution_id"]]
    spec["server"] = original
    call(admin, "jobs", other, 201)
    call(admin, "jobs/" + r["execution_id"] + "/actions", action(r))
    configure(admin, paused=False)
    assert ids(admin) == keys
    call(admin, "jobs", dict(first, request_id="new"), 201)


def test_admin_grant_is_opt_in_never_desktop_or_stale(station):
    lab, admin, spec, _ = station
    admin.call(PATH, "PUT", **settings())
    assert not admin.get(API)["targets"]
    grant = dict(name="QA", targets=["sum"], permissions=["submit"], days=1)
    admin.call(API, status=403, **grant)
    configure(admin, integrations=True)
    assert [i["id"] for i in admin.get(API)["targets"]] == ["sum"]
    assert not Catalog().entries["sum"].permits(("instance", admin.tid, admin.uid), True)
    granted = admin.call(API, **grant)
    app = connect(lab, granted)
    assert admin.get(API)["clients"][0]["targets"] == ["sum"]
    query = data(admin, "external-once", "sum")
    receipt = invoke(app, "submit_job", **query)
    assert invoke(app, "get_job", execution_id=receipt["execution_id"])["execution_id"] == receipt["execution_id"]
    configure(admin, paused=True)
    assert not invoke(app, "describe_targets")["targets"]
    assert invoke(app, "lookup_submission", request_id=query["request_id"])["execution_id"] == receipt["execution_id"]
    configure(admin, paused=False, integrations=False)
    assert not admin.get(API)["targets"]
    configure(admin, integrations=True)
    rpc(app, "ping", status=401)
    admin.call(API + "/" + granted["id"] + "/rotate", status=403)
    assert ids(admin)[TOOL] == "sum"
    new = connect(lab, admin.call(API, **grant))
    assert len(invoke(new, "describe_targets")["targets"]) == 1


def test_admin_explicit_file_budget_binding_and_stale_policy(station):
    lab, admin, spec, _ = station
    spec["tools"][0]["output"]["contract"] = "artifact-bundle-v1"
    admin.call(PATH, "PUT", **settings())
    old, = admin.get("mcp/config")["servers"]
    initial = data(admin, "old", "sum")
    for invalid in [dict(bytes=1, members=True), dict(bytes=900000000, members=1),
                    dict(bytes=0, members=1), dict(bytes=10, members=1025)]:
        configure(admin, status=400, output_budget=invalid)
    budget = dict(bytes=1048576, members=5)
    configure(admin, output_budget=budget)
    row = Catalog().entries["sum"]
    assert row.mapping["output_budget"] == budget
    assert output_budget(SimpleNamespace(output_contract="artifact-bundle-v1"), 1, budget) == (1048576, 6)
    assert row.info["target_version"] != initial["target_version"]
    call(admin, "jobs", initial, 409)
    admin.call(PATH, "PUT", status=409, **settings(token="", tool_policies={}, policy_version=old["policy_version"]))
    fresh = data(admin, "current", "sum")
    call(admin, "jobs", fresh, 201)
    configure(admin, status=409, output_budget=None)
    configure(admin, paused=True)
    assert Catalog().entries["sum"].mapping["output_budget"] == budget


def test_invalid_policy_cannot_create_a_tool_or_repurpose_json(station):
    lab, admin, _, _ = station
    admin.call(PATH, "PUT", **settings())
    configure(admin, output_budget=dict(bytes=1200, members=1), status=400)
    configure(admin, integrations="false", status=400)
    configure(admin, headers={}, status=400)
    configure(admin, paused="yes", status=400)
    server, = admin.get("mcp/config")["servers"]
    admin.call(PATH, "PUT", status=400, **settings(token="", policy_version=server["policy_version"],
                                                    tool_policies={"unknown": {}}))
    assert ids(admin) == {TOOL: "sum"}


def test_revoking_dynamic_tool_revokes_file_channel_without_reviving_it(station):
    lab, admin, _, _ = station
    admin.call(PATH, "PUT", **settings())
    configure(admin, integrations=True)
    app = connect(lab, admin.call(API, name="Scoped", targets=["sum"], permissions=["submit", "files"], days=1))
    operation(app, "open")
    configure(admin, paused=True)
    operation(app, "open")
    configure(admin, integrations=False)
    operation(app, "open", 401)
    configure(admin, paused=False, integrations=True)
    operation(app, "open", 401)


def test_other_grants_survive_revoking_one_of_two_methods(station):
    lab, admin, spec, _ = station
    spec["tools"].append(dict(spec["tools"][0], name="second"))
    admin.call(PATH, "PUT", **settings())
    names = ids(admin)
    configure(admin, integrations=True)
    configure(admin, "second", integrations=True)
    app = connect(lab, admin.call(API, name="A", targets=list(names.values()), permissions=["submit"], days=1))
    assert len(invoke(app, "describe_targets")["targets"]) == 2
    configure(admin, integrations=False)
    configure(admin, integrations=True)
    assert [t["target_id"] for t in invoke(app, "describe_targets")["targets"]] == [names["second"]]
    assert ids(admin) == names


def test_optional_input_with_json_result_never_issues_an_empty_file_grant(station):
    lab, admin, spec, _ = station
    tool = spec["tools"][0]
    tool["inputSchema"]["properties"]["data"] = {
        "type": "object", "properties": {"kind": {"const": "artifact"}, "artifact_id": {"type": "string"}},
        "required": ["kind", "artifact_id"], "additionalProperties": False,
    }
    tool["files"] = [dict(pointer="/data", kind="file", transport="artifact")]
    admin.call(PATH, "PUT", **settings())
    result = call(admin, "jobs", data(admin, "no-file", "sum"), 201)
    assert call(admin, "jobs/" + result["execution_id"])["execution_id"] == result["execution_id"]


def test_reject_a_mixed_file_branch_during_registration(station):
    lab, admin, spec, _ = station
    tool = spec["tools"][0]
    tool["inputSchema"]["properties"]["blob"] = {
        "type": "object", "properties": {"kind": {"const": "artifact"}, "artifact_id": {"type": "string"}},
    }
    tool["inputSchema"]["oneOf"] = [{"required": ["blob"]}, {"required": ["numbers"]}]
    tool["files"] = [dict(pointer="/blob", kind="file", transport="artifact")]
    admin.call(PATH, "PUT", status=502, **settings())
    assert not admin.get("mcp/config")["servers"]


def test_pause_between_preflight_and_commit_does_not_admit_a_task(station, monkeypatch):
    from tcode_agent.server.compute.gateway import Gateway
    from tcode_agent.server.compute.mcp_config import registry

    lab, admin, _, _ = station
    admin.call(PATH, "PUT", **settings())
    payload = data(admin, "draft", "sum")
    # Snapshot the two admin-approved states, then make the pause visible
    # as the worker responds. Do not re-enter the test client's event loop.
    configure(admin, paused=True)
    paused = registry().read_bytes()
    configure(admin, paused=False)
    normal = Gateway.invoke

    async def intercept(*args, **kwargs):
        result = await normal(*args, **kwargs)
        registry().write_bytes(paused)
        return result

    with monkeypatch.context() as scope:
        scope.setattr(Gateway, "invoke", intercept)
        assert call(admin, "jobs", payload, 409)["reason_code"] == "admission_paused"
    assert not call(admin, "jobs")["jobs"]
    configure(admin, paused=False)
    accepted = call(admin, "jobs", payload, 201)
    assert accepted["execution_id"] == call(admin, "jobs", payload)["execution_id"]
    assert len(call(admin, "jobs")["jobs"]) == 1


def test_replacing_a_service_never_revives_a_credential(station):
    lab, admin, _, _ = station
    admin.call(PATH, "PUT", **settings())
    configure(admin, integrations=True)
    app = connect(lab, admin.call(API, name="Old", targets=["sum"], permissions=["submit"], days=1))
    rpc(app, "ping")
    admin.call(PATH, "PUT", **settings(token="new-token-" * 4))
    assert not admin.get(API)["targets"]
    configure(admin, integrations=True)
    rpc(app, "ping", status=401)


@pytest.mark.parametrize("files", [False, True])
def test_public_examples_register_from_published_methods_only(sites, tmp_path, files):
    from test_compute import file_relay, service

    with file_relay() as relay, service(tmp_path, relay if files else None, token=relay.secret) as (port, _):
        name = "report" if files else "numbers"
        with sites(TCODE_MCP_CONFIG=str(tmp_path.resolve() / "lab/mcp.json"), TCODE_SITE_FILES="lab") as lab:
            admin = lab.owner()
            admin.call("mcp/config/" + name, "PUT",
                       **settings(url=f"http://127.0.0.1:{port}/mcp", token=relay.secret))
            server, = admin.get("mcp/config")["servers"]
            tool, = server["tools"]
            assert server["tool_policies"][tool]["file_output"] is files
            assert ids(admin) == {tool: name}
            assert not admin.get(API)["targets"] and not call(admin, "jobs")["jobs"]
