import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect

from tcode_agent.server import job_artifacts_api, managed_files


@pytest.fixture
def anyio_backend():
    return "asyncio"


def artifact_app(monkeypatch, root, remote_url="", preview_port=None):
    app = FastAPI()
    app.include_router(job_artifacts_api.router)
    monkeypatch.setattr(job_artifacts_api, "auth_required", lambda: True)
    monkeypatch.setattr(
        job_artifacts_api,
        "_workspace_context_from_request",
        lambda request: SimpleNamespace(
            tenant_id="tenant",
            user_id=request.headers.get("x-test-owner", "owner"),
            workspace_id="workspace",
        ),
    )
    monkeypatch.setattr(
        job_artifacts_api,
        "_load_job_workspace",
        AsyncMock(return_value=({}, {
            "owner": {"tenant_id": "tenant", "subject": "owner"},
            "workspace_id": "workspace",
            "artifact_source": {"root": root, "remote_base_url": remote_url},
            "preview_ports": [preview_port] if preview_port else [],
        })),
    )
    return app


def test_local_artifact_preview_is_bounded_and_download_is_complete(tmp_path, monkeypatch):
    root = tmp_path / "outputs"
    root.mkdir()
    data = "hello你好\r\n".encode()
    (root / "output.txt").write_bytes(data)
    (root / "binary.txt").write_bytes(b"bin\0data")
    monkeypatch.setattr(managed_files, "TEXT_PREVIEW_BYTES", 6)
    with TestClient(artifact_app(monkeypatch, str(root))) as client:
        prefix = "/api/jobs/job/artifacts"
        response = client.get(f"{prefix}/content", params={"path": "output.txt"})
        assert response.status_code == 200, response.text
        preview = response.json()
        assert preview["content"] == "hello"
        assert preview["truncated"] is True
        assert preview["size"] == len(data)
        assert client.get(f"{prefix}/download", params={"path": "output.txt"}).content == data
        assert client.get(f"{prefix}/content", params={"path": "binary.txt"}).status_code == 400
        assert client.get(f"{prefix}/content", params={"path": "../output.txt"}).status_code == 403
        assert client.get(
            f"{prefix}/download", params={"path": "output.txt"}, headers={"x-test-owner": "other"}
        ).status_code == 404


@pytest.mark.anyio
@pytest.mark.parametrize("abort", [False, True])
async def test_remote_download_streams_range_and_closes_on_disconnect(monkeypatch, abort):
    first_chunk_sent = asyncio.Event()
    upstream_closing = asyncio.Event()

    async def download(request):
        assert request.headers["Range"] == "bytes=1-4"
        assert request.headers["If-Range"] == '"fixture"'
        response = web.StreamResponse(
            status=206,
            headers={
                "Accept-Ranges": "bytes",
                "Content-Disposition": "attachment; filename=output.txt",
                "Content-Length": "4",
                "Content-Range": "bytes 1-4/6",
                "ETag": '"fixture"',
            },
        )
        await response.prepare(request)
        await response.write(b"bc")
        if abort:
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                upstream_closing.set()
                raise
        else:
            await asyncio.wait_for(first_chunk_sent.wait(), timeout=3)
            await response.write(b"de")
        return response

    remote = web.Application()
    remote.router.add_get("/api/jobs/job/artifacts/download", download)
    async with TestServer(remote) as relay:
        app = artifact_app(monkeypatch, "/outputs", str(relay.make_url("/")))
        body = bytearray()

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(message):
            if message["type"] == "http.response.start":
                assert message["status"] == 206
                headers = dict(message["headers"])
                assert headers[b"content-range"] == b"bytes 1-4/6"
                assert headers[b"content-length"] == b"4"
                assert headers[b"etag"] == b'"fixture"'
            elif message["body"]:
                body.extend(message["body"])
                first_chunk_sent.set()
                if abort:
                    raise OSError("client disconnected")

        scope = {
            "type": "http",
            "asgi": {"spec_version": "2.4"},
            "http_version": "1.1",
            "method": "GET",
            "path": "/api/jobs/job/artifacts/download",
            "query_string": urlencode({"path": "file.txt"}).encode(),
            "headers": [(b"range", b"bytes=1-4"), (b"if-range", b'"fixture"')],
        }
        if abort:
            with pytest.raises(ClientDisconnect):
                await asyncio.wait_for(app(scope, receive, send), timeout=4)
            await asyncio.wait_for(upstream_closing.wait(), timeout=4)
            assert body == b"bc"
        else:
            await asyncio.wait_for(app(scope, receive, send), timeout=4)
            assert body == b"bcde"
