"""Public file contract and authorization invariants. No running MCP is required."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from tcode_agent.protocol.compute import file_fields, valid_inputs
from tcode_agent.server.compute import worker
from tcode_agent.server.compute.catalog import Rejected


def entry(pointer, kind):
    return dict(pointer=pointer, kind=kind, transport="artifact")


def field(kind):
    return dict(type="object", properties={"kind": {"const": kind}})


def selected(pointer, directory=False, **changes):
    ref = dict(kind="artifact_bundle", bundle_id="folder") if directory else dict(kind="artifact", artifact_id="item")
    return ref, SimpleNamespace(pointer=pointer, ref=dict(ref, version="v1", service_id="lab", space_id="s1", **changes))


def test_file_or_directory_choice_and_exact_values():
    files = [entry("/source", "file_or_directory")]
    prop = dict(oneOf=[field("artifact"), field("artifact_bundle")])
    schema = dict(properties={"source": prop}, required=["source"])
    for directory in (True, False):
        value, item = selected("/source", directory)
        task = SimpleNamespace(inputs=[item], parameters={"source": value})
        assert valid_inputs(files, schema, task, files_only=True)
        for wrong in [None, "/local/file", [value], dict(value, path="/other"), {}]:
            task.parameters["source"] = wrong
            assert not valid_inputs(files, schema, task, files_only=True)
    prop["oneOf"] = [field("artifact"), field("artifact")]
    with pytest.raises(ValueError):
        file_fields(files, schema)


def test_file_alternatives_distinguish_at_least_one_and_exactly_one():
    fields = [entry("/a", "file"), entry("/b", "file"), entry("/c", "file")]
    schema = dict(properties={k: field("artifact") for k in "abc"},
                  anyOf=[dict(required=["a", "b"]), dict(required=["c"])])
    values = [selected("/" + k) for k in "abc"]
    task = SimpleNamespace(inputs=[x[1] for x in values], parameters=dict(zip("abc", [x[0] for x in values])))
    assert valid_inputs(fields, schema, task, files_only=True)
    schema["oneOf"] = schema.pop("anyOf")
    assert not valid_inputs(fields, schema, task, files_only=True)
    task.inputs.pop()
    del task.parameters["c"]
    assert valid_inputs(fields, schema, task, files_only=True)
    task.inputs.pop()
    del task.parameters["b"]
    assert not valid_inputs(fields, schema, task, files_only=True)


def test_list_and_single_choice_are_exclusive_scoped_and_ordered():
    files = [entry("/input", "file"), entry("/items", "file")]
    schema = dict(properties=dict(input=field("artifact"), items=dict(type="array", items=field("artifact"), maxItems=2)),
                  oneOf=[dict(required=["input"]), dict(required=["items"])])
    a, item = selected("/items/0")
    b, other = selected("/items/1")
    task = SimpleNamespace(inputs=[item, other], parameters={"items": [a,b]})
    assert valid_inputs(files, schema, task, files_only=True)
    task.inputs.reverse()
    assert not valid_inputs(files, schema, task, files_only=True)
    task.inputs.reverse()
    other.ref["space_id"] = "s2"
    assert not valid_inputs(files, schema, task, files_only=True)
    other.ref["space_id"] = "s1"
    c, extra = selected("/input")
    task.parameters["input"] = c
    task.inputs.insert(0, extra)
    assert not valid_inputs(files, schema, task, files_only=True)
    task.parameters = {"input": c}
    task.inputs = [extra]
    assert valid_inputs(files, schema, task, files_only=True)
    task.parameters["hidden"] = "ambient"
    assert not valid_inputs(files, schema, task, files_only=True)


@pytest.mark.parametrize("lookup", [False, True])
def test_renew_rereads_pending_proof_but_never_replays_rotation(monkeypatch, lookup):
    import json
    import time

    key = "exec-" + "1" * 32
    cmd = dict(execution=key, gateway="job", stamp=int(time.time()))
    if lookup:
        cmd["lookup"] = True
    active = Mock(side_effect=[Rejected(503, "recovery_required"), HTTPException(403)])
    rotate = Mock()
    monkeypatch.setattr(worker, "_active", active)
    monkeypatch.setattr(worker, "invoke", rotate)
    with pytest.raises(HTTPException) as denied:
        worker._renew(json.dumps(cmd).encode(), "invalid")
    assert denied.value.status_code == 403
    assert active.call_count == 2
    assert all(c.args == (key,) and c.kwargs == {"lookup": lookup} for c in active.call_args_list)
    rotate.assert_not_called()


def test_receipt_confirmation_race_never_replays_or_widens_access(monkeypatch):
    key = "exec-" + "1"*32
    gate = Mock()
    monkeypatch.setattr(worker, "_active", gate)
    monkeypatch.setattr(worker, "ownership", lambda row: row)
    valid = ("scope", {"id": "job"}, None, None)
    gate.side_effect = [Rejected(503, "recovery_required"), valid]
    worker.guard("scope", key, "job")
    assert gate.call_count == 2
    for error, status, calls in [
        (Rejected(503, "recovery_required"), 503, 4),
        (Rejected(403, "forbidden"), 403, 1),
        (Rejected(409, "contract_changed"), 403, 1),
        (HTTPException(403), 403, 1),
    ]:
        gate.reset_mock()
        gate.side_effect = error
        with pytest.raises(HTTPException) as failure:
            worker.guard("scope", key, "job")
        assert (failure.value.status_code, gate.call_count) == (status, calls)
    gate.side_effect = [Rejected(503, "recovery_required"), valid]
    with pytest.raises(HTTPException) as changed:
        worker.guard("other", key, "job")
    assert changed.value.status_code == 403


def test_client_import_only_for_enabled_site(monkeypatch):
    from tcode_agent.server import job_protocol
    from tcode_agent.server.compute import api

    fake = SimpleNamespace(scope={"profile":"full"})
    monkeypatch.setattr(api, "current", lambda:fake)
    monkeypatch.setattr(api, "Catalog", lambda:None)
    monkeypatch.setattr(api, "find_spec", lambda name:True)
    load = Mock(side_effect=ImportError("not installed"))
    monkeypatch.setattr(job_protocol, "_client_dependencies", load)
    monkeypatch.delenv(api.CONFIG, raising=False)
    api.start(None)
    load.assert_not_called()
    monkeypatch.setenv(api.CONFIG, "enabled")
    api.start(None)
    load.assert_called_once()
    assert not hasattr(fake, "compute")
