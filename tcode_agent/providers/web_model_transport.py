"""Restrict outbound requests originating from the browser model manager."""

import ipaddress
import os
import re
from urllib.parse import urlsplit

import httpx

from .site_transport import resolve_addresses, private_ca, private_destination, public_address


def loopback_host(host: str) -> bool:
    return host.lower() in {"localhost", "127.0.0.1", "::1"}


def local_web_binding() -> bool:
    return os.environ.get("TCODE_WEB_MODEL_LOOPBACK") == "1"


def allow_local_models() -> bool:
    from ..server.auth import auth_required
    return local_web_binding() and not auth_required()


def validate_base_url(value: str, *, allow_loopback: bool) -> str:
    value = value.strip().rstrip("/")
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        port = parts.port
        if (len(value) > 1024 or not host or re.search(r"[\s\\%?#\x00-\x1f\x7f]", value)
                or parts.username is not None or parts.password is not None
                or (port is not None and port == 0)):
            raise ValueError()
        if loopback_host(host):
            if not allow_loopback or parts.scheme not in {"https", "http"}:
                raise ValueError()
        elif parts.scheme != "https":
            raise ValueError()
        else:
            try:
                address = ipaddress.ip_address(host)
            except ValueError:
                if (re.fullmatch(r"[0-9.]+", host) or "." not in host.rstrip(".")
                        or host.rstrip(".").endswith((".local", ".internal", ".localhost"))):
                    raise ValueError() from None
            else:
                if not public_address(address) and not private_destination("MODEL", value):
                    raise ValueError()
    except ValueError:
        raise ValueError("请填写 HTTPS 模型地址，内网地址须由部署者授权。本机模式也可用回环 HTTP 地址。") from None
    return value


# Some deployment networks resolve public names to a virtual address for
# transparent proxying. Never infer this policy from a DNS answer alone.
_TUNNEL_NET = ipaddress.ip_network("198.18.0.0/15")


class _Pinning:
    # Keep transport and request objects in the HTTP library used by the SDK.
    _http = httpx

    def __init__(self, *, allow_loopback: bool, probe: bool, trusted_config: bool,
                 tunnel_endpoint: str | None = None):
        super().__init__(trust_env=False)
        self._private = None
        self.allow_loopback = allow_loopback
        self.probe = probe
        self.trusted_config = trusted_config
        self.tunnel_endpoint = self._http.URL(tunnel_endpoint) if tunnel_endpoint else None

    async def aclose(self):
        if self._private is not None:
            await self._private.aclose()
        await super().aclose()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        outbound = request if self.trusted_config else await self._pin(request)
        if not self.trusted_config and private_destination("MODEL", str(request.url)):
            if self._private is None:
                http = getattr(self, "_http", httpx)
                self._private = http.AsyncHTTPTransport(verify=private_ca("MODEL"), trust_env=False)
            response = await self._private.handle_async_request(outbound)
        else:
            response = await super().handle_async_request(outbound)
        if self.probe:
            body = bytearray()
            try:
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > 512 * 1024:
                        raise self._http.ReadError("测试响应超过大小限制", request=request)
                    body.extend(chunk)
            finally:
                await response.aclose()
            headers = {k: v for k, v in response.headers.items() if k not in {"content-encoding", "content-length"}}
            return self._http.Response(response.status_code, headers=headers, content=bytes(body), request=request)
        return response

    async def _pin(self, request: httpx.Request) -> httpx.Request:
        host = request.url.host
        try:
            validate_base_url(str(request.url.copy_with(query=None, fragment=None)), allow_loopback=self.allow_loopback)
            local = loopback_host(host)
            port = request.url.port or (443 if request.url.scheme == "https" else 80)
            addresses = await resolve_addresses(host, port)
            private = private_destination("MODEL", str(request.url))
            # Only the exact, deployment-pinned HTTPS endpoint can use the
            # virtual network. Still vet every answer, pin the IP and check TLS.
            tunnel = request.url == self.tunnel_endpoint and request.url.scheme == "https" and port == 443

            def allowed(ip):
                if local:
                    return ip.is_loopback
                if private:
                    return ip == ipaddress.ip_address(host)
                return public_address(ip) or (tunnel and ip in _TUNNEL_NET)

            if not addresses or not all(map(allowed, addresses)):
                raise ValueError()
        except (OSError, ValueError, TimeoutError):
            raise self._http.ConnectError("模型地址解析失败或指向未允许的网络", request=request) from None
        # Connect to the vetted address, without a second DNS lookup, but keep
        # the configured HTTP Host and TLS certificate/SNI name. Use a separate
        # pool per origin so different hostnames on one CDN IP cannot share TLS.
        headers = self._http.Headers(request.headers)
        headers["host"] = request.url.netloc.decode("ascii")
        address = next((ip for ip in addresses if ip.version == 4), addresses[0])
        return self._http.Request(
            request.method, request.url.copy_with(host=str(address)),
            headers=headers,
            stream=request.stream, extensions={**request.extensions, "sni_hostname": host},
        )


class _PinnedTransport(_Pinning, httpx.AsyncHTTPTransport):
    pass


def anthropic_client(*, guard=False, metered=False):
    """Use installed SDK transport types without bypassing managed endpoint checks."""
    import anthropic
    client = getattr(anthropic, "DefaultAsyncHttpxClient", httpx.AsyncClient)
    options = dict(trust_env=False, follow_redirects=False)
    if guard:
        transport = _PinnedTransport
        if not issubclass(client, httpx.AsyncClient):
            import httpx2
            if not issubclass(client, httpx2.AsyncClient):
                raise TypeError("不支持的模型传输组件")

            class _AnthropicTransport(_Pinning, httpx2.AsyncHTTPTransport):
                _http = httpx2
            transport = _AnthropicTransport
        options["transport"] = transport(allow_loopback=allow_local_models(), probe=False, trusted_config=False)
    if metered:
        options["event_hooks"] = {"request": [_only_model_headers]}
    return client(**options)


async def _only_model_headers(request):
    # Some SDK versions merge process-wide custom headers into request
    # defaults even with explicit credentials. Never forward them to a
    # background research endpoint.
    for key in list(request.headers):
        if key.lower() not in {"host", "content-type", "content-length", "accept", "accept-encoding",
                              "x-api-key", "anthropic-version", "user-agent", "connection"}:
            del request.headers[key]


def guarded_client(*, allow_loopback: bool, probe: bool = False, trusted_config: bool = False,
                   tunnel_endpoint: str | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=_PinnedTransport(allow_loopback=allow_loopback, probe=probe, trusted_config=trusted_config,
                                   tunnel_endpoint=tunnel_endpoint),
        trust_env=False, follow_redirects=False,
    )
