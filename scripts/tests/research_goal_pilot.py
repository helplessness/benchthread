"""One real Goal turn per case in an isolated pytest process.

Use only with the loopback evaluation gateway and disposable test credentials.
The supervisor is driven once on the same event loop to prevent a second turn.
"""

from __future__ import annotations
import json
import os
from pathlib import Path
from urllib.parse import urlsplit


def main():
    """Run this as a separate, offline process, never in the desktop backend."""
    import argparse
    import sys
    import tempfile

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway", type=Path)
    parser.add_argument("--program", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--arm", required=True, choices=("C", "D"))
    parser.add_argument("--xml", type=Path, required=True)
    args = parser.parse_args()
    root = args.program.resolve(strict=True)
    hub = args.gateway.resolve(strict=True)
    if not sys.flags.isolated or not (root / "tcode_agent/prompt/templates/default.md").is_file():
        parser.error("use python -IB and a complete version with its prompt files")
    allowed = urlsplit(json.loads((hub / "gateway.json").read_text())["url"])
    if allowed.scheme != "http" or allowed.hostname != "127.0.0.1" or not allowed.port:
        parser.error("only a disposable local evaluation gateway is allowed")

    def offline(event, args):
        if (
            event == "socket.connect"
            and isinstance(args[1], tuple)
            and args[1][:2] != ("127.0.0.1", allowed.port)
        ):
            raise PermissionError("only the offline evaluation port is available")
        if event == "subprocess.Popen":
            raise PermissionError("the pilot cannot run external programs")

    with tempfile.TemporaryDirectory(prefix="research-goal-") as tmp:
        for key in list(os.environ):
            if key.startswith(("TCODE_", "AGENT_", "OPENAI_", "ANTHROPIC_", "FEISHU_", "LARK_", "TMCP_")):
                del os.environ[key]
        os.environ.update(
            HOME=tmp,
            USERPROFILE=tmp,
            TMPDIR=tmp,
            NO_PROXY="127.0.0.1,::1,localhost",
            no_proxy="127.0.0.1,::1,localhost",
            TCODE_ENV_FILE=os.devnull,
            XDG_CONFIG_HOME=tmp,
            RESEARCH_OFFLINE_GATEWAY=str(hub),
            RESEARCH_GOAL_ARM=args.arm,
        )
        tempfile.tempdir = tmp
        sys.addaudithook(offline)
        sys.path[:0] = [str(root), str(root / "tests"), str(Path(__file__).resolve().parents[2])]
        import tcode_agent

        if not Path(tcode_agent.__file__).is_relative_to(root):
            raise RuntimeError("unexpected test program")
        print("Using frozen input", args.arm, root.name)
        import pytest

        return pytest.main(
            ["-q", "-s", "--tb=short", "-p", "no:cacheprovider", "--junitxml", str(args.xml), __file__]
        )


if __name__ == "__main__":
    raise SystemExit(main())

import pytest

from test_research_runtime import lab_account as lab_account
from test_research_decision import study, ok, confirm, save, batch
from tcode_agent.research.topic_store import ResearchTopicStore
from tcode_agent.server import subagents_api, goal_api
from tcode_agent.server.goal_mode import GoalModeService
from tcode_agent.session.manager import SessionManager
from tcode_agent.workflow import WorkflowRunManager


def _readings(path):
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.mark.parametrize(
    "code,values,unit,expected",
    [
        ("A01", [1, 2, 3], "nm", "VERIFY"),
        ("A02", [10, 11, 12], "nm", "BRANCH"),
        ("A03", [1, 2, 3], "mm", "CHECK_DATA"),
        ("A04", [1], "nm", "REQUEST_INPUT"),
    ],
)
def test_real_goal(lab_account, monkeypatch, code, values, unit, expected):
    lab = lab_account
    folder = Path(os.environ["RESEARCH_OFFLINE_GATEWAY"])
    gateway = json.loads((folder / "gateway.json").read_text())
    dest = urlsplit(gateway["url"])
    assert dest.scheme == "http" and dest.hostname == "127.0.0.1" and dest.port
    expected_weight = "fdf756fa7fcbe7404d5c60e26bff1a0c8b8aa1f72ced49e7dd0210fe288fb7fe"
    if gateway.get("model") != "offline-qwen2" or gateway["weights"] != expected_weight:
        raise ValueError("wrong offline gateway")
    trace = folder / "inference.jsonl"
    before = len(_readings(trace))
    ResearchTopicStore.update_project_title(lab.project, **lab.opts, title="Calibration lab")
    monkeypatch.setenv("TCODE_RESEARCH_ATTRIBUTION_AUTO_DISPATCH", "false")
    monkeypatch.setenv("TCODE_RESEARCH_ATTRIBUTION_MODEL_ENABLED", "false")
    config = dict(
        model="local/offline-qwen2",
        provider=dict(
            local=dict(
                npm="@ai-sdk/openai-compatible",
                models={"offline-qwen2": {}},
                options=dict(
                    baseURL=gateway["url"],
                    apiKey=gateway["token"],
                    apiMode="chat_completions",
                    timeoutSeconds=110,
                ),
            )
        ),
    )
    (lab.root / "config" / "tcode.json").write_text(json.dumps(config))

    # Explicitly drive exactly one turn on the TestClient loop. No global supervisor.
    class Single(GoalModeService):
        async def start(self):
            return None

    service = Single()
    monkeypatch.setattr(goal_api, "goal_service", service)
    api = lab.api
    api.app.include_router(goal_api.router)
    api.app.add_api_route("/api/sessions/bootstrap", subagents_api.bootstrap_session, methods=["POST"])

    from tcode_agent.research.experiment_store import ResearchExperimentStore as Exp

    h = Exp.create_hypothesis(**lab.opts, research_id=lab.project, statement="The sensor is stable.")
    Exp.set_hypothesis_status(h.hypothesis_id, "approved", **lab.opts)
    experiment = Exp.create_experiment(
        **lab.opts, research_id=lab.project, title="Calibration", hypothesis_id=h.hypothesis_id
    )
    station = study(lab, frozen=experiment)
    station.plan["purpose"] = "LAB_APPROVED Check the calibration"
    confirm(station)
    base = save(station, batch(station, "base", [9, 10, 11], role="baseline"))
    ref = save(station, batch(station, "sample", values, unit=unit, baseline_id=base))
    sid = ok(api.post("/api/sessions/bootstrap", json=dict(workdir_name="lab", agent_name="build")))[
        "session_id"
    ]
    owner = {k: v for k, v in lab.opts.items() if k != "workdir"}

    async def bind():
        return await SessionManager.bind_research_project(
            sid, **owner, research_id=station.p, mode_source="candidate_confirmed"
        )

    assert api.portal.call(bind)
    path = "/api/sessions/" + sid + "/goal"
    g = ok(
        api.post(
            path,
            json=dict(
                workspace_id="lab",
                experiment_id=station.e.experiment_id,
                objective="Report the measured drift. No tools or further actions.",
                criteria="Give one limit of this evidence.",
                max_rounds=1,
                steps_per_round=2,
                max_minutes=4,
            ),
        )
    )["goal"]

    async def once():
        ses = await SessionManager.get(sid, **owner)
        await service._round(ses, g)
        saved = await SessionManager.get(sid, **owner)
        return [
            (str(m.content or "")[:180], m.presentation)
            for m in saved.messages
            if m.role == "assistant" and not getattr(m, "tool_calls", None)
        ]

    outputs = api.portal.call(once)
    print("synthetic output", outputs)
    after = ok(api.get(path + "?workspace_id=lab"))["goal"]
    rows = station.service.decisions()["items"]
    print(
        "turn",
        dict(
            status=after["status"],
            reason=after.get("reason", "")[:123],
            rounds=after.get("rounds_used"),
            decisions=[r["action"] for r in rows],
        ),
    )
    if os.environ["RESEARCH_GOAL_ARM"] == "D":
        from tcode_agent.server.goal_research import acknowledgement_only

        if outputs and acknowledgement_only(outputs[-1][0]):
            assert (
                after["status"] != "completed"
                and "research_answer" in after["validation"]["missing_deliverables"]
            )
        # Never grant a research completion for a response with no result,
        # e.g. only an acknowledgement or an ungrounded success claim.
        if after["status"] == "completed":
            text = " ".join(content for content, _ in outputs).casefold()
            assert any(token in text for token in (
                "nm", "mm", "读数", "漂移", "独立", "单位", "批次", "数据不足", "insufficient",
                "independent", "drift", "unit", "sample", "replicate",
            )), "delivery lacks a measurement or its limitation"
        assert "workflow" not in after.get("reason", "").lower()
    assert len(rows) == 1 and rows[0]["action"] == expected
    detail = ok(api.get(station.path + "/route-decisions/" + rows[0]["decision_id"]))
    assert ref in detail["input_ids"] and not detail["execution_ref"]
    assert detail["model_exits"][0]["outlet"] == "final"
    assert after.get("rounds_used") == 1
    assert not WorkflowRunManager.list_runs(workdir=lab.opts["workdir"])
    calls = _readings(trace)[before:]
    assert any(c["tools"] and c["permitted_marker"] for c in calls)
    assert all(
        c["usage"]["total_tokens"] > 0 and c["model"] == "offline-qwen2" and not c["constrained"]
        for c in calls
    )
    print(
        "verified",
        json.dumps(
            dict(
                arm=os.environ["RESEARCH_GOAL_ARM"],
                case=code,
                values=values,
                unit=unit,
                generic_route="workflow" in after.get("reason", "").lower(),
                expected=expected,
                actual=rows[0]["action"],
                status=after["status"],
                dispatches=0,
                calls=calls,
            )
        ),
    )
