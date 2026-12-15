"""Test both protocols without credentials, model services or real task inputs."""
import asyncio
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from evals.core.improvement_claims import CASES, paired
from evals.run_improvement_eval import main
from tcode_agent.learning.cases import benchmark
from tcode_agent.learning.contrast import experiment
from tcode_agent.learning.policy import Policy
from tcode_agent.providers.base import ChatResponse


def test_default_smoke_uses_bundled_cases_and_honors_explicit_paths(tmp_path):
    script = Path(__file__).resolve().parents[2] / "evals/run_eval.py"
    command = [sys.executable, "-I", str(script), "--workdir", str(tmp_path), "--out", "smoke.jsonl"]
    subprocess.run(command, cwd=tmp_path, capture_output=True, check=True, timeout=30)
    result = json.loads((tmp_path / "smoke.jsonl.summary.json").read_text())
    assert result["total_trials"] == 2
    assert result["agents"]["fixture"]["scores"]["annotated_claim_match"] == 1.0
    local = tmp_path / "cases.jsonl"
    local.write_bytes((script.parent / "datasets/approval_trace_smoke.jsonl").read_bytes())
    subprocess.run([*command, "--dataset", local.name], cwd=tmp_path, capture_output=True, check=True, timeout=30)
    result = json.loads((tmp_path / "smoke.jsonl.summary.json").read_text())
    assert result["total_trials"] == 1
    assert result["agents"]["fixture"]["scores"]["approved_async_once"] == 1.0
    missing = subprocess.run([*command, "--dataset", "missing.jsonl"], cwd=tmp_path,
                             capture_output=True, text=True, timeout=30)
    assert missing.returncode == 2 and "missing.jsonl" in missing.stderr


def test_benchmark_is_exportable_replayable_and_never_deployed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    dataset, out = tmp_path / "cases.jsonl", tmp_path / "result.json"
    first = main(["--export-cases", str(dataset), "--out", str(out)])
    replay = main(["--dataset", str(dataset), "--out", str(out)])
    assert replay == first == json.loads(out.read_text())
    assert not (tmp_path / ".tcode").exists()
    with pytest.raises(SystemExit):
        main(["--dataset", str(dataset), "--out", str(dataset)])
    assert len(dataset.read_text().splitlines()) == len(benchmark())


def test_paired_model_check_only_exposes_questions_and_alternates_order():
    calls = []
    candidate = Policy(**experiment(benchmark())["policy"])

    async def fake(**kwargs):
        messages = kwargs.pop("messages")
        assert len(messages) == 2 and kwargs["tools"] is None and kwargs["allow_protocol_fallback"] is False
        assert kwargs["max_tokens"] == 320 and kwargs["temperature"] == 0
        data = json.loads(messages[1].content)
        assert set(data) == {"request", "options", "abstracts"}
        variant = "Execution checks" in messages[0].content
        position = len(calls) // 2
        _, target, _, options, correct = CASES[position]
        if not variant:
            correct = 1 - correct
        calls.append((variant, messages[1].content))
        url = data["abstracts"][target]["url"]
        return ChatResponse(content=f"{options[correct]}[摘要]({url})", usage={"total_tokens": 27}, finish_reason="stop")

    report = asyncio.run(paired(NS(chat=fake), candidate))
    assert report["calls"] == len(calls) == 2 * len(CASES)
    for index in range(len(CASES)):
        left, right = calls[2*index:2*index+2]
        assert left[1] == right[1] and left[0] != right[0] and left[0] == bool(index % 2)
    anchors = report["metrics"]["source_receipt_accuracy"]
    assert anchors["before"] == anchors["after"] == len(CASES)
    claims = report["metrics"]["annotated_claim_match"]
    assert claims["before"] == 0 and claims["after"] == len(CASES)
    for arm in report["cost"].values():
        assert arm["known_tokens"] == 27 * len(CASES) and arm["unknown_usage"] == 0


def test_partial_model_check_retains_the_denominator_and_unknown_usage():
    async def fake(**kwargs):
        if "Execution checks" in kwargs["messages"][0].content:
            raise TimeoutError("do not log credentials or provider text")
        return ChatResponse(content="unknown", finish_reason="stop")

    report = asyncio.run(paired(NS(chat=fake), Policy(source="passage"), trials=2))
    total = len(CASES) * 2
    assert report["cost"]["candidate"]["errors"] == total
    assert report["cost"]["native"]["unknown_usage"] == total
    assert report["metrics"]["annotated_claim_match"]["total"] == total
    assert "credentials" not in str(report)


def test_cli_uses_real_provider_transport_but_never_sends_custom_cases(tmp_path, monkeypatch):
    from aiohttp import web
    from tcode_agent import providers

    create = providers.create_provider
    attempts = []

    def recording_provider(**kwargs):
        attempts.append(kwargs.get("single_attempt"))
        return create(**kwargs)

    monkeypatch.setattr(providers, "create_provider", recording_provider)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TCODE_CONFIG_ROOT", str(tmp_path))
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    private_cases = tmp_path / "private.jsonl"
    main(["--export-cases", str(private_cases), "--out", str(tmp_path / "initial.json")])
    private_cases.write_text(private_cases.read_text().replace("核对 CSV 表格", "DO-NOT-SEND"))
    assert "DO-NOT-SEND" in private_cases.read_text()
    bodies = []

    async def server(request):
        payload = await request.json()
        bodies.append(payload)
        case = CASES[(len(bodies)-1)//2]
        _, target, _, choices, answer = case
        q = json.loads(payload["messages"][-1]["content"])
        url = q["abstracts"][target]["url"]
        return web.json_response({
            "id": "test", "object": "chat.completion", "created": 0, "model": "local",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": f"{choices[answer]}[摘要]({url})"}}],
            "usage": {"prompt_tokens": 70, "completion_tokens": 9, "total_tokens": 79}})

    async def exercise():
        app = web.Application()
        app.router.add_post("/v1/chat/completions", server)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        config = {"provider": {"test": {"npm": "@ai-sdk/openai-compatible", "options": {
            "baseURL": f"http://127.0.0.1:{runner.addresses[0][1]}/v1", "apiKey": "fixture-only",
            "apiMode": "chat"}, "models": {"local": {}}}}}
        (tmp_path / "tcode.json").write_text(json.dumps(config))
        try:
            return await asyncio.to_thread(main, [
                "--model", "test/local", "--dataset", str(private_cases), "--out", str(tmp_path / "paired.json")])
        finally:
            await runner.cleanup()

    report = asyncio.run(exercise())["model_check"]
    assert attempts == [True]
    assert len(bodies) == 12 and all(not body.get("tools") for body in bodies)
    assert "DO-NOT-SEND" not in str(bodies) and "fixture-only" not in str(report)
    assert report["metrics"]["annotated_claim_match"]["after"] == 6
    assert report["cost"]["native"]["known_tokens"] == 6 * 79
