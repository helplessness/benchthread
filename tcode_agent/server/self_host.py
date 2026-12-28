"""Opt-in HTTPS for a single private LAN address. No proxy or system trust changes."""
from __future__ import annotations

import getpass
import hashlib
import ipaddress
import os
from pathlib import Path
import ssl
import stat
import sys
import tempfile
from datetime import datetime, timedelta, timezone

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization as ser
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from ..maintenance.paths import Blocked, ensure_private, require_root, sync_dir, uid
from .server_discovery import _LAB_NETWORKS


def default_file_service_id(origin: str) -> str:
    return "files-" + hashlib.sha256(origin.encode()).hexdigest()[:16]


def configure(args):
    try:
        address = ipaddress.IPv4Address(args.host)
    except ValueError:
        raise Blocked("self_host_requires_private_ipv4") from None
    if (not any(address in net for net in _LAB_NETWORKS) or not 1 <= args.port <= 65535
            or args.local or args.reload or args.maintenance_read_only or os.getenv("TCODE_DESKTOP_MANAGED")
            or os.getenv("TCODE_SITE_PROXY") or os.getenv("TCODE_SITE_MODE", "lab") != "lab"):
        raise Blocked("self_host_requires_private_ipv4")
    origin = f"https://{address}" + (f":{args.port}" if args.port != 443 else "")
    if os.getenv("TCODE_SITE_ORIGIN", origin).rstrip("/") != origin:
        raise Blocked("self_host_origin_conflict")
    root = require_root(args.workdir or Path.home() / ".local/share/tcode/sites" / f"{address}-{args.port}")
    args.workdir = str(root)
    os.environ.update(TCODE_SITE_ORIGIN=origin, TCODE_SITE_MODE="lab", TCODE_ENTERPRISE_MODE="1",
                      TCODE_AUTH_REQUIRED="1", TCODE_COMPUTER_USE_ENABLED="0")
    os.environ.setdefault("TCODE_CONFIG_ROOT", str(root))
    os.environ.setdefault("TCODE_SITE_FILES", default_file_service_id(origin))
    # A closed deployment may additionally restrict the listener to just one client.
    if allowed := os.getenv("TCODE_SITE_CLIENT_IP"):
        ipaddress.IPv4Address(allowed)
    if not (root / ".tcode/auth.sqlite").exists():
        if not os.environ.get("TCODE_BOOTSTRAP_PASSWORD"):
            if not sys.stdin.isatty():
                raise Blocked("self_host_admin_required")
            email = input("首次启动，请设置管理员邮箱：").strip().lower()
            password = getpass.getpass("管理员密码（至少 12 个字符）：")
            if "@" not in email or len(password) < 12 or password != getpass.getpass("再次输入密码："):
                raise Blocked("invalid_administrator_credentials")
            os.environ.update(TCODE_BOOTSTRAP_EMAIL=email, TCODE_BOOTSTRAP_PASSWORD=password)
        from .auth import _UNSAFE_BOOTSTRAP_PASSWORDS
        value = os.environ["TCODE_BOOTSTRAP_PASSWORD"]
        if len(value) < 12 or value.strip().lower() in _UNSAFE_BOOTSTRAP_PASSWORDS:
            raise Blocked("invalid_administrator_credentials")


def _store(path, data):
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
        sync_dir(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def _private(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 32768
            or os.name != "nt" and (info.st_uid != uid() or info.st_mode & 0o077)):
        raise Blocked("unsafe_site_tls_file")
    return True


def _key(path):
    if _private(path):
        return ser.load_pem_private_key(path.read_bytes(), password=None)
    key = ec.generate_private_key(ec.SECP256R1())
    _store(path, key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption()))
    return key


def _spki(key):
    return key.public_key().public_bytes(ser.Encoding.DER, ser.PublicFormat.SubjectPublicKeyInfo)


class SiteTLS:
    """A private issuer for worker trust and a stable, address-bound endpoint key."""
    def __init__(self, root, host):
        self.folder = root / ".tcode/site-tls"
        self.address = ipaddress.IPv4Address(host)
        self.cert = self.folder / "server.pem"
        self.key = self.folder / "server.key"
        self.ca = self.folder / "ca.pem"
        self.ca_key = self.folder / "ca.key"
        self.context = None
        self.renew()

    @classmethod
    def prepare(cls, control, host):
        """Check identity under the owner's lock, before a failed start can mark it dirty."""
        known = control.scope.get("site_tls")
        folder = control.root / ".tcode/site-tls"
        if known and not all(_private(folder / f) for f in ("server.key", "ca.key", "ca.pem")):
            raise Blocked("site_tls_identity_incomplete")
        try:
            identity = cls(control.root, host)
        except (TypeError, ValueError, OSError) as exc:
            raise Blocked("site_tls_identity_mismatch") from exc
        if known and known != identity.fingerprint:
            raise Blocked("site_tls_identity_mismatch")
        if not known:
            control.change(scope={"site_tls": identity.fingerprint})
        return identity

    def renew(self, at=None):
        at = at or datetime.now(timezone.utc)
        ensure_private(self.folder)
        issuer_present, leaf_present = _private(self.ca), _private(self.cert)
        if (issuer_present and not _private(self.ca_key)) or (leaf_present and (
                not _private(self.key) or not issuer_present)):
            raise Blocked("site_tls_identity_incomplete")
        signer, endpoint = _key(self.ca_key), _key(self.key)
        label = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"TCode {self.address}")])
        if issuer_present:
            ca = x509.load_pem_x509_certificate(self.ca.read_bytes())
            if _spki(ca) != _spki(signer) or ca.subject != label:
                raise Blocked("site_tls_identity_mismatch")
            ca.verify_directly_issued_by(ca)
        if leaf_present:
            leaf = x509.load_pem_x509_certificate(self.cert.read_bytes())
            leaf.verify_directly_issued_by(ca)
            if _spki(leaf) != _spki(endpoint):
                raise Blocked("site_tls_identity_mismatch")
        if not issuer_present or ca.not_valid_after_utc <= at + timedelta(days=400):
            ca = (x509.CertificateBuilder().subject_name(label).issuer_name(label).public_key(signer.public_key())
                  .serial_number(x509.random_serial_number()).not_valid_before(at - timedelta(minutes=5))
                  .not_valid_after(at + timedelta(days=3650))
                  .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
                  .add_extension(x509.SubjectKeyIdentifier.from_public_key(signer.public_key()), critical=False)
                  .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), True)
                  .sign(signer, hashes.SHA256()))
            _store(self.ca, ca.public_bytes(ser.Encoding.PEM))
            leaf_present = False
        if not leaf_present or leaf.not_valid_after_utc <= at + timedelta(days=30):
            subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, str(self.address))])
            leaf = (x509.CertificateBuilder().subject_name(subject).issuer_name(ca.subject)
                    .public_key(endpoint.public_key()).serial_number(x509.random_serial_number())
                    .not_valid_before(at - timedelta(minutes=5)).not_valid_after(at + timedelta(days=365))
                    .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
                    .add_extension(x509.SubjectAlternativeName([x509.IPAddress(self.address)]), False)
                    .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(signer.public_key()), False)
                    .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
                    .sign(signer, hashes.SHA256()))
            _store(self.cert, leaf.public_bytes(ser.Encoding.PEM) + ca.public_bytes(ser.Encoding.PEM))
        self.fingerprint = hashlib.sha256(_spki(leaf)).digest().hex(":").upper()
        self.renew_at = leaf.not_valid_after_utc - timedelta(days=30)

    def on_handshake(self, stream, _name, _initial):
        # IP clients may omit SNI. Switch contexts only for new handshakes.
        if datetime.now(timezone.utc) >= self.renew_at:
            self.renew()
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(self.cert, self.key)
            self.context = context
        if self.context is not None:
            stream.context = self.context

    def serve(self, app, options):
        import uvicorn
        config = uvicorn.Config(app, ssl_keyfile=str(self.key), ssl_certfile=str(self.cert), **options)
        config.load()
        config.ssl.sni_callback = self.on_handshake
        uvicorn.Server(config).run()
