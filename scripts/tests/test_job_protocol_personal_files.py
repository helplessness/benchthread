"""Real local MCP and Artifact HTTP, with a file-copy worker instead of compute."""
import asyncio
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import socket

import httpx
import pytest
import uvicorn
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from tcode_agent.server.managed_job_protocol import (
    LOCAL_TOKEN, WORKER_HEADER, WORKER_TOKEN, bridge_worker_environment, managed_job_protocol,
)


def test_current_owner_hands_off_only_approved_files_and_recovers_original_job(tmp_path, monkeypatch):
    sdk = Path(__file__).resolve().parents[2] / "packages/artifact-sdk/src"
    monkeypatch.syspath_prepend(str(sdk))
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(sdk), os.environ.get("PYTHONPATH", "")]))
    from tcode_artifacts import ArtifactIO
    from tcode_artifacts.personal_tokens import PersonalTokens, current_owner
    from tcode_artifacts.server import run_personal_mcp

    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("TCODE_DESKTOP_DEV_LOCAL_SERVICES", "1")
    monkeypatch.setenv("TCODE_DESKTOP_PAUSE_REMOTE_SERVICES", "0")
    root = tmp_path / "provider"
    users = PersonalTokens(root)
    alice = users.manage("issue", "alice")
    bob = users.manage("issue", "bob")
    owner = users.owner(alice)
    service = "fixture-files"
    name = "plugin-" + "a" * 32
    config = tmp_path / "mcp.json"
    jobs, grants, submissions = {}, {}, []
    mcp = FastMCP("Loopback file copy")

    @mcp.tool
    def submit_copy(request_id: str, tool: str, arguments: dict) -> dict:
        assert tool == "copy_file"
        assert current_owner() == owner
        submissions.append(request_id)
        grants[request_id] = ArtifactIO().delegate_job(root, [arguments["input_file"]])
        jobs[request_id] = {"status": "running"}
        # A lost receipt must lead to a lookup, never to another submission.
        raise RuntimeError("simulated response loss after provider admission")

    @mcp.tool
    def lookup_copy(request_id: str) -> dict:
        assert current_owner() == owner
        return {"job_id": request_id} if request_id in jobs else {}

    @mcp.tool
    def copy_status(job_id: str) -> dict:
        assert current_owner() == owner
        return {"status": jobs[job_id]["status"]}

    uri = "ui://file-copy/checksum"
    @mcp.resource(uri, mime_type="text/html;profile=mcp-app")
    def copy_view() -> str:
        return "<html><title>Copy checksum</title></html>"

    @mcp.tool(meta={"ui":{"resourceUri":uri}}, annotations={"readOnlyHint":True})
    def copy_result(job_id: str) -> dict:
        assert current_owner() == owner
        return jobs[job_id]

    def connect(url, *, worker=False):
        headers = {"Authorization": "Bearer " + os.environ[LOCAL_TOKEN]}
        if worker:
            headers[WORKER_HEADER] = bridge_worker_environment()[WORKER_TOKEN]
        return Client(StreamableHttpTransport(url, headers=headers))

    async def call(client, method, data):
        return (await client.call_tool(method, {"input": data})).structured_content

    async def run():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            app = []
            with monkeypatch.context() as capture:
                capture.setattr(uvicorn, "run", lambda value, **_: app.append(value))
                run_personal_mcp(mcp, data_dir=root, service_id=service, files=True, port=port)
            httpd = uvicorn.Server(uvicorn.Config(app[0], log_level="error"))
            serving = asyncio.create_task(httpd.serve(sockets=[sock]))
            try:
                async with asyncio.timeout(5):
                    while not httpd.started:
                        await asyncio.sleep(.02)
                base = f"http://127.0.0.1:{port}"
                binding = {"url": base + "/mcp", "personal_artifact_id": service,
                           "personal_artifact_owner": ["lab", "alice"], "headers": {"Authorization": "Bearer " + alice}}
                config.write_text(json.dumps({"file-store": binding}))
                source = b"owner-scoped copy fixture\n"
                async with httpx.AsyncClient(trust_env=False) as http:
                    async def upload(token, filename):
                        response = await http.post(base + "/artifact/api/v1/artifacts", files={"file": (filename, source)},
                                                   headers={"Authorization": "Bearer " + token})
                        return response.raise_for_status().json()["ref"]

                    approved = await upload(alice, "approved.txt")
                    unapproved = await upload(alice, "not-approved.txt")
                    other = await upload(bob, "other-user.txt")
                    declaration = {"server": name, "owner": "lab/alice", "plugin": "copy-test", "url": binding["url"],
                                   "credential_binding": "file-store",
                                   "execution": {"mode": "remote-job", "submitTool": "submit_copy", "statusTool": "copy_status",
                                                 "resultTool": "copy_result", "lookupTool": "lookup_copy"},
                                   "tools": [{"name": "copy_file", "inputSchema": {"type": "object", "required": ["input_file"],
                                              "properties": {"input_file": {"type": "object"}}, "additionalProperties": False},
                                              "output": {"contract": "artifact-bundle-v1"}}]}
                    data = {"tenant_id": "lab", "user_id": "alice", "workspace_id": "ws", "run_id": "copy-once",
                            "target_server": name, "target_tool": "copy_file", "arguments": {"input_file": approved}}
                    with managed_job_protocol(tmp_path, configs=[config]) as url:
                        registry = url.removesuffix("/mcp") + "/api/v1/target-registrations/" + name
                        auth = {"X-Target-Registry-Token": os.environ["TMCP_TARGET_REGISTRY_TOKEN"]}
                        assert (await http.put(registry, headers=auth, json={**declaration, "owner": "lab/bob"})).status_code == 400
                        assert (await http.put(registry, headers=auth, json={**declaration, "url": base + "/different"})).status_code == 400
                        assert (await http.put(registry, headers=auth, json={**declaration, "headers": binding["headers"]})).status_code == 400
                        version = (await http.put(registry, headers=auth, json=declaration)).raise_for_status().json()["version"]
                        data["target_version"] = version
                        async with connect(url) as chat:
                            assert (await chat.call_tool("submit_job", {"input": data}, raise_on_error=False)).is_error
                        async with connect(url, worker=True) as worker:
                            denied = await call(worker, "submit_job", {**data, "user_id": "bob"})
                            assert denied["submission_state"] == "not_sent" and not submissions
                            receipt = await call(worker, "submit_job", data)
                            assert (await call(worker, "submit_job", data))["job_id"] == receipt["job_id"]
                        async with asyncio.timeout(5):
                            while not grants:
                                await asyncio.sleep(.02)
                    job_id = receipt["job_id"]
                    grant = grants[job_id]
                    assert submissions == [job_id]
                    job_headers = {"X-Artifact-Token": grant}
                    for ref in (unapproved, other):
                        denied = await http.get(base + "/artifact/api/v1/artifacts/" + ref["artifact_id"], headers=job_headers)
                        assert denied.status_code == 403

                    def copy_file():
                        io = ArtifactIO(base + "/artifact", token=grant, service_id=service, services={})
                        output = tmp_path / "output"
                        output.mkdir()
                        path = io.materialize(approved, output / "copy.txt")
                        return io.upload_directory(output), hashlib.sha256(path.read_bytes()).hexdigest()

                    bundle, digest = await asyncio.to_thread(copy_file)
                    users.finish_grant(grant)
                    revoked = await http.get(base + "/artifact/api/v1/artifacts/" + approved["artifact_id"], headers=job_headers)
                    assert revoked.status_code == 401
                    jobs[job_id] = {"status": "completed", "output_bundle": bundle, "sha256": digest}
                    with managed_job_protocol(tmp_path, configs=[config]) as url:
                        async with connect(url, worker=True) as worker:
                            recovered = await call(worker, "lookup_job_submission", data)
                            assert recovered["job_id"] == job_id
                            config.write_text(json.dumps({"file-store": {**binding, "headers": {"Authorization": "Bearer " + bob}}}))
                            assert (await worker.call_tool("collect_job_result", {"input": recovered}, raise_on_error=False)).is_error
                            config.write_text(json.dumps({"file-store": binding}))
                            collected = await call(worker, "collect_job_result", recovered)
                            assert collected["result_app"] == {"uri":uri, "tool":"copy_result", "server":name}
                            endpoint = url.removesuffix("/mcp") + "/api/v1/job-app"
                            credentials = {"Authorization":"Bearer " + os.environ[LOCAL_TOKEN],
                                           WORKER_HEADER:bridge_worker_environment()[WORKER_TOKEN]}
                            body = {**recovered, **{k:data[k] for k in ("tenant_id","user_id","workspace_id")}}
                            opened = (await http.post(endpoint, headers=credentials, json=body)).raise_for_status().json()
                            assert "Copy checksum" in opened["contents"][0]["text"]
                            assert opened["tool_result"]["structuredContent"]["sha256"] == digest
                            for altered in ({"user_id":"bob"}, {"call":{"name":"submit_copy","arguments":{}}}):
                                assert (await http.post(endpoint,headers=credentials,json={**body,**altered})).status_code == 409
                            # The web host gets the receipt from the tracker, never from the browser.
                            from fastapi import FastAPI
                            from types import SimpleNamespace
                            from unittest.mock import AsyncMock
                            from tcode_agent.runtime.shared_tracker import SharedTracker
                            from tcode_agent.server import mcp_apps_api
                            public = FastAPI()
                            public.include_router(mcp_apps_api.router)
                            scope = {k:data[k] for k in ("user_id","tenant_id","workspace_id")}
                            session = SimpleNamespace(id="chat", workdir=tmp_path, **scope)
                            task = {"session_id":"chat", "execution_channel":"bridge","workspace":scope,
                                    "job_ref":{**recovered, "broker":"tcode-local"}}
                            with monkeypatch.context() as patch:
                                patch.setenv("TCODE_MCP_APPS_ENABLED", "1")
                                patch.setattr(mcp_apps_api, "_owned_session", AsyncMock(return_value=session))
                                patch.setattr(SharedTracker, "get_task", lambda **kw: task)
                                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=public), base_url="http://test") as web:
                                    path = "/api/mcp-apps/v1/job-result"
                                    pointer = {"session_id":"chat","identifier":"local-copy"}
                                    visible = (await web.post(path,json=pointer)).raise_for_status()
                                    assert visible.json()["contents"] == opened["contents"]
                                    assert recovered["job_token"] not in visible.text and alice not in visible.text
                                    task["session_id"] = "different-chat"
                                    assert (await web.post(path,json=pointer)).status_code == 404
                    assert collected["output_bundle"] == bundle
                    assert collected["target_result"]["sha256"] == hashlib.sha256(source).hexdigest()
                    downloaded = await asyncio.to_thread(ArtifactIO(base + "/artifact", token=alice, service_id=service,
                                                         services={}).materialize, bundle, tmp_path / "download")
                    assert (downloaded / "copy.txt").read_bytes() == source
                    assert submissions == [job_id]
                    db = (tmp_path / ".tcode/job-protocol/tcode-jobs.sqlite3").read_bytes()
                    assert not any(secret.encode() in db for secret in (alice, bob, grant))
            finally:
                httpd.should_exit = True
                with suppress(asyncio.CancelledError):
                    await serving

    asyncio.run(run())
