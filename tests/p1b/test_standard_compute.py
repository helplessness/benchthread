"""Controlled protocol integration, distinct from the post-freeze Z01 qualification."""
import json
import os
from contextlib import contextmanager
from pathlib import Path
import socket
import subprocess
import sys
from uuid import uuid4

import pytest

from test_compute import call, data, file_relay, port, select, wait
from test_site_files import operation, upload

from tcode_agent.protocol.compute import input_fact
from tcode_agent.server.compute import storage


def test_catalog_warm_read_covers_all_methods_without_caching_live_objects(monkeypatch):
    from copy import deepcopy
    from tcode_agent.server.compute import catalog

    calls = []
    checked = catalog._schema

    class CountingValidator:
        def validate(self, data):
            calls.append("declaration")

    monkeypatch.setattr(catalog, "_checked", {})
    monkeypatch.setattr(catalog, "_async_target_validator", CountingValidator)
    def count_method(value):
        calls.append("method")
        return checked(value)

    monkeypatch.setattr(catalog, "_schema", count_method)
    fixtures = []
    for index in range(10):
        tools = [{"name": f"case_{index}_{n}", "inputSchema": {"type": "object"}} for n in range(10)]
        fixtures.append({"targets": [{"id": "mcp", "tools": tools}]})
    for _ in range(2):
        for raw in deepcopy(fixtures):
            for tool in raw["targets"][0]["tools"]:
                _, current = catalog._checked_tool(raw, "mcp", tool["name"])
                assert current is tool
    assert calls.count("method") == 100 and calls.count("declaration") == 10

    # Validating one method cannot clear another, or trust changed content.
    raw = fixtures[0]
    tools = raw["targets"][0]["tools"]
    tools[1]["inputSchema"] = {"type": "string"}
    catalog._checked_tool(raw, "mcp", tools[0]["name"])
    for _ in range(2):
        with pytest.raises(ValueError):
            catalog._checked_tool(raw, "mcp", tools[1]["name"])
    assert calls.count("method") == 103


MODULE = """
from pathlib import Path
from pydantic import BaseModel
from tcode_artifacts.compute import Tool, File

class Options(BaseModel):
    key: str
    caps: bool = True

def facts(input_config: Options) -> dict:
    text = input_config.key
    return dict(text=text.upper() if input_config.caps else text)

def length(source: str) -> dict:
    return dict(size=Path(source).stat().st_size)

def render(text: str, *, output_dir: str):
    Path(output_dir, 'text.txt').write_text(text)

def concatenate(items: list[str], *, output_dir: str, separator: str = '|'):
    Path(output_dir, 'text.txt').write_text(separator.join(Path(p).read_text() for p in items))

text_file = File(extensions=('.txt',), enforce_extensions=True)
TOOLS = [Tool(facts, files={}), Tool(length, files={'source': text_file}),
         Tool(render, files={}, output='artifact-bundle-v1'),
         Tool(concatenate, files={'items': text_file}, output='artifact-bundle-v1')]
"""


@contextmanager
def remote(tmp_path, relay, *, personal=False):
    root = tmp_path / "provider"
    sdk = Path(__file__).resolve().parents[2] / "packages/artifact-sdk/src"
    server = tmp_path / "provider.json"
    (tmp_path / "ordinary.py").write_text(MODULE)
    bound = port()
    config = dict(name="examples", root=str(root), mode="async", revision="one", port=bound,
                  stations=[dict(id="first", origin=relay.url, service="lab", token=relay.secret)])
    if personal:
        config["personal_service"] = "personal"
    server.write_text(json.dumps(config))
    server.chmod(0o600)
    log = tmp_path / "output.log"
    env = dict(PATH=os.environ["PATH"], HOME=str(tmp_path), TMPDIR=str(tmp_path), PYTHONPATH=str(sdk),
               PYTHONNOUSERSITE="1", PYTHON_KEYRING_BACKEND="keyring.backends.null.Keyring")
    with log.open("w") as out:
        proc = subprocess.Popen([sys.executable, "-B", "-m", "tcode_artifacts.compute_server",
                                 "ordinary", "--config", str(server)],
                                cwd=tmp_path, env=env, stdout=out, stderr=out)
        try:
            def ready():
                assert proc.poll() is None, log.read_text()[-380:]
                with socket.socket() as sock:
                    return not sock.connect_ex(("127.0.0.1", bound))
            wait(ready, 20)
            yield f"http://127.0.0.1:{bound}/mcp"
        finally:
            proc.terminate()
            try:
                proc.wait(8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def test_registered_multi_method_all_file_directions(sites, tmp_path):
    with file_relay() as relay:
        relay.secret = "station." + uuid4().hex
        with remote(tmp_path, relay) as url, sites(
                TCODE_MCP_CONFIG=str(tmp_path / "lab/mcp.json"), TCODE_SITE_FILES="lab") as site:
            relay.client = site.client()
            admin = site.owner()
            admin.create("other@example.test")
            member = site.web("other@example.test")
            settings = dict(site_async=True, url=url, token=relay.secret, members=[admin.uid], enabled=True)
            result = admin.call("mcp/config/examples", "PUT", **settings)
            assert len(result["server"]["tools"]) == 4
            assert not call(member, "targets")["targets"]
            methods = {row["tool"]: row["target_id"] for row in call(admin, "targets")["targets"]}
            assert len(set(methods.values())) == 4

            def submit(name, args, inputs=()):
                before = len(relay.traffic)
                request = data(admin, name, methods[name], parameters=args, inputs=list(inputs))
                key = call(admin, "jobs", request, status=201)["execution_id"]
                assert call(admin, "jobs", request)["execution_id"] == key
                wait(lambda: select(site.root / storage.STATION,
                                    "SELECT execution_id FROM station_usage WHERE execution_id=?", key), 20)
                row = call(admin, "jobs/" + key)
                assert row["execution_state"] == "succeeded", (name, row, relay.traffic[before:])
                produces_file = name in ("concatenate", "render")
                if produces_file:
                    # Usage can predate the seal. Observe only the same receipt
                    # before counting traffic. Never retry a failed read.
                    if row["publication_state"] == "pending":
                        wait(lambda: call(admin, "jobs/" + key)["publication_state"] != "pending", 20)
                        row = call(admin, "jobs/" + key)
                    assert row["publication_state"] == "published" and row["result_available"], row
                call(member, "jobs/" + key, status=404)
                actions = [r[0] for r in relay.traffic[before:]]
                assert actions.count("seal") == int(produces_file)
                assert ("read" in actions) == bool(inputs)
                assert all(r[1] == 200 for r in relay.traffic[before:])
                if name == "facts":
                    assert not actions and not (site.root / ".tcode/site-files").exists()
                print("CONTROLLED_STANDARD", json.dumps(dict(name=name, execution=key, actions=actions)))
                return row

            assert submit("facts", dict(key="Test", caps=False))["result"] == {"text": "Test"}
            refs = [upload(admin, text, title) for text, title in ((b"hello", "a.TXT"), (b"world", "b.txt"))]
            binding = operation(admin, "open")["binding"]
            facts = [operation(admin, "stat", ref=ref, binding=binding) for ref in refs]
            short = [dict(kind="artifact", artifact_id=ref["artifact_id"]) for ref in refs]
            # A caller can bind the right kind of reference to the wrong file.
            # Check the pinned manifest before accepting or reading any bytes.
            other = upload(admin, b"unrelated", "private.txt.md")
            invalid = dict(kind="artifact", artifact_id=other["artifact_id"])
            proof = operation(admin, "stat", ref=other, binding=binding)
            before = len(relay.traffic)
            for method, args, proofs, field in (
                ("length", {"source": invalid}, [input_fact("/source", proof)], "source"),
                ("concatenate", {"items": [short[0], invalid]},
                 [input_fact("/items/0", facts[0]), input_fact("/items/1", proof)], "items.1"),
            ):
                invalid_request = data(admin, "invalid-" + method, methods[method], parameters=args, inputs=proofs)
                rejected = call(admin, "jobs", invalid_request, status=400)
                assert rejected["argument_error"]["field"] == field and "private" not in str(rejected)
            assert len(relay.traffic) == before
            row = submit("length", {"source": short[0]}, [input_fact("/source", facts[0])])
            assert row["result"] == {"size": 5}
            for name, args, inputs, expected in (
                ("render", {"text": "hello"}, [], b"hello"),
                ("concatenate", {"items": list(reversed(short))},
                 [input_fact("/items/" + str(i), x) for i, x in enumerate(reversed(facts))], b"world|hello"),
            ):
                row = submit(name, args, inputs)
                detail = "jobs/" + row["execution_id"]
                out = call(admin, detail + "/artifacts")
                read = operation(admin, "read", binding=binding, ref=out["ref"], index=0, offset=0)
                assert read == expected
            store, = (tmp_path / "provider/jobs").glob("*/jobs.sqlite")
            assert [r["executions"] for r in select(store, "SELECT executions FROM activity")] == [1] * 4
            assert relay.secret.encode() not in store.read_bytes()


def test_one_process_independent_accounts_and_station(tmp_path):
    import asyncio
    import httpx
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport
    from tcode_artifacts.personal_tokens import PersonalTokens

    tokens = PersonalTokens(tmp_path / "provider/personal")
    alice, bob = [tokens.manage("issue", n) for n in ("one", "two")]
    tokens.manage("grant-compute", "one")
    tokens.manage("grant-compute", "two")
    with file_relay() as relay:
        relay.secret = "station." + uuid4().hex
        with remote(tmp_path, relay, personal=True) as url:
            def client(credential, **extra):
                return Client(StreamableHttpTransport(url, headers={"Authorization": "Bearer " + credential, **extra}))

            def upload_file():
                result = httpx.post(url.removesuffix("mcp") + "artifact/api/v1/artifacts", trust_env=False,
                                    headers={"X-Artifact-Token": alice}, files={"file": ("a.txt", b"short")})
                result.raise_for_status()
                ref = result.json()["ref"]
                return dict(kind="artifact", artifact_id=ref["artifact_id"], service_id="personal")

            async def run():
                async with client(alice) as a, client(bob) as b, client(relay.secret) as station:
                    def facts():
                        return dict(request_id="same", tool="facts", arguments=dict(key="both"))
                    personal = json.loads((await a.read_resource("tcode://async-target/v1"))[0].text)
                    public = json.loads((await station.read_resource("tcode://async-target/v1"))[0].text)
                    assert personal.pop("computeCredential") == "account" and public == personal
                    revision = next(t["inputSchema"]["x-execution-revision"] for t in public["tools"]
                                    if t["name"] == "facts")
                    assert (await station.call_tool("submit_job", facts(), raise_on_error=False)).is_error
                    header = "X-TCode-Execution-Revision"
                    async with client(relay.secret, **{header: "0" * 64}) as stale:
                        assert (await stale.call_tool("submit_job", facts(), raise_on_error=False)).is_error
                    async with client(relay.secret, **{header: revision}) as pinned:
                        assert len({(await c.call_tool("submit_job", facts())).data["job_id"]
                                    for c in (a, b, pinned)}) == 3
                    req = dict(request_id="personal", tool="length", arguments={"source": upload_file()})
                    assert (await b.call_tool("submit_job", req, raise_on_error=False)).is_error
                    job = (await a.call_tool("submit_job", req)).data["job_id"]
                    for _ in range(60):
                        row = (await a.call_tool("get_job_status", {"job_id": job})).data
                        if row["status"] != "running":
                            break
                        await asyncio.sleep(.10)
                    assert row["status"] == "completed" and row["executions"] == 1
                    assert (await a.call_tool("get_job_result", {"job_id": job})).data == {"size": 5}
                    for c in (b, station):
                        assert (await c.call_tool("get_job_status", {"job_id": job}, raise_on_error=False)).is_error
                    tokens.manage("revoke-compute", "one")
                    assert (await a.call_tool("submit_job", dict(facts(), request_id="new"),
                                              raise_on_error=False)).is_error
                    assert (await a.call_tool("get_job_result", {"job_id": job})).data == {"size": 5}
                    assert not relay.traffic
            asyncio.run(run())
