import asyncio
import base64
import hashlib
import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from tcode_agent.plugins import panel_runs
from tcode_agent.plugins.declarative_agents import read_agents
from tcode_agent.plugins.manifest import load_manifest, PluginManifestSchemaError


SAMPLES = Path(__file__).resolve().parents[1] / "examples/plugins"


@pytest.fixture
def sample(tmp_path):
    return Path(shutil.copytree(SAMPLES / "evidence-assistant", tmp_path / "plugin"))


def test_panel_contract_before_load(sample):
    path = sample / "plugin.json"
    m = json.loads(path.read_text())
    m["panels"][0]["agent"] = "unrelated_agent"
    path.write_text(json.dumps(m))
    with pytest.raises(PluginManifestSchemaError, match="must belong"):
        load_manifest(sample)
    m["panels"][0]["entry"] = "missing.html"
    path.write_text(json.dumps(m))
    with pytest.raises(PluginManifestSchemaError, match="does not exist"):
        load_manifest(sample)


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_session_retry_revocation_and_restart(sample, tmp_path, monkeypatch, anyio_backend):
    manifest = load_manifest(sample)
    agents = {a.name: a for a in read_agents(sample, manifest)}
    panel = {**manifest.panels[0], "model_id":"deepseek/deepseek-v4-pro"}
    plugin = SimpleNamespace(name=manifest.name, agents=list(agents))
    config = {"name":manifest.name, "panel_grants":["team.run","document.read"]}
    manager = SimpleNamespace(workdir=str(tmp_path), _load_configured_plugins=lambda:[config])
    session = SimpleNamespace(tenant_id="t", user_id="u", id="s1", metadata={"model":"deepseek/deepseek-v4-flash"})
    reached, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def chat(**kwargs):
        calls.append(kwargs)
        reached.set()
        await release.wait()
        return SimpleNamespace(content="test evidence")
    def create_provider(**kwargs):
        assert kwargs["model_ref"] == panel["model_id"]
        return SimpleNamespace(chat=chat)

    monkeypatch.setattr(panel_runs, "create_provider", create_provider)
    monkeypatch.setattr(panel_runs.PluginRegistry, "get", lambda name:plugin)
    monkeypatch.setattr(panel_runs.BuiltinAgents, "get", agents.get)
    pdf = (SAMPLES / "证据核对示例.pdf").read_bytes()
    turn = panel_runs.PanelTurn(request_id=uuid4(), question='比较两组数据和 "对照组"',
        document_name="样例.pdf", pdf=base64.b64encode(pdf).decode())
    parse_pdf, decode_pdf = panel_runs._read_pdf, base64.b64decode
    parses, decodes = [], []

    def record_parse(encoded):
        parses.append(encoded)
        return parse_pdf(encoded)

    def record_decode(encoded, *args, **kwargs):
        if encoded == turn.pdf:
            decodes.append(encoded)
        return decode_pdf(encoded, *args, **kwargs)

    monkeypatch.setattr(panel_runs, "_read_pdf", record_parse)
    monkeypatch.setattr(base64, "b64decode", record_decode)
    results = await asyncio.gather(*(panel_runs.start(manager,session,plugin,panel,turn) for _ in range(2)))
    assert results[0]["id"] == results[1]["id"]
    assert parses and parses == decodes
    await asyncio.wait_for(reached.wait(), 2)
    assert len(panel_runs.history(manager,session,plugin,panel)) == 1
    other = SimpleNamespace(tenant_id="t", user_id="u", id="s2", metadata={})
    assert panel_runs.history(manager,other,plugin,panel) == []
    with pytest.raises(HTTPException) as error:
        await panel_runs.start(manager,session,plugin,panel,turn.model_copy(update={"question":"new question"}))
    assert error.value.status_code == 409
    config["panel_grants"].remove("document.read")
    release.set()
    await asyncio.gather(*list(panel_runs._tasks.values()))
    assert len(calls) == 1
    saved = panel_runs.history(manager,session,plugin,panel)[0]
    assert saved["status"] == "interrupted"
    directory = panel_runs.record_directory(manager,session,plugin,panel)
    archived = directory / f"{turn.request_id}.json"
    record=json.loads(archived.read_text())
    assert record["fingerprint"] == hashlib.sha256(turn.model_dump_json().encode()).hexdigest()
    assert archived.with_suffix(".pdf").read_bytes() == pdf
    record.update(status="running", boot="previous-process")
    archived.write_text(json.dumps(record))
    assert panel_runs.read_record(archived)["status"] == "interrupted"
