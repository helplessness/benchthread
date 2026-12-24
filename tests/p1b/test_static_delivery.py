from fastapi import FastAPI
from fastapi.testclient import TestClient

from tcode_agent.server._shared import ImmutableStaticFiles


def test_large_hashed_assets_on_slow_connections(tmp_path):
    source = b"export const test = 35;\n" * 10000
    (tmp_path / "settings-A.js").write_bytes(source)
    app = FastAPI()
    app.mount("/", ImmutableStaticFiles(directory=tmp_path))
    with TestClient(app) as client:
        raw = client.get("/settings-A.js", headers={"Accept-Encoding": "br, gzip;q=0"})
        assert "content-encoding" not in raw.headers and raw.content == source
        zipped = client.get("/settings-A.js", headers={"Accept-Encoding": "gzip, deflate"})
        assert zipped.content == source and zipped.headers["content-encoding"] == "gzip"
        assert "immutable" in zipped.headers["cache-control"]
        assert "Accept-Encoding" in zipped.headers["vary"]
        cached = client.get("/settings-A.js", headers={"If-None-Match": zipped.headers["etag"]})
        assert cached.status_code == 304 and not cached.content
        resume = client.get("/settings-A.js", headers={"Range": "bytes=123-4567", "Accept-Encoding": "gzip"})
        assert resume.status_code == 206 and "content-encoding" not in resume.headers
        assert resume.content == source[123:4568]
        assert client.get("/other.js").status_code == 404
