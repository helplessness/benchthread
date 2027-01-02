"""Exercise the authenticated settings API, worker, actual provider adapter and durable ledger."""
import asyncio
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from test_research_decision import ok
from tcode_agent.research.autonomy import ControlStore
from tcode_agent.research.topic_store import ResearchTopicStore
from tcode_agent.server import auth, research_api, research_runtime, workdirs
from tcode_agent.server.state import ServerState

ROOT = "/api/research"
SETTINGS = ROOT + "/autonomy"
REMINDERS = ROOT + "/notice-preferences"
REF = "local/offline-smolvlm"
RATES = {REF: dict(currency="USD", version="lab-1", bounded=True, input_micros_per_million=1000000,
                   output_micros_per_million=2000000)}


@pytest.fixture
def lab_account(tmp_path, monkeypatch):
    # Use a real, isolated account and session cookie. Header-only identities cannot grant spend.
    for key in ("TCODE_ENTERPRISE_MODE", "TCODE_SITE_ORIGIN", "TCODE_DESKTOP_MANAGED", "TCODE_DESKTOP_SINGLE_USER",
                "TCODE_RESEARCH_DECISION_MODE", "TCODE_RESEARCH_STORE_ROOT", "TCODE_RESEARCH_CONTINUATION_ENABLED"):
        monkeypatch.delenv(key, raising=False)
    password = secrets.token_urlsafe(20)
    for key, value in dict(WORKDIR=str(tmp_path), AUTH_REQUIRED="true", BOOTSTRAP_PASSWORD=password,
                           BOOTSTRAP_EMAIL="research@example.invalid", DEFAULT_TENANT_ID="lab-org",
                           BOOTSTRAP_USER_ID="alice", DEFAULT_WORKSPACE_ID="lab", CONFIG_ROOT=str(tmp_path / "config"),
                           RESEARCH_ENABLED="true", RESEARCH_MODEL_RATES=json.dumps(RATES)).items():
        monkeypatch.setenv("TCODE_" + key, value)
    monkeypatch.setattr(ServerState, "_workdir", str(tmp_path))
    (tmp_path / "config").mkdir()
    auth.ensure_auth_store()
    user = auth.authenticate("research@example.invalid", password)
    tenant, uid = user.tenant_id, user.user_id
    path = workdirs.resolve_user_workdir_path(str(tmp_path), "lab", tenant_id=tenant, user_id=uid)
    path.mkdir(parents=True, exist_ok=True)
    opts = dict(workspace_id="lab", tenant_id=tenant, user_id=uid, workdir=str(path))
    project = ResearchTopicStore.ensure_project(title="Lab NEVER_EXPORT", **opts)[0].research_id
    app = FastAPI()
    app.include_router(research_api.router)
    with TestClient(app) as api:
        assert api.get(SETTINGS).status_code == 401
        api.cookies.set(auth.auth_cookie_name(), auth.create_login_session(user))
        account = ControlStore(tmp_path, tenant, uid)
        assert not account.path.exists()
        assert not ok(api.get(SETTINGS))["enabled"]
        assert not ok(api.get(REMINDERS))["settings"]["feishu"]
        assert not account.path.exists()
        initial = ok(api.patch(ROOT + "/suggestions", json=dict(settings=dict(enabled=True),
                     expected_revision=0, operation_id="optin")))
        assert initial["capabilities"]["mode"] == "suggest" and not initial["enabled"]
        yield SimpleNamespace(api=api, opts=opts, account=account, root=tmp_path, user=user,
                              project=project, url=ROOT + "/projects/" + project, folder=path)


def configure(s, url, key="isolated-key", *, timeout=5, reference=REF):
    assert urlsplit(url).hostname == "127.0.0.1" and urlsplit(url).scheme == "http"
    provider, name = reference.split("/", 1)
    config = {"model": reference, "provider": {provider: {
        "npm": "@ai-sdk/openai-compatible",
        "options": {"baseURL": url, "apiKey": key, "apiMode": "chat_completions", "timeoutSeconds": timeout},
        "models": {name: {}},
    }}}
    (s.root / "config" / "tcode.json").write_text(json.dumps(config))
    data = ok(s.api.get(SETTINGS))
    assert key not in json.dumps(data) and data["capabilities"]["models"][0]["model"] == reference
    s.model = data["capabilities"]["models"][0]["revision"]


def prefs(s, **kwargs):
    return dict(dict(frequency="frequent", window_start="00:00", window_end="00:00", model=getattr(s, "test_model_ref", REF),
                     monthly_micros=100000, output_tokens=48,
                     projects=[dict(workspace_id="lab", research_id=s.project)]), **kwargs)


def enable_lab(s, rev=0, **kwargs):
    data = ok(s.api.patch(SETTINGS, json=dict(action="enable", expected_revision=rev, confirm=True,
                    operation_id="enable-" + str(rev), settings=prefs(s, **kwargs), model_revision=s.model)))
    assert data["active"]
    return data


def track_lab(s, name="first"):
    data = ok(s.api.post(s.url + "/questions", json=dict(operation_id=name, text="Are the groups comparable?",
              purpose="Check counterexamples", revisit_when=dict(type="field_available", field="sample_count"))))
    return data["question"]["question_id"]


def evidence(s, q, key="data", **kwargs):
    data = dict(dict(question_id=q, kind="fact", source="NEVER_EXPORT_" + key,
                expected_revision=1, operation_id=key, field="sample_count", value="LAB_APPROVED 12 samples",
                intent="evaluate"), **kwargs)
    return ok(s.api.post(s.url + "/decision-inputs", json=data))


def run(s):
    return asyncio.run(research_runtime.analyze_once(s.account))


@pytest.fixture
def counted(lab_account):
    s = lab_account
    s.calls = []
    s.failure = 0
    s.usage = dict(prompt_tokens=100, completion_tokens=12, total_tokens=112)
    s.protocol = "chat"
    s.arrived = threading.Event()
    s.release = threading.Event()
    s.release.set()

    class Gateway(BaseHTTPRequestHandler):
        def do_POST(self):
            expected = {"chat": "/v1/chat/completions", "ollama": "/api/chat",
                        "anthropic": "/v1/messages", "responses": "/v1/responses"}
            assert self.path == expected[s.protocol]
            if s.protocol in {"chat", "responses"}:
                assert self.headers["Authorization"] == "Bearer isolated-key"
            if s.protocol == "anthropic":
                assert self.headers["x-api-key"] == "isolated-key"
                assert "X-Private-Context" not in self.headers and "Authorization" not in self.headers
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            # Look at the persisted state at the *receiving* end of the socket.
            s.calls.append((s.account.view(), data))
            s.arrived.set()
            s.release.wait(4)
            if s.failure in (307, 308):
                self.send_response(s.failure)
                self.send_header("Location", self.path)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if s.failure:
                return self.send_error(s.failure)
            payload = dict(id="isolated", created=int(time.time()), model="offline-smolvlm", object="chat.completion",
                           usage=s.usage, choices=[dict(index=0, finish_reason=getattr(s,"finish","stop"), message=dict(
                               role="assistant", content=getattr(s,"reply","核对独立抽样。")))])
            if getattr(s,"tool",False):
                payload["choices"][0]["message"]["tool_calls"]=[
                    dict(id="denied",type="function",function=dict(name="forbidden_test",arguments="{}"))]
            if s.protocol == "ollama":
                payload = dict(message=dict(role="assistant", content="核对。"), prompt_eval_count=100, eval_count=12)
            elif s.protocol == "anthropic":
                payload = dict(id="msg_offline", type="message", role="assistant", stop_reason="end_turn",
                               model="offline-smolvlm", content=[dict(type="text", text="核对。")],
                               usage=dict(input_tokens=100, output_tokens=12))
            elif s.protocol == "responses":
                payload = dict(id="resp_offline", object="response", status="completed", model="offline-smolvlm",
                               output=[dict(type="message", id="msg_offline", role="assistant", status="completed",
                                       content=[dict(type="output_text", text="核对。", annotations=[])])],
                               usage=dict(input_tokens=100, output_tokens=12, total_tokens=112))
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as gateway:
        thread = threading.Thread(target=lambda: gateway.serve_forever(.05), daemon=True)
        thread.start()
        try:
            s.origin = f"http://127.0.0.1:{gateway.server_port}"
            configure(s, s.origin + "/v1")
            yield s
        finally:
            gateway.shutdown()
            thread.join(4)


def test_F07_disable_while_http_accepted_settles_without_new_grant(counted):
    s = counted
    enable_lab(s)
    evidence(s, track_lab(s))
    s.release.clear()
    result = []
    thread = threading.Thread(target=lambda: result.append(run(s)))
    thread.start()
    assert s.arrived.wait(4)
    data = ok(s.api.patch(SETTINGS, json=dict(action="disable", expected_revision=1, operation_id="stop")))
    assert not data["enabled"] and data["usage"]["in_flight"] == 1
    s.release.set()
    thread.join(6)
    assert len(s.calls) == 1 and s.account.view()["usage"]["spent_micros"] == 124
    assert result == ["result_withheld"] and run(s) == "idle"


def test_F07_N15_pretransmission_revocation_and_resolve_user(counted, monkeypatch):
    s = counted
    enable_lab(s)
    evidence(s, track_lab(s))
    original = research_runtime._ready
    def disable(*args):
        quote = original(*args)
        ok(s.api.patch(SETTINGS, json=dict(action="disable", expected_revision=1, operation_id="stop")))
        return quote
    monkeypatch.setattr(research_runtime, "_ready", disable)
    assert run(s) == "not_reserved" and not s.calls
    assert not s.account.view()["entries"]
    enable_lab(s, 2, include_existing=True)
    s.folder.rename(s.folder.with_name("retired"))
    s.folder.mkdir()
    assert run(s) == "idle" and not s.calls
    retired = ok(s.api.get(SETTINGS))
    assert retired["blocked"] == "workspace_changed"
    assert not retired["active"] and not retired["settings"]["projects"]
    s.folder.rmdir()
    s.folder.with_name("retired").rename(s.folder)
    assert run(s) == "idle" and not s.calls


def test_F01_unauthenticated_corrupt_and_server_revoked_fail_closed(counted, monkeypatch):
    s = counted
    enable_lab(s)
    evidence(s, track_lab(s))
    monkeypatch.setenv("TCODE_RESEARCH_DECISION_MODE", "off")
    assert run(s) == "service_disabled" and not s.calls
    assert not ok(s.api.get(SETTINGS))["active"]
    monkeypatch.setenv("TCODE_AUTH_REQUIRED", "0")
    assert s.api.patch(SETTINGS, json=dict(action="resume", expected_revision=1, operation_id="stale")).status_code == 403
    monkeypatch.setenv("TCODE_AUTH_REQUIRED", "1")
    monkeypatch.delenv("TCODE_RESEARCH_DECISION_MODE")
    s.account.path.write_bytes(b"bad")
    assert run(s) == "unavailable" and not s.calls
    assert s.api.get(SETTINGS).status_code == 503


def test_F03_Q03_manual_and_not_yet_due_do_not_buy_a_model_request(counted):
    from datetime import datetime, timezone
    from tcode_agent.research.analysis_work import candidates
    from tcode_agent.server.research_access import validate_project
    import time

    s = counted
    enable_lab(s)
    now = time.time()
    def track(key, **rule):
        return s.api.post(s.url + "/questions", json=dict(operation_id=key, text="能否独立复现？",
            purpose="确认适用范围", revisit_when=rule))

    assert track("invalid", type="source_changed", review_at="2028-01-02").status_code == 422
    manual = ok(track("manual", type="manual"))["question"]["question_id"]
    due = ok(track("later", type="source_changed",
        review_at=datetime.fromtimestamp(now+3600, timezone.utc).isoformat()))["question"]["question_id"]
    evidence(s, manual, "mine", intent="save")
    evidence(s, due, "early", intent="save")
    assert run(s) == "idle" and not s.calls
    cfg, _, _, grants = s.account.preferences()
    store, grant = validate_project(s.account, cfg.projects[0], grants)
    assert candidates(store, grant, cfg, now+3599) == []
    assert [work.subject for work in candidates(store, grant, cfg, now+3601)] == [due]
    assert not s.account.view()["entries"]


def test_selected_pack_excludes_same_title_copies_from_turn_routing(lab_account):
    from tcode_agent.research.decision_store import DecisionStore
    from tcode_agent.research.pack_asset_store import ResearchPackAssetStore

    s = lab_account
    store = DecisionStore(research_id=s.project, **s.opts)
    with store.transaction(write=True) as db:
        for identifier in ("first", "second"):
            ResearchPackAssetStore.insert_import_snapshot(
                db, asset_id=identifier, tenant_id=store.tenant_id, user_id=store.user_id, workspace_id=store.workspace_id,
                pack_id="same-origin", pack_schema_version="2", title="Same title", scope_mode="project",
                started_at="", ended_at="", source_research_ids=["source"], manifest={}, summary={}, lineage={},
                source_digest="", archive_sha256="", scopes=[{"source_research_id": "source", "title": "Same title"}],
                objects=[], parent_pack_ids=[], imported_at="2026-12-01T00:00:00Z",
            )

    def candidates(*pinned):
        rows = ResearchPackAssetStore.routing_index(**s.opts, pinned_asset_ids=pinned)
        return {r["asset_id"] for r in rows}

    assert candidates() == candidates("first", "second") == {"first", "second"}
    assert candidates("first") == {"first"}
    assert not candidates("missing")


def test_imported_experiment_requires_current_checked_source_and_runs_once(lab_account, monkeypatch):
    from contextlib import contextmanager
    from tcode_agent.workflow.manager import WorkflowRunManager
    from tcode_agent.research.decision_store import DecisionStore
    from tcode_agent.research.experiment_store import ResearchExperimentStore
    from tcode_agent.research.pack_asset_store import ResearchPackAssetStore
    from tcode_agent.server import workflow_api
    from tcode_agent.session.manager import SessionManager
    from tcode_agent.workflow.models import WorkflowTemplate, WorkflowStageTemplate
    from tcode_agent.workflow.registry import WorkflowTemplateRegistry

    s = lab_account
    monkeypatch.setenv("TCODE_RESEARCH_DB_BUSY_TIMEOUT_MS", "250")
    store = DecisionStore(research_id=s.project, **s.opts)
    template = WorkflowTemplate("copy_check", "Check", "text", stages=[
        WorkflowStageTemplate("read", "Read", "general", "agent"),
    ])
    key = template.template_key
    fingerprint = ResearchExperimentStore.template_digest(template)
    objects = [dict(object_type="hypothesis", source_object_id="h", payload={"statement": "sample"})]
    for source, version in [("known", fingerprint), ("legacy", "")]:
        snapshot = dict(template_key=key, template_digest=version, input={"sample": "example"}, environment={})
        objects.append(dict(object_type="experiment", source_object_id=source,
                            payload=dict(hypothesis_id="h", experiment_id=source, run_snapshot=snapshot)))
    with store.transaction(write=True) as db:
        ResearchPackAssetStore.insert_import_snapshot(
            db, asset_id="import", tenant_id=store.tenant_id, user_id=store.user_id, workspace_id=store.workspace_id,
            pack_id="pack", pack_schema_version="2", title="Sample", scope_mode="project", started_at="", ended_at="",
            source_research_ids=["source"], manifest={}, summary={}, lineage={}, source_digest="", archive_sha256="",
            scopes=[], objects=objects, parent_pack_ids=[], imported_at="2026-12-01T00:00:00Z",
        )

    from tcode_agent.research.pack_v2 import ResearchPackV2Builder
    exported = ResearchPackV2Builder(**s.opts).collect_asset_overlay("import", profile="standard")
    assert exported["counts"]["hypotheses"] == 1 and exported["counts"]["experiments"] == 2
    assert exported["hypotheses"][0]["hypothesis_id"] == "h"
    by_id = {item["experiment_id"]: item for item in exported["experiments"]}
    assert by_id["known"]["run_snapshot"]["template_digest"] == fingerprint
    assert by_id["legacy"]["run_snapshot"]["template_digest"] == ""
    from tcode_agent.tools.builtin.research_read import ResearchReadTool
    source = {"layer": "parent", "object_id": "one", "object_type": "experiment", "payload": {"text": "private"}}
    grounding = ResearchReadTool._grounding({"items": [source]}, action="list_asset_objects", asset_id="import")
    assert [(v["asset_id"], v["object_id"]) for v in grounding["sources"]] == [("import", "one")]
    assert "private" not in str(grounding)
    from tcode_agent.research.pack_v2 import _portable_execution_value
    event = {"event_id": "e", "source_ref": "session:private/message:msg", "source_id": "msg",
             "payload": {"producer_session_id": "private", "preview": "portable", "subagent_session_id": "other"}}
    assert _portable_execution_value(ResearchPackV2Builder._profile_event(event, "full-research")) == {
        "event_id": "e", "payload": {"preview": "portable"}
    }

    async def session(session_id, **owner):
        return SimpleNamespace(workspace_id="lab", parent_id=None, workdir=str(s.folder),
                               metadata={"mode": "research", "research_id": s.project if session_id == "lab" else "other"})

    scheduled = []
    monkeypatch.setattr(SessionManager, "get", session)
    monkeypatch.setattr(workflow_api, "_schedule_workflow_auto_continue_for_run",
                        lambda run, **kw: scheduled.append(run.run_id) or True)
    templates = {}
    monkeypatch.setattr(WorkflowTemplateRegistry, "get", templates.get)
    url = s.url + "/reproductions"
    target = dict(asset_id="import", source_experiment_id="known", session_id="lab")

    def preview(**changes):
        return ok(s.api.post(url + "/preview", json={**target, **changes}))

    assert preview()["compatibility_issues"] == ["workflow_template_unavailable"]
    templates[key] = template
    assert preview(source_experiment_id="legacy")["compatibility_issues"] == ["workflow_template_unverified"]
    assert not preview(session_id="foreign")["preview_token"]

    # A text workflow may require a local approval that the imported pack cannot supply.
    with monkeypatch.context() as policy:
        rule = dict(template=key, agents=[], field="confirmation", file="approval.md",
                    marker="status: CONFIRMED", mode_field="mode")
        policy.setattr("tcode_agent.workflow.approval.contributions",
                       lambda kind: [("text-review", rule)] if kind == "approval" else [])
        blocked = preview()
        assert blocked["compatibility_issues"] == ["workflow_approval_required"]
        assert not blocked["reproduction_ready"] and not blocked["preview_token"]
        marker = s.folder / rule["file"]
        marker.write_text(rule["marker"])
        authorized = preview()["preview_token"]
        assert authorized
        marker.unlink()
        assert s.api.post(url, json=dict(target, preview_token=authorized)).status_code == 409
        assert not scheduled

    token = preview()["preview_token"]
    assert token and s.api.post(url, json=target).status_code == 422
    submit = dict(target, preview_token=token)
    template.description = "changed"
    assert preview()["compatibility_issues"] == ["workflow_template_changed"]
    assert s.api.post(url, json=submit).status_code == 409
    template.description = ""
    with store.transaction() as db:
        for table in ("research_hypotheses", "research_experiments"):
            assert not store.one(db, table, "1", required=False)
    assert not scheduled
    transaction = DecisionStore.transaction

    @contextmanager
    def fail_commit(owner, **options):
        with transaction(owner, **options) as db:
            yield db
            if options.get("write"):
                raise ValueError("commit failed")

    with monkeypatch.context() as failure:
        failure.setattr(DecisionStore, "transaction", fail_commit)
        assert s.api.post(url, json=submit).status_code == 409
    assert not scheduled and not list((s.folder / ".tcode/workflow/runs").glob("wf-*.json"))
    assert preview()["preview_token"] == token
    first = ok(s.api.post(url, json=submit))
    retry = ok(s.api.post(url, json=submit))
    assert first["scheduled"] and retry["replayed"] and not retry["scheduled"]
    assert first["experiment"] == retry["experiment"]
    assert scheduled == [first["experiment"]["workflow_run_id"]]
    assert preview()["preview_token"] != token
    with store.transaction() as db:
        assert db.execute("SELECT count(*) FROM research_events WHERE event_type='workflow.started' "
                          "AND source_id=?", scheduled).fetchone()[0] == 1

    # Recording the terminal result must work even with all future rounds disabled.
    monkeypatch.setenv("TCODE_RESEARCH_CONTINUATION_ENABLED", "0")
    run = WorkflowRunManager.get(scheduled[0], workdir=store.workdir)
    run.status = "completed"
    run.stage_states[0].status = "committed"
    WorkflowRunManager._save(run, store.workdir)
    template.description = "upgraded during execution"
    assert workflow_api._finish_research_workflow(run, store.workdir) is None
    finished = ok(s.api.post(url, json=submit))["experiment"]
    assert finished["frozen_at"] and finished["decision"] == "inconclusive"
    assert finished["run_snapshot"]["template_digest"] == fingerprint
    assert len(scheduled) == 1
