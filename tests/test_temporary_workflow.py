"""Temporary workflow routes, real draft/run stores, no worker or provider."""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tcode_agent.file_lock import StateLockBusy
from tcode_agent.server import workflow_api as api
from tcode_agent.workflow.drafts import WorkflowDraftConflict, WorkflowDraftStore as Drafts
from tcode_agent.workflow.manager import WorkflowRunManager as Runs
from tcode_agent.workflow.registry import WorkflowTemplateRegistry as Templates
from tcode_agent.workflow.validation import validate_stage_inputs


GOAL = "统计记录数量"
SCOPE = {"session_id": "local"}
INPUTS = {"input_csv": "data.csv", "count": 0, "flag": False}
TEMPLATE = {
    "template_key": "draft-check", "display_name": "检查输入", "domain": "test",
    "input_contract": {
        "required": ["target_description", {"field": "flag"}],
        "properties": {"flag": {"type": "boolean"}},
    },
    "stages": [
        {
            "stage_id": "prepare", "label": "准备", "owner": "build", "call_type": "agent",
            "depends_on": [], "input_contract": {
                "required": ["input_csv", {"name": "count"}, {"field": "original", "source": "user_request"}],
                "properties": {"count": {"type": "integer"}},
            },
        },
        {
            "stage_id": "review", "label": "复核", "owner": "build", "call_type": "agent",
            "depends_on": ["prepare"],
            "input_contract": {"required": [{"key": "count"}, "natural_language_request"]},
        },
    ],
}


@pytest.fixture
def site(tmp_path, monkeypatch):
    user = SimpleNamespace(user_id="owner", tenant_id="test", workspace_id="test", email="local")
    scheduled = []

    async def resolve(**kwargs):
        return str(tmp_path)

    def schedule(**kwargs):
        scheduled.append(kwargs["run_id"])
        return True

    monkeypatch.setattr(api, "_workspace_context_from_request", lambda *a, **kw: user)
    monkeypatch.setattr(api, "_resolve_workflow_workdir", resolve)
    monkeypatch.setattr(api, "_schedule_workflow_auto_continue", schedule)
    monkeypatch.setattr(api, "background_allowed", lambda: True)
    app = FastAPI()
    app.include_router(api.router)
    with TestClient(app) as client:
        response = client.post("/api/workflow/drafts", json={**SCOPE, "template": TEMPLATE, "goal": GOAL})
        assert response.status_code == 200, response.text
        draft = response.json()["draft"]
        key = draft["draft_id"]
        yield SimpleNamespace(
            client=client, draft=draft, user=user, root=tmp_path, key=key,
            url=f"/api/workflow/drafts/{key}", scheduled=scheduled,
            get=lambda: Drafts.get(key, workdir=tmp_path, user_id="owner"),
            runs=lambda: Runs.list_runs(workdir=tmp_path),
        )


def start(site, inputs=INPUTS, revision=1, action="confirm"):
    return site.client.post(f"{site.url}/{action}", json={
        **SCOPE, "expected_revision": revision, "input_payload": inputs,
    })


def autosave(site, revision, text=None, inputs=None, sid="local"):
    return site.client.put(site.url + "/autosave", json={
        "expected_revision": revision, "session_id": sid, "inputs": inputs or {}, "json_text": text,
    })


def versions(site):
    return site.client.get(site.url + "/versions", params=SCOPE).json()["versions"]


def restore(site, head, revision):
    return site.client.post(site.url + "/restore", json={**SCOPE, "expected_revision": head, "revision": revision})


def test_restore_appends_validated_definition_and_keeps_prior_heads(site):
    before = site.get()["template"]
    for i in [1, 2]:
        changed = deepcopy(before)
        changed["stages"][0]["label"] = f"准备 {i}"
        result = autosave(site, i, json.dumps(changed), {"count": "0", "flag": "false"})
        assert result.status_code == 200
        row = result.json()["draft"]
        assert row["definition"]["kind"] == "auto" and row["revision"] == i + 1
        assert "_editors" not in row and "_history" not in row
    summaries = versions(site)
    assert [r["revision"] for r in summaries] == [3, 2, 1]
    assert all("template" not in r and "editor" not in r for r in summaries)
    preview = site.client.get(site.url + "/versions", params={**SCOPE, "revision": 2}).json()["version"]
    assert preview["template"]["stages"][0]["label"] == "准备 1"
    assert not set(preview) & {"editor", "inputs", "source_run_id", "status", "decisions", "owner_user_id"}
    assert restore(site, 3, 7).status_code == 404
    assert restore(site, 3, 3).status_code == 409
    row = restore(site, 3, 2).json()["draft"]
    assert row["revision"] == 4 and row["definition"]["restored_from"] == 2
    assert row["template"] == preview["template"] and row["source_run_id"] == ""
    assert "editor" not in row and not site.runs() and not site.scheduled
    assert restore(site, 3, 2).status_code == 409
    assert [r["revision"] for r in versions(site)] == [4, 3, 2, 1]
    assert restore(site, 4, 3).json()["draft"]["template"] == changed
    assert restore(site, 5, 1).json()["draft"]["template"] == before
    assert not site.runs()


@pytest.mark.parametrize("text", ["", "{", '["hi"]', '{"stages": []}', '{"n": NaN}', '{"n": 1e309}',
                                  json.dumps({**TEMPLATE, "stages": [None]})])
def test_unfinished_editor_is_session_private_non_executable_recovery(site, text):
    row = autosave(site, 1, text, {"count": "0", "flag": "false"}).json()["draft"]
    assert row["editor"]["json_text"] == text and row["editor"]["error"]
    assert row["template"] == site.draft["template"] and len(versions(site)) == 1
    assert "_editors" not in row and "editor" not in site.get()
    for sid in ["other", "", "local"]:
        payload = site.client.get("/api/workflow/drafts", params={"session_id": sid}).json()["drafts"][0]
        if sid == "local":
            assert payload["editor"] == row["editor"]
        else:
            assert "editor" not in payload and "_editors" not in payload
    assert start(site, revision=2).status_code in {400, 409}
    assert not site.runs() and not site.scheduled
    assert autosave(site, 2, text, row["editor"]["inputs"]).json()["draft"]["revision"] == 2
    cleaned = autosave(site, 2, json.dumps(row["template"])).json()["draft"]
    assert "editor" not in cleaned and cleaned["definition"]["revision"] == 1 and len(versions(site)) == 1
    assert start(site, revision=3).status_code == 200
    assert site.runs()[0].metadata["plan"]["revision"] == 1


def test_confirm_cannot_discard_another_sessions_unfinished_definition(site):
    saved = autosave(site, 1, '{"unfinished-marker"', {"input_csv": "other-marker.csv"}, sid="other").json()["draft"]
    visible = site.client.get("/api/workflow/drafts", params=SCOPE).json()["drafts"][0]
    assert visible["has_other_unfinished_edit"] and "editor" not in visible
    response = start(site, revision=visible["revision"])
    assert response.status_code in {400, 409} and "其他会话" in response.text
    assert "-marker" not in str((visible, response.text, versions(site)))
    assert not site.runs() and not site.scheduled
    reopened = site.client.get("/api/workflow/drafts", params={"session_id": "other"}).json()["drafts"][0]
    assert reopened["editor"] == saved["editor"]
    assert not reopened.get("has_other_unfinished_edit")
    cleared = autosave(site, reopened["revision"], sid="other").json()["draft"]
    assert start(site, revision=cleared["revision"]).status_code == 200
    assert len(site.scheduled) == 1


@pytest.mark.parametrize("path,invalid", [
    ("stages[0].success_checks", "ok"),
    ("stages[0].success_checks", [{"bad": "rule"}]),
    ("stage_defaults", []),
    ("stage_defaults.validators", ["invalid"]),
    ("stage_defaults.allowed_tools", "read"),
    ("stage_defaults.input_contract", []),
    ("stage_defaults.success_checks", "ok"),
])
def test_invalid_stage_fields_remain_recoverable_and_never_dispatch(site, path, invalid):
    template = deepcopy(TEMPLATE)
    if path == "stage_defaults":
        template[path] = invalid
    elif path.startswith("stage_defaults."):
        template["stage_defaults"] = {path.split(".")[1]: invalid}
    else:
        template["stages"][0]["success_checks"] = invalid
    raw = json.dumps(template)
    saved = autosave(site, 1, raw).json()["draft"]
    assert saved["editor"]["json_text"] == raw and path in saved["editor"]["error"]
    assert saved["template"] == site.draft["template"] and len(versions(site)) == 1
    assert start(site, revision=saved["revision"]).status_code in {400, 409}
    assert not site.runs() and not site.scheduled


def test_valid_default_and_overridden_checks_remain_whole(site):
    template = deepcopy(TEMPLATE)
    template["stage_defaults"] = {"success_checks": ["ready"]}
    template["stages"][1]["success_checks"] = ["done"]
    saved = autosave(site, 1, json.dumps(template)).json()["draft"]
    assert [s["success_checks"] for s in saved["template"]["stages"]] == [["ready"], ["done"]]
    assert "editor" not in saved and len(versions(site)) == 2


def test_draft_input_only_and_format_only_do_not_flood_history(site):
    text = json.dumps(site.draft["template"], sort_keys=True, indent=4)
    assert autosave(site, 1, text).json()["draft"] == site.draft
    params = {"count": "0", "flag": "false", "input_csv": "name.csv"}
    result = autosave(site, 1, text, params).json()["draft"]
    assert result["editor"]["inputs"] == params
    assert result["revision"] == 2 and result["definition"]["revision"] == 1
    assert autosave(site, 2, None, params).json()["draft"] == result
    assert len(versions(site)) == 1 and not site.scheduled
    assert start(site, revision=2, inputs={}).status_code == 400
    assert len(site.runs()) == 0
    assert start(site, revision=2).status_code == 200
    assert site.runs()[0].input_payload["input_csv"] == "data.csv"
    assert not Drafts.load_record(site.key, user_id="owner", workdir=site.root).get("_editors")
    assert autosave(site, 2, text).status_code == 409
    assert restore(site, 2, 1).status_code == 409 and len(site.runs()) == 1


def test_stale_autosave_restore_and_delete_do_not_change_history(site):
    changed = {**site.draft["template"], "display_name": "新版本"}
    saved = site.client.put(site.url, json={**SCOPE, "expected_revision": 1, "template": changed, "name": "新版本"})
    assert saved.status_code == 200 and saved.json()["draft"]["definition"]["kind"] == "manual"
    assert autosave(site, 1, "{").status_code == 409
    assert restore(site, 1, 1).status_code == 409
    assert site.client.delete(site.url, params={**SCOPE, "expected_revision": 1}).status_code == 409
    assert [r["revision"] for r in versions(site)] == [2, 1]
    assert site.get() == saved.json()["draft"] and not site.runs()
    site.user.user_id = "wrong-account"
    assert site.client.get(site.url + "/versions").status_code == 404
    assert site.client.get(site.url + "/versions", params={"revision": 1}).status_code == 404
    assert autosave(site, 2, "{").status_code == restore(site, 2, 1).status_code == 404
    site.user.user_id = "owner"
    assert site.client.delete(site.url, params={**SCOPE, "expected_revision": 2}).status_code == 200
    assert site.client.get(site.url + "/versions").status_code == 404
    assert autosave(site, 2, "{").status_code == 404 and site.get() is None


def test_legacy_draft_version_and_bounded_history_keep_original_and_latest(site):
    old = site.get()
    old.pop("definition")
    old["revision"] = 8
    Drafts._write(old, site.root)
    assert [v["revision"] for v in versions(site)] == [8]
    for rev in range(8, 8 + Drafts.HISTORY_LIMIT + 3):
        template = {**old["template"], "display_name": str(rev)}
        assert autosave(site, rev, json.dumps(template)).status_code == 200
    rows = versions(site)
    assert len(rows) == Drafts.HISTORY_LIMIT + 1
    assert rows[-1]["revision"] == 8 and rows[0]["revision"] == rev + 1
    assert [v["revision"] for v in rows[:-1]] == list(range(rev + 1, rev + 1 - Drafts.HISTORY_LIMIT, -1))
    assert restore(site, rev + 1, 9).status_code == 404
    assert restore(site, rev + 1, 8).json()["draft"]["template"] == old["template"]


def test_invalid_or_failed_restore_cannot_publish_partial_history(site, monkeypatch):
    changed = {**site.draft["template"], "display_name": "保留我的编辑"}
    assert autosave(site, 1, json.dumps(changed)).status_code == 200
    file = Drafts._path(site.key, site.root)
    original = file.read_bytes()
    with monkeypatch.context() as patch:
        def fail(*args):
            raise OSError("disk full")
        patch.setattr(Drafts, "_write", fail)
        with pytest.raises(OSError):
            restore(site, 2, 1)
    assert file.read_bytes() == original
    record = json.loads(original)
    record["_history"][0]["template"]["stages"] = []
    Drafts._write(record, site.root)
    assert restore(site, 2, 1).status_code in {400, 409}
    assert site.get()["template"] == changed and not site.runs()


def test_parameter_types_change_definition_even_when_python_values_compare_equal(site):
    for revision, value in enumerate((False, 0, True, 1), 1):
        template = deepcopy(site.draft["template"])
        template["metadata"]["setting"] = value
        saved = autosave(site, revision, json.dumps(template)).json()["draft"]
        assert saved["revision"] == revision + 1
        assert type(saved["template"]["metadata"]["setting"]) is type(value)
    assert len(versions(site)) == 5


def test_confirmation_locks_the_version_actually_saved(site):
    changed = deepcopy(TEMPLATE)
    changed["stages"][0]["label"] = "已修改的节点"
    update = {"name": "修订", "template": changed, "expected_revision": 1}
    saved = site.client.put(site.url, json=update).json()["draft"]
    assert saved["revision"] == 2
    for conflict in (site.client.put(site.url, json={**update, "template": TEMPLATE}), start(site)):
        assert conflict.status_code == 409
        detail = conflict.json()["detail"]
        assert (detail["expected_revision"], detail["actual_revision"]) == (1, 2)
    assert not site.runs() and not site.scheduled
    assert site.get() == saved
    response = start(site, revision=2)
    assert response.status_code == 200, response.text
    run, = site.runs()
    assert run.metadata["template_snapshot"] == saved["template"]
    assert run.metadata["plan"]["revision"] == 2
    assert run.stage_states[0].label == "已修改的节点"
    assert run.input_payload == {**INPUTS, "target_description": GOAL, "original": GOAL,
                                 "natural_language_request": GOAL}
    assert validate_stage_inputs(run, Templates.validate_payload(changed).stages[0]).ok
    assert site.get()["source_run_id"] == run.run_id
    assert site.client.put(site.url, json={**update, "expected_revision": 2}).status_code == 409
    assert start(site, revision=2).status_code == 409
    assert len(site.runs()) == 1 and site.scheduled == [run.run_id]


@pytest.mark.parametrize("revision", [None, 0, True, 1.5, "1"])
def test_revision_is_mandatory_and_strict(site, revision):
    payload = {"expected_revision": revision} if revision is not None else {}
    assert site.client.put(site.url, json={**payload, "name": "a", "template": TEMPLATE}).status_code == 422
    for action in ["confirm", "restart"]:
        assert site.client.post(f"{site.url}/{action}", json=payload).status_code == 422
    assert not site.runs() and not site.scheduled and site.get() == site.draft


def test_owner_checked_before_revision(site):
    site.user.user_id = "other"
    assert start(site, revision=999).status_code == 404
    assert site.client.put(site.url, json={"name": "a", "template": TEMPLATE, "expected_revision": 999}).status_code == 404
    assert not site.runs() and site.get() == site.draft


def test_concurrent_edit_has_one_winner(site):
    def save(label):
        try:
            return Drafts.update(site.key, template=TEMPLATE, name=label, user_id="owner",
                                 expected_revision=1, workdir=site.root)
        except WorkflowDraftConflict:
            return None

    with ThreadPoolExecutor(max_workers=5) as executor:
        successes = [d for d in executor.map(save, ["a", "b", "c", "d", "e"]) if d]
    assert successes == [site.get()]
    assert successes[0]["revision"] == 2


def test_second_window_cannot_confirm_while_run_is_being_created(site, monkeypatch):
    entered, release = Event(), Event()
    create = Runs.create_run_from_template

    def pause(**kwargs):
        entered.set()
        assert release.wait(5)
        return create(**kwargs)

    monkeypatch.setattr(Runs, "create_run_from_template", pause)
    with ThreadPoolExecutor(max_workers=1) as executor:
        first = executor.submit(start, site)
        try:
            assert entered.wait(5)
            # A separate event loop, as with a second local backend process.
            body = api.WorkflowDraftRunRequest(**SCOPE, expected_revision=1, input_payload=INPUTS)
            with pytest.raises(StateLockBusy):
                asyncio.run(api.confirm_workflow_draft(site.key, body, None))
        finally:
            release.set()
        assert first.result().status_code == 200
    run, = site.runs()
    assert site.scheduled == [run.run_id] and site.get()["source_run_id"] == run.run_id


def test_save_and_run_cannot_follow_an_intervening_save(site):
    for revision in (1, 2):
        template = {**TEMPLATE, "display_name": f"窗口 {revision}"}
        response = site.client.put(site.url, json={
            **SCOPE, "expected_revision": revision, "name": template["display_name"], "template": template,
        })
        assert response.json()["draft"]["revision"] == revision + 1
    conflict = start(site, revision=2)
    assert conflict.status_code == 409 and conflict.json()["detail"]["actual_revision"] == 3
    assert not site.scheduled and not site.runs()


@pytest.mark.parametrize("bad", ["file", 42, [""], [{}], [{"field": "file", "source": "unknown"}]])
def test_malformed_stage_contract_is_rejected_before_save(site, bad):
    template = deepcopy(TEMPLATE)
    template["stages"][0]["input_contract"]["required"] = bad
    request = {**SCOPE, "template": template, "goal": GOAL}
    assert site.client.post("/api/workflow/drafts", json=request).status_code == 400
    response = site.client.put(site.url, json={**request, "expected_revision": 1, "name": "test"})
    assert response.status_code in (400, 409)
    assert site.get() == site.draft and not site.scheduled


def test_later_stage_inline_type_is_validated_before_dispatch(site):
    template = deepcopy(TEMPLATE)
    template["stages"][1]["input_contract"]["required"].append({"key": "limit", "type": "integer"})
    saved = site.client.put(site.url, json={**SCOPE, "name": "test", "expected_revision": 1, "template": template})
    assert saved.status_code == 200
    for extra in ({}, {"limit": False}, {"limit": "zero"}):
        rejected = start(site, {**INPUTS, **extra}, revision=2)
        assert rejected.status_code == 400
        assert "复核" in rejected.text and "limit" in rejected.text
        assert not site.runs() and not site.scheduled
    assert start(site, {**INPUTS, "limit": 0}, revision=2).status_code == 200


@pytest.mark.parametrize("bad", ["", "   ", None, [], {}])
def test_missing_fields_stop_before_persistence_or_scheduling(site, bad):
    response = start(site, {"count": bad})
    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert detail["error"] == "workflow_draft_inputs_invalid"
    assert {c["evidence"]["stage_id"]: c["evidence"]["missing_inputs"] for c in detail["checks"]} == {
        "": ["flag"], "prepare": ["input_csv", "count"], "review": ["count"],
    }
    assert "准备" in detail["message"] and "input_csv" in detail["message"]
    assert not site.runs() and not site.scheduled and site.get() == site.draft


@pytest.mark.parametrize("override", [{"count": True}, {"count": "0"}, {"flag": 0}])
def test_explicit_types_are_checked(site, override):
    response = start(site, {**INPUTS, **override})
    assert response.status_code == 400, response.text
    assert response.json()["detail"]["checks"][0]["code"] == "invalid_input_type"
    assert not site.runs() and not site.scheduled


def test_restart_revalidates_and_keeps_history(site):
    assert start(site).status_code == 200
    old, = site.runs()
    Runs.terminate(old.run_id, actor="local", reason="test", workdir=site.root)
    assert site.client.get("/api/workflow/drafts").json()["drafts"][0]["status"] == "terminated"
    assert start(site, {}, action="restart").status_code == 400
    assert start(site, revision=7, action="restart").status_code == 409
    assert len(site.runs()) == 1 and site.scheduled == [old.run_id]
    new = start(site, {**INPUTS, "input_csv": "new.csv"}, action="restart")
    assert new.status_code == 200, new.text
    run = new.json()["run"]
    assert run["input_payload"]["input_csv"] == "new.csv"
    assert (run["input_payload"]["count"], run["input_payload"]["flag"]) == (0, False)
    assert run["metadata"]["previous_run_id"] == old.run_id
    assert run["metadata"]["template_snapshot"] == old.metadata["template_snapshot"]
    assert Runs.get(old.run_id, workdir=site.root).status == "terminated"
    assert start(site, action="restart").status_code == 409
    stale = Drafts.transition(site.key, user_id="owner", workdir=site.root, status="terminated",
                              expected_run_id=old.run_id, expected_status="running")
    assert stale["status"] == "running" and stale["source_run_id"] == run["run_id"]
    assert len(site.runs()) == 2 and len(site.scheduled) == 2


@pytest.mark.parametrize("entry", ["list", "startup", "dispatch"])
@pytest.mark.parametrize("legacy_value", [None, GOAL])
def test_old_queue_cannot_dispatch_with_missing_or_autofilled_values(site, monkeypatch, entry, legacy_value):
    inputs = {**INPUTS, "target_description": GOAL, "natural_language_request": GOAL, "original": GOAL}
    inputs["input_csv"] = legacy_value
    run = Runs.create_run_from_template(
        template=Templates.validate_payload(TEMPLATE), input_payload=inputs, session_id="local",
        metadata={"workflow_draft_id": site.key, "created_from": "temporary_workflow_draft", "user_id": "owner"},
        workdir=site.root,
    )
    Drafts.transition(site.key, status="running", user_id="owner", source_run_id=run.run_id, workdir=site.root)
    if entry == "list":
        assert site.client.get("/api/workflow/drafts").json()["drafts"][0]["status"] == "failed"
    elif entry == "startup":
        monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
        monkeypatch.setattr(api.SessionSQLiteStore, "list_workspace_metadata", lambda root: [])
        assert api.recover_desktop_workflows_on_startup(str(site.root)) == 0
    else:
        assert not api._schedule_workflow_auto_continue_for_run(run, workdir=str(site.root))
    rejected = Runs.get(run.run_id, workdir=site.root)
    assert rejected.status == "failed" and "input_csv" in rejected.stage_states[0].last_error
    assert rejected.input_payload == inputs
    assert not site.scheduled
    url = f"/api/workflow/runs/{run.run_id}/stages/prepare"
    assert site.client.post(url + "/rerun", json=SCOPE).status_code == 400
    assert site.client.post(url + "/execute", json=SCOPE).status_code == 400
    assert Runs.get(run.run_id, workdir=site.root).version == rejected.version
    assert not site.scheduled
    assert site.client.get("/api/workflow/drafts").json()["drafts"][0]["status"] == "failed"
    assert start(site, action="restart").status_code == 200
    assert len(site.scheduled) == 1


def test_recovery_preserves_explicit_inputs_and_never_rebinds(site):
    response = start(site, {**INPUTS, "input_csv": GOAL})
    assert response.status_code == 200, response.text
    run, = site.runs()
    assert site.client.get("/api/workflow/drafts").status_code == 200
    refreshed = Runs.get(run.run_id, workdir=site.root)
    assert refreshed.version == run.version
    assert refreshed.input_payload == run.input_payload
    assert refreshed.input_payload["count"] == 0 and refreshed.input_payload["flag"] is False
    assert refreshed.input_payload["input_csv"] == GOAL
    assert site.scheduled == [run.run_id, run.run_id]


def test_late_delivery_cannot_replace_questions_or_reopen_completed_stage(tmp_path, monkeypatch):
    from tcode_agent.session.events import SessionEventStore
    from tcode_agent.types import Message

    owner = {"tenant_id": "team", "user_id": "user", "workspace_id": "desk"}
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    monkeypatch.setattr(api.SessionManager, "_loaded", True)
    monkeypatch.setattr(api.SessionManager, "_sessions", {})
    monkeypatch.setattr(api.ServerState, "agents", {})

    async def check():
        session = await api.SessionManager.create(workdir=str(tmp_path), **owner)
        run = SimpleNamespace(session_id=session.id, run_id="wf-test", status="completed", metadata=owner)
        first = session.add_message("user", "执行原计划")
        agent = SimpleNamespace(messages=[first])
        api.ServerState.agents[session.id] = agent
        deliver = api._upsert_workflow_parent_assistant_message
        key = api._workflow_status_message_id(run)
        message = await deliver(run, "已提交", message_id=key, presentation="workflow_narration")
        assert [m.id for m in session.messages] == [first.id, key]
        assert [m.id for m in agent.messages] == [first.id, key]
        bundle = {"raw_validation": {"validator": "disabled"}}
        await api._persist_workflow_completion_outcome(run, message, bundle)
        original = dict(session.metadata["last_turn"])
        assert original["user_message_id"] == first.id
        assert original["assistant_message_id"] == key
        turn = session.metadata["active_turn"] = {"turn_id": "turn-question"}
        question = session.add_message("user", "询问此节点")
        agent.messages.extend([question, Message(role="assistant", id="answer", content="答复")])
        session.display_messages = list(session.messages)
        retry = api.SessionManager.mutate
        attempts = 0

        async def busy_once(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise StateLockBusy()
            return await retry(*args, **kwargs)

        monkeypatch.setattr(api.SessionManager, "mutate", busy_once)
        final = await deliver(run, "最终结果", message_id=key, presentation="workflow_narration")
        assert attempts == 2
        assert final.created_at == message.created_at
        assert [m.id for m in session.messages] == [first.id, key, question.id]
        assert [m.id for m in agent.messages] == [first.id, key, question.id, "answer"]
        assert api.SessionManager.visible_messages(session)[1].content == "最终结果"
        await api._persist_workflow_completion_outcome(run, final, {"raw_validation": {"advisory": True}})
        assert session.metadata["active_turn"] == turn
        assert session.metadata["last_turn"] == original
        assert len(SessionEventStore.list_by_type(session.id, "turn.state")) == 1
        # A lock conflict while computing the main-chat status is presentation only.
        monkeypatch.setattr(api, "_workflow_run_narration_text", lambda *_a, **_kw: "报告")
        monkeypatch.setattr(api, "_workflow_completion_outcome_bundle", AsyncMock(side_effect=StateLockBusy()))
        monkeypatch.setattr(api, "_send_workflow_assistant_message_locked", AsyncMock(side_effect=StateLockBusy()))
        assert not await api._send_workflow_main_tab_message(run)
        assert run.status == "completed"

    asyncio.run(check())


def test_completed_draft_refresh_does_not_wait_for_narration_or_delay_restart(site, monkeypatch):
    assert start(site).status_code == 200
    run, = site.runs()
    Runs.update_status(run.run_id, status="completed", workdir=site.root)
    monkeypatch.setattr(api.SessionManager, "get", AsyncMock(return_value=None))
    narrate = AsyncMock()
    monkeypatch.setattr(api, "_append_workflow_final_report_message_if_needed", narrate)
    result = site.client.get("/api/workflow/runs?sync=true")
    assert result.status_code == 200 and result.json()["runs"][0]["status"] == "completed"
    narrate.assert_not_awaited()
    assert site.get()["status"] == "running"
    assert start(site, action="restart").status_code == 200
    assert len(site.runs()) == 2
