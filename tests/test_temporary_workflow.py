"""Temporary workflow routes, real draft/run stores, no worker or provider."""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tcode_agent.server import workflow_api as api
from tcode_agent.workflow.drafts import WorkflowDraftStore as Drafts
from tcode_agent.workflow.manager import WorkflowRunManager as Runs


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


def test_owner_checked_before_revision(site):
    site.user.user_id = "other"
    assert start(site, revision=999).status_code == 404
    assert site.client.put(site.url, json={"name": "a", "template": TEMPLATE, "expected_revision": 999}).status_code == 404
    assert not site.runs() and site.get() == site.draft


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
