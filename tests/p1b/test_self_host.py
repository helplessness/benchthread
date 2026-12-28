"""Private Web startup and automatic TLS renewal. No OS trust-store access."""
from datetime import datetime, timedelta, timezone
import os
import ssl
from types import SimpleNamespace

from cryptography import x509
import pytest

from tcode_agent.maintenance.guard import Control
from tcode_agent.maintenance.paths import Blocked
from tcode_agent.server import self_host


IP = "192.168.33.15"


def options(tmp_path, host=IP, **kwargs):
    return SimpleNamespace(**dict(dict(host=host, port=8080, workdir=tmp_path / "site",
                                       local=False, reload=False, maintenance_read_only=False), **kwargs))


@pytest.mark.parametrize("host", ["localhost", "0.0.0.0", "127.0.0.1", "203.0.113.5", "::"])
def test_explicit_private_interface_only(sites, tmp_path, host):
    with pytest.raises(Blocked, match="self_host_requires_private_ipv4"):
        self_host.configure(options(tmp_path, host))
    assert not os.environ.get("TCODE_SITE_ORIGIN")
    assert not (tmp_path / "site").exists()


def test_first_site_uses_its_own_identity_and_files(sites, tmp_path):
    args = options(tmp_path)
    self_host.configure(args)
    assert os.environ["TCODE_SITE_ORIGIN"] == f"https://{IP}:8080"
    assert os.environ["TCODE_CONFIG_ROOT"] == args.workdir
    assert os.environ["TCODE_SITE_FILES"] and os.environ["TCODE_AUTH_REQUIRED"] == "1"
    assert os.environ["TCODE_COMPUTER_USE_ENABLED"] == "0"
    with pytest.raises(Blocked, match="self_host_origin_conflict"):
        self_host.configure(options(tmp_path, port=8081))


@pytest.mark.parametrize("entry", ["web", "script"])
def test_site_maintenance_reserves_the_same_paths_as_web(sites, tmp_path, monkeypatch, entry):
    from tcode_agent.maintenance.__main__ import _configure
    from tcode_agent.maintenance.paths import reservation, targets

    root = tmp_path / "site"
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".tcode-local").mkdir()
    monkeypatch.setenv("TCODE_SITE_ORIGIN", f"https://{IP}:8080")
    monkeypatch.setenv("TCODE_ENV_FILE", os.devnull)
    monkeypatch.delenv("TCODE_CONFIG_ROOT", raising=False)
    monkeypatch.delenv("TCODE_MCP_CONFIG", raising=False)
    _configure(entry, root)
    assert os.environ["TCODE_CONFIG_ROOT"] == str(root)
    assert os.environ["TCODE_MCP_CONFIG"] == str(root / "mcp.json")
    expected = reservation(targets(root))["locations"]

    # Explicit deployment overrides remain authoritative. They must still
    # trigger the guard if the configuration differs from the enrolled one.
    custom = tmp_path / "custom"
    monkeypatch.setenv("TCODE_CONFIG_ROOT", str(custom))
    monkeypatch.setenv("TCODE_MCP_CONFIG", str(custom / "provided.json"))
    _configure(entry, root)
    assert os.environ["TCODE_CONFIG_ROOT"] == str(custom)
    assert os.environ["TCODE_MCP_CONFIG"] == str(custom / "provided.json")
    assert reservation(targets(root))["locations"] != expected


def test_file_service_on_handoff_respects_explicit_configuration(sites, tmp_path, monkeypatch):
    from tcode_agent.maintenance.relocate import _embedded_service_id

    self_host.configure(options(tmp_path))
    original = os.environ.pop("TCODE_SITE_FILES")
    sealed = tmp_path / "sealed"
    assert not _embedded_service_id(sealed)
    cert = sealed / "data/.tcode/site-tls/ca.pem"
    cert.parent.mkdir(parents=True)
    cert.touch()
    assert _embedded_service_id(sealed) == original
    monkeypatch.setenv("TCODE_SITE_PROXY", "127.0.0.1")
    assert not _embedded_service_id(sealed)
    monkeypatch.delenv("TCODE_SITE_PROXY")
    monkeypatch.setenv("TCODE_SITE_FILES", "")
    assert not _embedded_service_id(sealed)
    monkeypatch.setenv("TCODE_SITE_FILES", "operator-setting")
    assert _embedded_service_id(sealed) == "operator-setting"


def handshake(context, ca, host):
    """Use verified IP TLS without network, SNI or an installed CA."""
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client_ctx.load_verify_locations(cafile=str(ca))
    outgoing, incoming = ssl.MemoryBIO(), ssl.MemoryBIO()
    client = client_ctx.wrap_bio(incoming, outgoing, server_hostname=host)
    server = context.wrap_bio(outgoing, incoming, server_side=True)
    for _ in range(12):
        for peer in (client, server):
            try:
                peer.do_handshake()
            except ssl.SSLWantReadError:
                pass
        if client.version() and server.version():
            return x509.load_der_x509_certificate(client.getpeercert(True))
    pytest.fail("TLS handshake did not finish")


def test_renewal_on_ip_handshake_and_restart_preserves_identity(sites, tmp_path, monkeypatch):
    args = options(tmp_path)
    self_host.configure(args)
    class Earlier(datetime):
        @classmethod
        def now(cls, tz=timezone.utc):
            return datetime.now(tz) - timedelta(days=338)

    with Control(args.workdir).hold(create=True) as control:
        with monkeypatch.context() as clock:
            clock.setattr(self_host, "datetime", Earlier)
            tls = self_host.SiteTLS.prepare(control, IP)
        before = x509.load_pem_x509_certificate(tls.cert.read_bytes())
        assert tls.renew_at < datetime.now(timezone.utc)
        key = tls.key.read_bytes()
        identity = control.scope["site_tls"]
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(tls.cert, tls.key)
        context.sni_callback = tls.on_handshake
        after = handshake(context, tls.ca, IP)
        assert after.serial_number != before.serial_number
        assert after.not_valid_after_utc > before.not_valid_after_utc
        assert handshake(context, tls.ca, IP) == after
        assert tls.fingerprint == identity and tls.key.read_bytes() == key
        with pytest.raises(ssl.SSLCertVerificationError):
            handshake(context, tls.ca, "192.168.33.16")

    with Control(args.workdir).hold() as control:
        restart = self_host.SiteTLS.prepare(control, IP)
        assert x509.load_pem_x509_certificate(restart.cert.read_bytes()) == after
        assert restart.fingerprint == identity and restart.key.read_bytes() == key
        if os.name == "posix":
            assert not restart.key.stat().st_mode & 0o077
        with pytest.raises(Blocked, match="site_tls_identity_mismatch"):
            self_host.SiteTLS.prepare(control, "192.168.33.16")
        restart.key.unlink()
        with pytest.raises(Blocked, match="site_tls_identity_incomplete"):
            self_host.SiteTLS.prepare(control, IP)
        assert not restart.key.exists()
        assert not control.scope["dirty"]
