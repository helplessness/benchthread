"""File transport fixtures shared by standalone and managed station checks.

Keep these independent of the optional end-to-end test modules.
"""
from contextlib import contextmanager
import time
from uuid import uuid4

from test_compute import config, select, set_target
from tcode_agent.server.compute import storage


@contextmanager
def file_relay():
    """No interactive traffic. Bridge only the worker's HTTP requests into the ASGI app."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from types import SimpleNamespace

    channel = SimpleNamespace(secret=uuid4().hex, client=None, traffic=[], keys=[])

    class Worker(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            assert self.path.startswith("/api/v1/space/") and self.headers.get(
                "x-artifact-token", ""
            ).startswith(("work.", "renew."))
            assert not any(k in self.headers for k in ("cookie", "authorization", "x-tcode-csrf"))
            headers = {
                k: v
                for k, v in self.headers.items()
                if k.lower() in ("content-type", "x-artifact-token", "x-artifact-part", "accept-encoding")
            }
            body = self.rfile.read(int(self.headers["content-length"]))
            if not channel.client:
                self.send_error(503)
                return
            reply = channel.client.post(self.path, content=body, headers=headers)
            op = self.path.rsplit("/", 1)[-1]
            if op == "renew" and reply.status_code == 200 and "credential" in reply.json():
                channel.keys.append(reply.json()["credential"])
            channel.traffic.append((op, reply.status_code, len(body), time.time_ns() // 1_000_000))
            self.send_response(reply.status_code)
            self.send_header("content-type", reply.headers.get("content-type", "application/octet-stream"))
            self.send_header("content-length", str(len(reply.content)))
            self.end_headers()
            self.wfile.write(reply.content)

    with ThreadingHTTPServer(("127.0.0.1", 0), Worker) as server:
        channel.url = "http://127.0.0.1:" + str(server.server_port)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield channel
        finally:
            server.shutdown()
            thread.join()


def published(s, key):
    return select(
        s.root / storage.STATION,
        "SELECT execution_id,updated_ms FROM dispatch_attempt WHERE execution_id=? AND publication_state='published'",
        key,
    )


def file_config(home, relay, bound):
    settings = config(home, bound, files=True)
    set_target(home, token_env="TCODE_COMPUTE_DEMO")
    return {**settings, "TCODE_COMPUTE_DEMO": relay.secret, "TCODE_SITE_FILES": "lab"}
