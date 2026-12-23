"""Optional exchange for a registered execution service. No user credential on the worker."""

import hmac
import ssl
import time

import httpx

from .space import Problem, require


def proof(key, execution, gateway, stamp, lookup=False):
    """The worker proves possession of the registered service key for only one job."""
    message = f"tcode-file-task-v1\n{execution}\n{gateway}\n{stamp}".encode()
    if lookup:
        message += b"\nlookup"
    return "renew." + hmac.digest(key.encode(), message, "sha256").hex()


def obtain(base, key, execution, gateway, *, transport=None, lookup=False):
    """Fetch only a short worker ticket or this job's already sealed reference."""
    stamp = int(time.time())
    body = dict(execution=execution, gateway=gateway, stamp=stamp)
    if lookup:
        body["lookup"] = True
    headers = {"X-Artifact-Token": proof(key, **body)}
    with httpx.Client(transport=transport, timeout=10, follow_redirects=False, trust_env=False) as client:
        response = client.post(base.rstrip("/") + "/api/v1/space/renew", json=body, headers=headers)
        if response.status_code != 200:
            raise Problem(response.status_code, "grant_unavailable")
        reply = response.json()
    require(
        isinstance(reply, dict)
        and reply.get("execution") == execution
        and (reply.get("state") == "published" or not lookup and str(reply.get("credential")).startswith("work.")),
        502,
        "wrong_grant",
    )
    return reply


class StationTasks:
    """Administrator-pinned file service for one gateway. No routing input from tools."""

    def __init__(self, base, key, target, service, *, exchange=None, transport=None, ca_pem=None):
        from urllib.parse import urlsplit
        from .client import _identifier
        url = urlsplit(base)
        require(url.hostname and not (url.username or url.password or url.query or url.fragment)
                and (url.scheme == 'https' or url.scheme == 'http' and url.hostname in ('127.0.0.1', '::1'))
                and url.path in ('', '/') and key, 403, 'invalid_station')
        require(not exchange or exchange.service == service, 403, 'wrong_service')
        self.base, self._key = base.rstrip('/'), key
        self.service, self.target = _identifier(service), _identifier(target)
        self.exchange, self.transport = exchange, transport
        self._tls = None
        if ca_pem is not None:
            require(url.scheme == 'https' and transport is None and isinstance(ca_pem, str)
                    and len(ca_pem) <= 32768 and ca_pem.strip().startswith('-----BEGIN CERTIFICATE-----')
                    and ca_pem.strip().endswith('-----END CERTIFICATE-----') and 'PRIVATE KEY' not in ca_pem,
                    403, 'invalid_station_ca')
            try:
                self._tls = ssl.create_default_context(cadata=ca_pem)
            except (ValueError, ssl.SSLError):
                raise Problem(403, 'invalid_station_ca') from None
            require(self._tls.cert_store_stats()['x509_ca'] > 0, 403, 'invalid_station_ca')

    def _transport(self):
        # The ticket client closes its transport. Each subsequent ticket and
        # file lease gets its own connection pool with the same private CA.
        if self._tls is None:
            return self.transport
        return httpx.HTTPTransport(verify=self._tls, trust_env=False)

    def ticket(self, execution, gateway, request, *, expected=None, lookup=False):
        from .space import digest
        reply = obtain(self.base, self._key, execution, gateway, transport=self._transport(), lookup=lookup)
        item = reply.get('assignment')
        require(isinstance(item, dict) and item.get('target') == self.target
                and item.get('service') == self.service and item.get('gateway') == gateway
                and item.get('request') == request and item.get('attempt') == 1, 403, 'wrong_assignment')
        digest(item['scope'])
        if expected is not None:
            # A verified remote start may set a previously unknown run deadline.
            previous = dict(expected)
            if previous['run_origin'] == 'started' and previous['run_deadline_ms'] is None:
                previous['run_deadline_ms'] = item['run_deadline_ms']
            require(previous == item, 409, 'assignment_changed')
        return reply

    def lease(self, execution, gateway, assignment):
        from .client import ArtifactIO
        reply = self.ticket(execution, gateway, assignment['request'], expected=assignment)
        if reply['state'] == 'published':
            ref = reply['ref']
            require(ref.get('service_id') == self.service and ref.get('space_id') == assignment['scope'],
                    409, 'wrong_assignment')
            return ref, None
        io = ArtifactIO(self.base, token=reply['credential'], service_id=self.service,
                        services={}, timeout=20, transport=self._transport())
        files = io.space(exchange=self.exchange)
        if files.scope != assignment['scope']:
            files.close()
            raise Problem(409, 'wrong_assignment')
        def renew():
            return self.ticket(execution, gateway, assignment['request'], expected=reply['assignment'])

        try:
            return None, files._renew_before(reply, renew)
        except BaseException:
            files.close()
            raise
