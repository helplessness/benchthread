"""Serve installed tools by declaration. No TCode installation or station-specific plugin."""
from __future__ import annotations

import argparse
from importlib import import_module
import json
import os
from pathlib import Path
import re
import stat

from fastmcp import FastMCP
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
from fastmcp.server.dependencies import get_access_token, get_http_headers

from . import _job_store as store
from .compute_worker import Worker
from .exchange import Exchange
from .personal import PersonalTasks
from .personal_tokens import current_owner
from .space import fingerprint, require
from .station import StationTasks


def remote_jobs(worker, auth=None):
    """The two authenticated surfaces share one manifest and execution owner."""
    manifest = worker.manifest
    server = FastMCP(manifest["server"], auth=auth)

    def identity():
        if auth:
            route = get_access_token().client_id
            require(route in worker.stations, 403)
            return route, ""
        return "", current_owner()

    if not auth:
        @server.resource("tcode://async-target/authorization", mime_type="application/json")
        def account_access() -> dict:
            return {"authorized": worker.personal.tokens.can_submit()}

    @server.resource("tcode://async-target/v1", mime_type="application/json")
    def capabilities() -> dict:
        return manifest if auth else {**manifest, "computeCredential": "account"}

    @server.tool
    def submit_job(request_id: str, tool: str, arguments: dict) -> dict:
        route, owner = identity()
        if not route:
            require(worker.personal.tokens.can_submit(), 403, "not_authorized")
        headers = get_http_headers() if route else {}
        execution = headers.get("x-tcode-output", "")
        if route:
            # Discovery and the write may hit different builds. Do not mint
            # the receipt or take a lease if the approved method changed.
            require(tool in worker.versions and
                    headers.get("x-tcode-execution-revision") == worker.versions[tool],
                    409, "execution_revision_changed")
        return worker.submit(route, owner, request_id, tool, arguments, execution,
                             revision=headers.get("x-tcode-execution-revision"))

    @server.tool
    def get_job_status(job_id: str) -> dict:
        return store.record(worker.directory(*identity()), job_id)[0]

    @server.tool
    def lookup_job(request_id: str) -> dict:
        scope = identity()
        key = worker.identifier(*scope, request_id)
        return dict(store.record(worker.directory(*scope), key)[0], request_id=request_id)

    @server.tool
    def cancel_job(job_id: str) -> dict:
        return worker.cancel(*identity(), job_id)

    @server.tool
    def get_job_result(job_id: str) -> dict:
        info, output = store.record(worker.directory(*identity()), job_id)
        require(info["status"] == "completed" and output, 409, "not_completed")
        return json.loads(output)

    return server


def _routes(config):
    issuers, tokens = {}, {}
    for spec in config.get("stations", []):
        secret = spec["token"]
        if not re.fullmatch(r"station\.[a-zA-Z0-9_-]{32,128}", secret) or secret in tokens:
            raise ValueError("invalid or repeated station credential")
        service = spec.get("service")
        origin = spec.get("origin", "").rstrip("/")
        route = fingerprint(config["name"], spec["id"], origin, service)
        if not spec["id"] or route in issuers:
            raise ValueError("expected a unique station identity")
        issuer = None
        if service or origin:
            exchange = None
            if "exchange" in spec:
                settings = spec["exchange"]
                exchange = Exchange(service, settings["storage"], Path(settings["root"]))
            ca = Path(spec["ca"]).read_text() if spec.get("ca") else None
            issuer = StationTasks(origin, secret, config["name"], service, ca_pem=ca, exchange=exchange)
        issuers[route] = issuer
        tokens[secret] = {"client_id": route, "scopes": []}
    return issuers, StaticTokenVerifier(tokens=tokens) if tokens else None


def run(package, config):
    """Only the deployment operator supplies the installed package and this private config."""
    host, port = config.get("host", "127.0.0.1"), config["port"]
    cert, key = config.get("cert"), config.get("key")
    if (bool(cert) != bool(key) or not 1024 <= port <= 65535
            or host not in {"127.0.0.1", "::1"} and not cert):
        raise ValueError("non-loopback workers require TLS")
    issuers, auth = _routes(config)
    personal_id = config.get("personal_service")
    name = config["name"]
    tls = {"ssl_certfile": cert, "ssl_keyfile": key} if cert else {}
    options = dict(transport="streamable-http", host=host, port=port, stateless_http=True,
                   uvicorn_config=tls, show_banner=False)
    if config["mode"] == "direct":
        if not auth or personal_id or not package.DIRECT:
            raise ValueError("direct endpoint requires an authorized upstream")
        server = FastMCP(name, auth=auth)
        for fn in package.DIRECT:
            server.tool(fn, meta={"tcode/direct": {"version": 1, "server": name, "output": "json"}})
        server.run(**options)
        return
    if config["mode"] != "async" or not (auth or personal_id):
        raise ValueError("expected an authorized execution endpoint")
    root = Path(config["root"])
    if not root.is_absolute():
        raise ValueError("expected an absolute private execution root")
    personal = PersonalTasks(root / "personal", personal_id) if personal_id else None
    worker = Worker(root / "jobs", name, package.TOOLS, config["revision"], stations=issuers, personal=personal)
    station = remote_jobs(worker, auth) if auth else None
    with worker.running():
        if personal:
            from .server import run_personal_mcp
            run_personal_mcp(remote_jobs(worker), data_dir=root / "personal", service_id=personal_id,
                             host=host, port=port, files=True, embedded=personal, station=station,
                             tls_cert=cert, tls_key=key)
        else:
            station.run(**options)


def load_config(path):
    """Read the operator's file once, before importing any workload package."""
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 1024 * 1024
            or os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077)):
        raise ValueError("expected a private deployment configuration")
    with path.open("rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError("configuration changed during startup")
        return json.load(stream)


def run_installed(config, *, name, package):
    """Dispatch an explicitly installed package. Never resolve modules from an RPC."""
    if (not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", name)
            or name != config.get("name") or not isinstance(package, str)
            or not re.fullmatch(r"[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)*", package, re.ASCII)):
        raise ValueError("expected the configured service and an installed module")
    if config.get("module", package) != package:
        raise ValueError("configured module does not match")
    if config.get("mode") not in {"direct", "async"}:
        raise ValueError("unsupported execution mode")
    run(import_module(package), config)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", help="trusted, installed module with TOOLS or DIRECT")
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    config = load_config(args.config)
    run_installed(config, name=config.get("name"), package=args.package)


if __name__ == "__main__":
    main()
