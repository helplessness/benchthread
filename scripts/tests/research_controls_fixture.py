"""Loopback acceptance instance. Never read a live workdir or a provider key from the shell."""
import asyncio
import json
import multiprocessing
import os
import secrets
import socket
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
import uvicorn


def configure_model(config: Path, peer: Path, reopened=False):
    model = "local/offline-smolvlm"
    rates = {model: dict(version="fixture-1", currency="USD", bounded=True,
                         input_micros_per_million=1000000, output_micros_per_million=2000000)}
    os.environ["TCODE_RESEARCH_MODEL_RATES"] = json.dumps(rates)
    gateway = json.loads(peer.read_text())
    dest = urlsplit(gateway["url"])
    if dest.hostname != "127.0.0.1" or dest.scheme != "http" or not dest.port:
        raise ValueError("Only a local offline test model is accepted")
    if not reopened:
        (config / "tcode.json").write_text(json.dumps(dict(model=model, provider=dict(local=dict(
            npm="@ai-sdk/openai-compatible", models={"offline-smolvlm": {}},
            options=dict(baseURL=gateway["url"], apiKey=gateway["token"], apiMode="chat_completions",
                         timeoutSeconds=60 if os.getenv("RESEARCH_HISTORY_LIVE")=="model" else 20),
        )))))


def serve(base: Path, assets: Path, handshake: Path, peer: Path, password: str, reopened=False):
    root = str(base)
    for key in list(os.environ):
        if key.startswith(("TCODE_", "OPENAI_", "ANTHROPIC_", "FEISHU_", "LARK_")):
            del os.environ[key]
    flow = handshake.name.startswith("flow-")
    config = base / "config"
    config.mkdir(exist_ok=reopened)
    for name, value in dict(WORKDIR=root, AUTH_REQUIRED="true", DEFAULT_TENANT_ID="lab-org",
                            DEFAULT_WORKSPACE_ID="lab", BOOTSTRAP_PASSWORD=password, BOOTSTRAP_USER_ID="alice",
                            BOOTSTRAP_EMAIL="research@example.invalid", CONFIG_ROOT=str(config),
                            RESEARCH_ENABLED="true").items():
        os.environ["TCODE_" + name] = value
    if not flow:
        for name in ("ATTRIBUTION","TOPICS","EPISODES","KNOWLEDGE_LINKS","PACK","PACK_IMPORT"):
            os.environ["TCODE_RESEARCH_"+name+"_ENABLED"]="true"
        os.environ.update(TCODE_RESEARCH_ATTRIBUTION_AUTO_DISPATCH="false", TCODE_RESEARCH_ATTRIBUTION_MODEL_ENABLED="false")
    if flow:
        os.environ.update(TCODE_RESEARCH_ATTRIBUTION_AUTO_DISPATCH="false",
                          TCODE_RESEARCH_ATTRIBUTION_ENABLED="true", TCODE_RESEARCH_TOPICS_ENABLED="true",
                          TCODE_RESEARCH_ATTRIBUTION_MODEL_ENABLED="false",
                          TCODE_RESEARCH_STORE_CONTENT_PREVIEW="true")
    configure_model(config, peer, reopened)
    from tcode_agent.server import auth, auth_api, workdirs, sessions_api, research_api, research_runtime
    from tcode_agent.server.state import ServerState
    from tcode_agent.research.autonomy import ControlStore
    from tcode_agent.research.experiment_store import ResearchExperimentStore as Exp
    from tcode_agent.research.topic_store import ResearchTopicStore
    from tcode_agent.research.decision_store import DecisionStore
    from tcode_agent.research.notifications import publish

    ServerState._workdir = root
    auth.ensure_auth_store()
    user = auth.authenticate("research@example.invalid", password)
    owner = dict(user_id=user.user_id, tenant_id=user.tenant_id)
    account = ControlStore(base, user.tenant_id, user.user_id)
    folder = workdirs.resolve_user_workdir_path(root, "lab", **owner)
    folder.mkdir(parents=True, exist_ok=True)
    workdirs.resolve_user_workdir_path(root, "second", **owner).mkdir(parents=True, exist_ok=True)
    scope = dict(workdir=str(folder), workspace_id="lab", **owner)
    project, experiment = "", ""
    if not flow:
        project = ResearchTopicStore.ensure_project(title="温度补偿与仪器漂移", **scope)[0].research_id
        store = DecisionStore(**scope, research_id=project)
        h = Exp.create_hypothesis(**scope, research_id=project, statement="温度补偿可以降低仪器漂移", test_plan="检查校准后漂移")
        alt = Exp.create_hypothesis(**scope, research_id=project, statement="采样时段引起偏差", test_plan="核对采样时段")
        for item in (h, alt):
            Exp.set_hypothesis_status(item.hypothesis_id, "approved", **scope)
        exp = Exp.create_experiment(**scope, research_id=project, title="校准验证", hypothesis_id=h.hypothesis_id)
        experiment = exp.experiment_id
    live = not flow and os.getenv("RESEARCH_HISTORY_LIVE") in ("rule", "model")

    @asynccontextmanager
    async def lifecycle(_app):
        if not live:
            yield
            return
        from tcode_agent.scheduled_tasks.service import ScheduledTaskService, ScheduledTaskStore
        from tcode_agent.server.research_schedule import serve as schedule

        service = ScheduledTaskService(ScheduledTaskStore(base / "ordinary.sqlite"))
        service.set_research_tick(research_runtime.tick, schedule)
        await service.start()
        try:
            yield
        finally:
            await service.stop()

    app = FastAPI(docs_url=None, redoc_url=None, lifespan=lifecycle)
    app.include_router(research_api.router)
    app.add_api_route("/api/auth/me", auth_api.auth_me, methods=["GET"])
    app.add_api_route("/api/async-completions", sessions_api.list_async_completions, methods=["GET"])
    if flow:
        from tcode_agent.server import goal_api, subagents_api
        from tcode_agent.server.goal_mode import GoalModeService

        class ManualGoal(GoalModeService):
            """Park the existing Goal supervisor. No autonomous chat turns can be submitted by this test."""
            async def start(self):
                return None

        goal_api.goal_service = ManualGoal()
        app.add_api_route("/api/sessions/bootstrap", subagents_api.bootstrap_session, methods=["POST"])
        app.add_api_route("/api/sessions/{session_id}", sessions_api.get_session, methods=["GET"])
        app.add_api_route("/api/sessions/{session_id}/research", sessions_api.bind_session_to_research, methods=["POST"])
        app.include_router(goal_api.router)
    nonce = secrets.token_urlsafe(24)

    @app.get("/desktop.html")
    def desktop():
        return FileResponse(assets / "tests/acceptance/research-control.html")

    @app.get("/start/{token}")
    async def start(token: str):
        if not secrets.compare_digest(token, nonce):
            raise HTTPException(404)
        landing = "/desktop.html?project=" + (project or "flow")
        if reopened:
            from tcode_agent.session.manager import SessionManager
            recent = await SessionManager.list(**owner, workspace_id="lab")
            assert len(recent) == 1
            landing += "&last=" + recent[0].id
        result = RedirectResponse(landing)
        result.set_cookie(auth.auth_cookie_name(), auth.create_login_session(user), httponly=True, samesite="strict")
        return result

    hold, committed, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    @app.middleware("http")
    async def hold_receipt(request, next_handler):
        response = await next_handler(request)
        if (hold.is_set() and request.method == "POST" and
                request.url.path.startswith("/api/research/notices/") and request.url.path.endswith("/actions")):
            hold.clear()
            committed.set()
            await asyncio.wait_for(release.wait(), timeout=15)
        return response

    channel = None

    @app.post("/fixture/{action}")
    async def command(action: str, request: Request):
        nonlocal channel
        if (auth.require_current_user(request).user_id != user.user_id or
                request.headers.get("x-test-action") != "isolated"):
            raise HTTPException(403)
        if action in ("bind-lab", "bind-second", "disconnect", "send-due") and not flow:
            from .research_test_channel import install
            from tcode_agent.server import feishu_api, research_delivery
            if action == "send-due":
                assert channel and feishu_api._manager is channel[0]
                state = await research_delivery.send_due(account)
                return dict(state=state, calls=channel[3].await_count)
            if channel:
                await channel[0].close()
                feishu_api._manager = channel = None
            if action.startswith("bind-"):
                channel = install(base, *account.owner, workspace=action.removeprefix("bind-"))
                feishu_api._manager = channel[0]
            return dict(connected=bool(channel))
        if action == "hold-receipt":
            release.clear()
            committed.clear()
            hold.set()
            return {"ready": True}
        if action == "wait-saved":
            await asyncio.wait_for(committed.wait(), timeout=5)
            return {"saved": True}
        if action == "release-receipt":
            release.set()
            return {"released": True}
        if action == "switch-account" and not flow:
            other = auth.create_user_account(tenant_id=user.tenant_id, user_id="isolated-beta",
                                             email="beta@example.invalid", password=secrets.token_urlsafe(24))
            workdirs.resolve_user_workdir_path(root, "lab", tenant_id=other.tenant_id,
                                               user_id=other.user_id).mkdir(parents=True, exist_ok=True)
            response = JSONResponse({"changed": True})
            response.set_cookie(auth.auth_cookie_name(), auth.create_login_session(other),
                                httponly=True, samesite="strict")
            return response
        if action == "restart" and flow and not reopened:
            (base / ".restart").touch(exist_ok=False)
            server.should_exit = True
            return dict(restarting=True)
        if action == "flow" and flow:
            from tcode_agent.session.manager import SessionManager
            sessions = await SessionManager.list(**owner, workspace_id="lab")
            return dict(sessions=[dict(id=s.id, count=len(s.messages), research_id=s.metadata.get("research_id"),
                                       goal_id=(s.metadata.get("goal_mode") or {}).get("id")) for s in sessions],
                        runs=len(list(base.rglob(".tcode/workflow/runs/*.json"))),
                        files=[p.name for p in folder.rglob("*.csv")])
        if action in {"seed-history", "seed-model", "seed-one", "seed-many"} and not flow:
            from tcode_agent.server.paper_wiki_loader import paper_wiki_module
            from tcode_agent.session.store_sqlite import SessionSQLiteStore

            def seed():
                if action in ("seed-history", "seed-model"):
                    pair = (("评测总体正确数 180/200，来源甲 150，来源乙 50。",
                             "评测总体正确数 156/200，来源甲 50，来源乙 150。") if action == "seed-history" else
                            ("评测准确率稳定。同设备的采样窗口为上午。", "评测准确率波动。同设备的采样窗口为夜间。"))
                    for report in pair:
                        trial = Exp.create_experiment(**scope, research_id=project, hypothesis_id=h.hypothesis_id,
                                                      title="样本质量")
                        Exp.update_experiment(trial.experiment_id, status="completed", result_summary=report, **scope)
                if action == "seed-history":
                    library = folder / ".tcode/plugins/paper_research_workflow/library"
                    wiki = paper_wiki_module().PaperWikiStore(library_root=library, workdir=str(folder),
                                                           vector_search_enabled=False)
                    wiki.save_page(dict(page_id="sampling", title="抽样",
                                        content="来源甲、乙的采样方式不同，入选条件存在差异。"), actor=user.user_id)
                n = 500 if action == "seed-many" else 1
                messages = [dict(id=f"decision-{i}", role="user", metadata=dict(outcome_status="completed"),
                                 content="下周决定要不要花一周重训。" if not i else f"月报归档记录 {i}")
                            for i in range(n)]
                if action == "seed-model":
                    messages[0]["content"] += " LAB_APPROVED"
                SessionSQLiteStore.upsert(dict(scope, id="study", messages=messages,
                                          metadata=dict(mode="research", research_id=project)), workdir=root)
                return dict(count=len(messages))

            return await asyncio.to_thread(seed)
        if action == "analyze":
            if live:
                raise HTTPException(409, "live review must be triggered by the service")
            return dict(state=await research_runtime.analyze_once(account))
        if action == "change" and not flow:
            # An already-committed change, backdated to avoid waiting through the 15-minute merge period.
            key = secrets.token_hex(8)
            now = datetime.fromtimestamp(time.time()-1000, timezone.utc).isoformat()
            with store.transaction(write=True) as db:
                notice = publish(db, store, dict(kind="decision", event_id=key, committed=True, verified=True,
                    title="校准结果已有实质变化", summary="请核对本周的独立复核记录。", changes_choice=True,
                    facts=[key], reason="changed", route_id=key, refs=[]), now=now)
            return dict(notice=notice)
        if action == "snapshot":
            return dict(project=project, experiment=experiment)
        raise HTTPException(404)

    app.mount("/", StaticFiles(directory=assets))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        with open(handshake, "x", opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
            json.dump(dict(start=origin + "/start/" + nonce, origin=origin, project=project,
                           experiment=experiment, reopened=reopened, pid=os.getpid()), f)
        try:
            server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
            server.run(sockets=[sock])
        except KeyboardInterrupt:
            pass
        finally:
            handshake.unlink(missing_ok=True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="r4-accept-") as root_dir:
        base = Path(root_dir)
        launch = (base, *(Path(arg) for arg in sys.argv[1:]), secrets.token_urlsafe(24))
        if not launch[2].name.startswith("flow-"):
            serve(*launch)
        else:
            for reopened in (False, True):
                proc = multiprocessing.get_context("spawn").Process(target=serve, args=(*launch, reopened))
                proc.start()
                try:
                    proc.join()
                except KeyboardInterrupt:
                    proc.join(timeout=3)
                    if proc.is_alive():
                        proc.terminate()
                    proc.join()
                    handshake = launch[2]
                    if handshake.is_file() and json.loads(handshake.read_text()).get("pid") == proc.pid:
                        handshake.unlink(missing_ok=True)
                    break
                if proc.exitcode or not (base / ".restart").exists():
                    sys.exit(proc.exitcode)
