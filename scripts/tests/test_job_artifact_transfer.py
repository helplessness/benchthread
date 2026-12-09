import asyncio
import gzip
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import httpx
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
async def test_legacy_remote_preview_falls_back_to_only_the_file_prefix(monkeypatch):
    data = "hello你好\r\n".encode()
    monkeypatch.setattr(managed_files, "TEXT_PREVIEW_BYTES", 6)
    monkeypatch.setattr(job_artifacts_api, "_ARTIFACT_JSON_BYTES", 128)
    binary_requests = []

    async def get_content(request):
        assert request.headers["Accept-Encoding"] == "identity"
        if request.query["path"] == "small.txt":
            return web.json_response({"content": "small", "size": 5})
        if request.query["path"] == "medium.txt":
            return web.json_response({"content": data.decode(), "size": len(data)})
        if request.query["path"] == "encoded.txt":
            return web.Response(
                body=gzip.compress(b'{"content":"ignore compressed JSON"}'),
                headers={"Content-Encoding": "gzip", "Content-Type": "application/json"},
            )
        return web.json_response({"content": "x" * 300})

    async def download(request):
        binary_requests.append(request.headers["Range"])
        return web.Response(
            status=206, body=data[:7], headers={"Content-Range": f"bytes 0-6/{len(data)}"}
        )

    remote = web.Application()
    remote.router.add_get("/api/jobs/job/artifacts/content", get_content)
    remote.router.add_get("/api/jobs/job/artifacts/download", download)
    async with TestServer(remote) as relay:
        app = artifact_app(monkeypatch, "/outputs", str(relay.make_url("/")))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app") as client:
            endpoint = "/api/jobs/job/artifacts/content"
            assert (await client.get(endpoint, params={"path": "small.txt"})).json()["content"] == "small"
            for name in ("medium.txt", "large.txt", "encoded.txt"):
                response = await client.get(endpoint, params={"path": name})
                assert response.status_code == 200, response.text
                assert response.json()["content"] == "hello"
                assert response.json()["truncated"] is True
                assert response.json()["size"] == len(data)
    assert binary_requests == ["bytes=0-6", "bytes=0-6"]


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


@pytest.mark.anyio
@pytest.mark.parametrize("disconnect", [False, True])
async def test_job_preview_streams_before_upstream_finishes(monkeypatch, disconnect):
    first_body_received = asyncio.Event()
    upstream_closed = asyncio.Event()

    async def preview(request):
        assert request.headers["Accept-Encoding"] == "identity"
        response = web.StreamResponse(headers={"Content-Type": "text/html"})
        await response.prepare(request)
        await response.write(b"<html>")
        try:
            if disconnect:
                await asyncio.Future()
            else:
                await asyncio.wait_for(first_body_received.wait(), timeout=3)
                await response.write(b"</html>")
        except asyncio.CancelledError:
            upstream_closed.set()
            raise
        return response

    upstream = web.Application()
    upstream.router.add_get("/", preview)
    async with TestServer(upstream) as server:
        port = server.port
        app = artifact_app(monkeypatch, "/outputs", preview_port=port)
        ticket = job_artifacts_api._sign_preview_ticket("job", port, int(time.time()) + 30)
        body = bytearray()

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(message):
            if message["type"] == "http.response.start":
                assert message["status"] == 200
                headers = dict(message["headers"])
                assert headers[b"content-type"] == b"text/html"
            elif message["body"]:
                body.extend(message["body"])
                first_body_received.set()
                if disconnect:
                    raise OSError("client disconnected")

        scope = {
            "type": "http",
            "asgi": {"spec_version": "2.4"},
            "http_version": "1.1",
            "method": "GET",
            "path": f"/api/job-preview/job/{port}",
            "query_string": b"",
            "headers": [(b"cookie", f"tcode_job_preview_ticket={ticket}".encode("ascii"))],
        }
        if disconnect:
            with pytest.raises(ClientDisconnect):
                await asyncio.wait_for(app(scope, receive, send), timeout=4)
            await asyncio.wait_for(upstream_closed.wait(), timeout=4)
            assert body == b"<html>"
        else:
            await asyncio.wait_for(app(scope, receive, send), timeout=4)
            assert body == b"<html></html>"


@pytest.mark.anyio
async def test_job_preview_preserves_ticket_redirect_and_negotiated_encoding(monkeypatch):
    encoded = gzip.compress(b"<p>fixture</p>")
    visited = []

    async def preview(request):
        assert "Cookie" not in request.headers
        assert "ticket" not in request.query
        assert request.headers["Accept-Encoding"] == "gzip"
        visited.append(request.path)
        if request.path == "/index":
            assert request.query.getall("q") == ["one", "two"]
            return web.Response(
                status=302,
                headers={"Location": f"http://127.0.0.1:{request.url.port}/page", "Set-Cookie": "upstream=ignored"},
            )
        return web.Response(body=encoded, headers={"Content-Encoding": "gzip", "Content-Type": "text/html"})

    upstream = web.Application()
    upstream.router.add_get("/{path}", preview)
    async with TestServer(upstream) as server:
        app = artifact_app(monkeypatch, "/outputs", preview_port=server.port)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app") as client:
            issue = "/api/jobs/job/preview-ticket"
            assert (await client.post(issue, json={"port": server.port}, headers={"x-test-owner": "other"})).status_code == 404
            ticket_response = await client.post(issue, json={"port": server.port})
            assert ticket_response.status_code == 200
            ticket = ticket_response.json()["ticket"]
            prefix = f"/api/job-preview/job/{server.port}"
            assert (await client.get(f"{prefix}/index")).status_code == 401
            assert (await client.get(f"/api/job-preview/job/{server.port + 1}/index")).status_code == 403
            exchange = await client.get(f"{prefix}/index", params={"ticket": ticket, "q": ["one", "two"]})
            assert exchange.status_code == 307
            assert exchange.headers["Location"] == f"{prefix}/index?q=one&q=two"
            assert f"Path={prefix}" in exchange.headers["Set-Cookie"]
            assert "HttpOnly" in exchange.headers["Set-Cookie"]
            assert visited == []

            redirect = await client.get(exchange.headers["Location"], headers={"Accept-Encoding": "gzip"})
            assert redirect.status_code == 302
            assert redirect.headers["Location"] == f"{prefix}/page"
            assert "upstream=ignored" not in redirect.headers["Set-Cookie"]
            page = await client.get(redirect.headers["Location"], headers={"Accept-Encoding": "gzip"})
            assert page.status_code == 200
            assert page.headers["Content-Encoding"] == "gzip"
            assert int(page.headers["Content-Length"]) == len(encoded)
            assert page.content == b"<p>fixture</p>"
    assert visited == ["/index", "/page"]


@pytest.mark.anyio
async def test_remote_artifact_listing_rejects_unbounded_metadata(monkeypatch):
    limit = 128
    monkeypatch.setattr(job_artifacts_api, "_ARTIFACT_JSON_BYTES", limit)
    upstream_closed = asyncio.Event()

    async def listing(request):
        assert request.headers["Accept-Encoding"] == "identity"
        mode = request.query.get("path")
        if mode == "length":
            return web.json_response({"items": ["x" * limit]})
        if mode == "encoded":
            return web.Response(body=gzip.compress(b'{"items":[]}'), headers={"Content-Encoding": "gzip"})
        if mode == "chunked":
            response = web.StreamResponse()
            await response.prepare(request)
            await response.write(b"x" * (limit + 1))
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                upstream_closed.set()
                raise
        return web.json_response({"items": [{"name": "fixture.txt"}]})

    upstream = web.Application()
    upstream.router.add_get("/api/jobs/job/artifacts", listing)
    async with TestServer(upstream) as server:
        app = artifact_app(monkeypatch, "/outputs", str(server.make_url("/")))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app") as client:
            endpoint = "/api/jobs/job/artifacts"
            response = await client.get(endpoint)
            assert response.json()["items"] == [{"name": "fixture.txt"}]
            size_error = "Remote artifact listing exceeds the response size limit"
            for mode, detail in (
                ("length", size_error), ("chunked", size_error),
                ("encoded", "Unexpected encoding in remote artifact listing"),
            ):
                response = await asyncio.wait_for(client.get(endpoint, params={"path": mode}), timeout=4)
                assert response.status_code == 502
                assert response.json()["detail"] == detail
            await asyncio.wait_for(upstream_closed.wait(), timeout=4)
