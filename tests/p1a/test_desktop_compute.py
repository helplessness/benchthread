"""P4-A. Local references are independent of site execution and of chat history."""

import asyncio
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Response
from test_drafts import page, seed

from tcode_agent.server import desktop_compute as api
from tcode_agent.server import workdirs


@pytest.fixture
def machine(desktop, monkeypatch):
    with desktop() as (root, owner, _):
        secret_text = "NEVER-FORWARD-CHAT"
        seed(root, owner, messages=[{"role": "user", "content": secret_text}])
        window = page(owner)
        first = dict(
            site="lab", binding="a" * 64, origin="https://lab.test", tenant="lab", instance="S1", user="u-a"
        )
        second = dict(first, site="other", binding="b" * 64, origin="https://other.test", instance="S2")
        info = dict(
            profile="jcs-v1",
            target_id="sum",
            target_version="v1",
            input_schema={
                "required": ["numbers"],
                "properties": {"numbers": {"type": "array", "items": {"type": "integer"}}},
            },
            files=[],
            output={"contract": "json"},
        )
        record = api.digest(info)
        info.update(contract_digest=record, tool="sum_numbers", external=True)
        body = dict(
            request_id="same",
            origin_ref="origin-a",
            target_id="sum",
            target_version="v1",
            digest_profile="jcs-v1",
            parameters={"numbers": [2, 4]},
            inputs=[],
            contract_digest=record,
            output_contract="json",
        )
        env = SimpleNamespace(
            sites=[first, second],
            events=[],
            root=root,
            owner=owner,
            window=window,
            task=body,
            jobs={},
            info=info,
            lose=True,
            before=lambda op: None,
        )
        path = workdirs.workspace_state_db_path(str(root))

        def refs():
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                db.row_factory = sqlite3.Row
                if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='desktop_compute_refs'").fetchone():
                    return []
                return [dict(x) for x in db.execute("SELECT * FROM desktop_compute_refs")]

        def call(action, dst=first, **opts):
            target = {"site": dst["site"], "binding": dst["binding"]}
            payload = api.Operation(action=action, target=target, **opts)
            result = Response()
            answer = asyncio.run(api.desktop_compute(payload, window, result))
            assert result.headers["cache-control"] == "private, no-store"
            return answer

        async def handle(action, **kw):
            if action == "compute-sites":
                return env.sites
            assert action == "compute"
            remote = next(x for x in env.sites if kw["target"]["binding"] == x["binding"])
            text = json.dumps(kw)
            assert not any(
                s in text for s in [secret_text, "demo", str(root), owner.user_id, "session_id", "workspace_id"]
            )
            op = kw["op"]
            identity = api._identity(remote)
            env.events.append([remote["instance"], op])
            env.before(op)
            if op == "targets/sum":
                value = dict(env.info)
            elif op == "jobs":
                assert refs()[-1]["state"] == "pending"
                task = api.Submission.model_validate(kw["body"])
                assert task.parameters == body["parameters"]
                if env.lose == "preflight":
                    return dict(
                        status=503, reason="temporarily_unavailable", acceptance="rejected", request_id="same"
                    )
                assert identity not in env.jobs
                key = "exec-" + ("1" if remote == first else "2") * 32
                value = dict(
                    instance_id=remote["instance"],
                    execution_id=key,
                    origin_ref=task.origin_ref,
                    target_id="sum",
                    target_version="v1",
                    revision=1,
                    attempt=1,
                    acceptance="accepted",
                    request_id="same",
                    request_digest=task.checksum(identity),
                )
                env.jobs[identity] = value
                if env.lose == "stale":
                    raise api.site.InferenceError("context_stale")
                if env.lose == "wrong":
                    return dict(status=201, value={**value, "target_id": "other"})
                if env.lose:
                    raise api.site.InferenceError("unavailable")
            elif op == "requests/same":
                if identity not in env.jobs:
                    return {"status": 404}
                value = env.jobs[identity]
            else:
                assert op == "jobs?after=0&limit=10" and kw["body"] is None
                value = {"jobs": ([env.jobs[identity]] if identity in env.jobs else []), "next": None}
            return dict(status=201 if op == "jobs" else 200, value=value)

        env.call = call
        env.refs = refs
        env.submit = lambda **kw: call("submit", workspace_id="demo", session_id="same", task=body, **kw)
        monkeypatch.setattr(api.site, "available", lambda: True)
        monkeypatch.setattr(api.site, "call", handle)
        yield env


def test_lost_reply_is_reconciled_only_with_original_subject(machine):
    a = machine
    assert all("user" not in x for x in a.call("sites")["sites"])
    assert a.call("jobs")["value"] == {"jobs": [], "next": None, "pending": []}
    with pytest.raises(HTTPException) as e:
        a.submit()
    assert e.value.status_code == 503
    before = a.refs()
    assert len(before) == 1 and before[0]["state"] == "pending"
    assert "numbers" not in json.dumps(before)
    first, second = a.sites
    a.sites[0] = dict(first, user="B", binding="c" * 64)
    assert a.call("jobs", dst=a.sites[0])["value"]["pending"] == []
    assert a.call("request", dst=a.sites[0], key="same")["status"] == 404
    with pytest.raises(HTTPException):
        a.submit()
    assert not a.call("jobs", dst=second)["value"]["pending"]
    a.sites[0] = dict(first, binding="d" * 64)
    assert a.call("jobs", dst=a.sites[0])["value"]["pending"][0]["request_digest"] == before[0]["digest"]
    row = a.call("request", dst=a.sites[0], key="same")["value"]
    assert a.refs() == before
    for field in ("origin_ref", "target_id", "request_digest", "target_version"):
        expected = row[field]
        row[field] = "mismatch"
        with pytest.raises(HTTPException):
            a.call("reconcile", dst=a.sites[0], key="same")
        row[field] = expected
        assert a.refs() == before
    assert row == a.call("reconcile", dst=a.sites[0], key="same")["value"]
    assert not a.call("jobs", dst=a.sites[0])["value"]["pending"]
    assert row == a.submit(dst=a.sites[0])["value"]
    assert a.refs()[0]["execution_id"] == row["execution_id"]
    assert a.events.count(["S1", "jobs"]) == 1
    a.task["parameters"] = {"numbers": [3, 3]}
    with pytest.raises(HTTPException):
        a.submit(dst=a.sites[0])
    assert a.events.count(["S1", "jobs"]) == 1
    print(
        "P4_LOCAL",
        json.dumps(
            dict(
                request=row["request_id"],
                source=before[0]["source"],
                generation=before[0]["generation"],
                outgoing=a.events,
                execution=row["execution_id"],
            )
        ),
    )


def test_deleted_source_does_not_reassign_or_cancel(machine):
    a = machine
    a.lose = False
    row = a.submit()["value"]
    before = a.refs()
    workdirs.set_workspace_state(str(a.root), a.owner, status="deleted")
    assert row == a.call("request", key="same")["value"]
    assert row == a.call("jobs")["value"]["jobs"][0]
    with pytest.raises(HTTPException):
        a.submit()
    assert before == a.refs()
    assert len(a.jobs) == 1 and not any("actions" in p for _, p in a.events)
    print("P4_DELETED", json.dumps(dict(unchanged=True, remote=list(a.jobs.values()), ops=a.events)))


@pytest.mark.parametrize(
    "fault", ["expired", "untrusted", "external", "wrong_hash", "inject", "changed_generation"]
)
def test_stale_prepare_does_not_send(machine, fault):
    a = machine
    if fault == "untrusted":
        a.window.scope["headers"].pop()
    elif fault == "expired":
        a.sites[0] = dict(a.sites[0], binding="d" * 64)
    elif fault == "external":
        a.info["external"] = False
    elif fault == "wrong_hash":
        a.info["input_schema"] = {"additionalProperties": True}
    elif fault == "inject":
        a.task["parameters"]["path"] = "/tmp/example"
    else:
        a.before = lambda op: workdirs.set_workspace_state(str(a.root), a.owner, status="deleted")
    with pytest.raises(HTTPException):
        a.submit()
    assert not a.refs() and not a.jobs


@pytest.mark.parametrize("cause", ["stale", "wrong", "disk"])
def test_uncertain_submit_is_never_a_safe_rejection(machine, monkeypatch, cause):
    a = machine
    with monkeypatch.context() as patch:
        if cause == "disk":
            a.lose = False

            def stop(*_):
                raise sqlite3.OperationalError("interrupted")

            patch.setattr(api, "_finish", stop)
        else:
            a.lose = cause
        with pytest.raises(HTTPException) as exc:
            a.submit()
        assert exc.value.status_code == 503 and a.refs()[0]["state"] == "pending"
    assert len(a.jobs) == 1
    receipt = a.call("reconcile", key="same")
    assert a.refs()[0]["execution_id"] == receipt["value"]["execution_id"]
    assert sum(op == "jobs" for _, op in a.events) == 1


def test_exact_refused_preflight_retries_only_by_explicit_action(machine):
    a = machine
    a.lose = "preflight"
    assert a.submit()["acceptance"] == "rejected"
    assert not a.jobs and a.refs()[0]["state"] == "preflight_refused"
    a.call("jobs")
    assert len([e for e in a.events if e[1] == "jobs"]) == 1
    a.lose = False
    assert a.submit()["status"] == 201
    assert a.submit()["status"] == 200
    assert len(a.jobs) == len(a.refs()) == 1
    assert len([e for e in a.events if e[1] == "jobs"]) == 2


@pytest.mark.parametrize("action", ["targets", "submit"])
def test_local_session_cannot_borrow_a_device_to_run_site_tools(action, monkeypatch):
    window = object()
    monkeypatch.setattr(api.desktop_drafts, "trusted_window", lambda w: w is window)
    monkeypatch.setattr(api, "require_current_user", lambda w: object())
    monkeypatch.setattr(api.site, "call", lambda *args, **kw: pytest.fail("unexpected site request"))
    with pytest.raises(HTTPException) as error:
        asyncio.run(api.manage_desktop_jobs(api.Operation(action=action), window, Response()))
    assert error.value.status_code == 403
    assert next(r.endpoint for r in api.router.routes if r.path == "/compute") is api.manage_desktop_jobs
