"""Standalone Streamable HTTP client. No application, device, gateway or provider credentials."""
import argparse
import getpass
import json
import re
import ssl
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx


class Site:
    """Bind the endpoint and client credential together. No cookies, redirects or retries."""

    def __init__(self, origin, token, *, transport=None):
        url = urlsplit(origin)
        if (url.scheme != "https" or not url.hostname or origin != "https://" + url.netloc
                or any(ord(ch) <= 32 or ch in "\\@?#" for ch in origin) or url.username is not None
                or not re.fullmatch(r"tc1\.[A-Za-z0-9_-]{43}", token)):
            raise ValueError("Use a trusted HTTPS origin and an application token")
        self.origin, self._token, self._transport = origin, token, transport
        self._version = "2025-06-18"

    def space(self, service):
        from tcode_artifacts import ArtifactIO
        return ArtifactIO.site_space(self.origin, service_id=service, token=self._token, transport=self._transport)

    def rpc(self, method, params, *, notification=False):
        payload = dict(jsonrpc="2.0", method=method, params=params)
        if not notification:
            payload["id"] = uuid4().hex
        headers = {"Authorization": "Bearer " + self._token, "MCP-Protocol-Version": self._version,
                   "Accept": "application/json, text/event-stream"}
        with httpx.Client(transport=self._transport, timeout=30, follow_redirects=False, trust_env=False) as client:
            response = client.post(self.origin + "/api/v1/mcp", headers=headers, json=payload)
            response.raise_for_status()
            if notification and response.status_code == 202:
                return
            result = response.json()
            if result.get("id") != payload.get("id") or "result" not in result or result.get("jsonrpc") != "2.0":
                raise ValueError("Unexpected MCP response")
            return result["result"]

    def initialize(self):
        reply = self.rpc("initialize", dict(protocolVersion=self._version, capabilities={},
                                             clientInfo={"name": "independent-example", "version": "1"}))
        if reply.get("protocolVersion") != self._version:
            raise ValueError("Unsupported protocol version")
        self.rpc("notifications/initialized", {}, notification=True)
        return self.rpc("tools/list", {})["tools"]

    def call(self, name, **arguments):
        reply = self.rpc("tools/call", dict(name=name, arguments=arguments))
        data = reply["structuredContent"]
        if reply["isError"]:
            raise RuntimeError(data.get("reason_code"), data.get("next_action"))
        return data


def main():
    parser = argparse.ArgumentParser(description="Use a dedicated third-party grant on one HTTPS site")
    parser.add_argument("origin")
    parser.add_argument("--ca-file", type=Path, help="Use this verified PEM CA bundle for this site")
    commands = parser.add_subparsers(dest="op", required=True)
    commands.add_parser("targets")
    commands.add_parser("lookup").add_argument("request_id")
    commands.add_parser("job").add_argument("execution_id")
    commands.add_parser("submit").add_argument("approved_request", type=Path)
    args = parser.parse_args()
    transport = None
    if args.ca_file is not None:
        # A private site can use a dedicated trust root. Keep hostname checks,
        # including for subsequent requests made by the optional file client.
        context = ssl.create_default_context(cafile=str(args.ca_file))
        transport = httpx.HTTPTransport(verify=context, trust_env=False)
    site = Site(args.origin, getpass.getpass("Application token: "), transport=transport)
    site.initialize()
    if args.op == "targets":
        data = site.call("describe_targets")
    elif args.op == "lookup":
        data = site.call("lookup_submission", request_id=args.request_id)
    elif args.op == "job":
        data = site.call("get_job", execution_id=args.execution_id)
    else:
        item = json.loads(args.approved_request.read_text(encoding="utf-8"))
        print("Keep this request ID for lookup:", item["request_id"], flush=True)
        data = site.call("submit_job", **item)
    print(json.dumps(data, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
