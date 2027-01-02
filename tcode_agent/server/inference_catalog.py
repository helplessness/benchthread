"""Deployment-owned, opt-in exports of the existing model catalog.

Never look up an inference target in a member's workspace or in a snapshot
bound to an Agent turn. A station may have models for its own Web UI while
exporting none of them to devices.
"""
from __future__ import annotations

import ipaddress
import os
import re
import ssl
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException

from .. import web_model_settings
from ..config.options import TEMPLATE_MODEL_REFS, resolve_option_value
from ..protocol.inference import decode, digest
from ..providers.web_model_transport import guarded_client, validate_base_url
from ..vision import model_config_supports_images
from . import resource_access
from .server_discovery import site
from .site_identity import require

PRIVATE = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")))


@dataclass(frozen=True)
class Target:
    model: str
    public: dict
    url: str = field(repr=False)
    key: str = field(repr=False)
    ca: str = field(repr=False)
    dedicated: bool
    tunnel: bool = False

    def client(self):
        from ..providers.go_profile import require_normal
        require_normal()
        if not self.dedicated:
            return guarded_client(allow_loopback=False,
                                  tunnel_endpoint=self.url + "/chat/completions" if self.tunnel else None)
        # Dedicated targets are explicit numeric IPs. There is no DNS,
        # redirect, HTTP proxy or cross-origin connection pool on this path.
        return httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                 verify=ssl.create_default_context(cadata=self.ca) if self.ca else True)


def _endpoint(url, rule, managed):
    dedicated = rule.get("dedicated_url")
    ca = rule.get("ca", "")
    if dedicated is None:
        if ca:
            raise ValueError()
        return validate_base_url(url, allow_loopback=False), False, ""
    # This exception belongs to a deployment-file provider only. A Web
    # administrator cannot authorize its own internal target from the editor.
    u = urlsplit(url)
    if (managed or dedicated != url or not isinstance(ca, str) or not u.port or u.port < 1024
            or u.username is not None or u.password is not None or u.query or u.fragment
            or not re.fullmatch(r"/[A-Za-z0-9_/-]*", u.path) or "//" in u.path):
        raise ValueError()
    ip = ipaddress.ip_address(u.hostname)
    if ip == ipaddress.ip_address("127.0.0.1") or ip == ipaddress.ip_address("::1"):
        if u.scheme not in {"http", "https"}:
            raise ValueError()
    elif u.scheme != "https" or not any(ip in net for net in PRIVATE):
        raise ValueError()
    if ca:
        if u.scheme != "https" or len(ca) > 131072 or "-----BEGIN CERTIFICATE-----" not in ca:
            raise ValueError()
        ssl.create_default_context(cadata=ca)
    return url, True, ca


def _label(text, limit=100):
    if (not isinstance(text, str) or not text.strip() or len(text) > limit
            or not text.isprintable() or text != text.strip()):
        raise ValueError()
    return text


def _target(ref, rule, config):
    provider, model = ref.split("/", 1)
    spec = config["provider"][provider]
    if ref in TEMPLATE_MODEL_REFS or spec.get("npm") not in ("@ai-sdk/openai-compatible", "@ai-sdk/openai"):
        raise ValueError()
    opts = spec["options"]
    if opts.get("apiMode") not in (None, "", "chat", "chat_completions"):
        raise ValueError()
    info = spec["models"][model]
    managed = opts.get("webModelService")
    url, private, ca = _endpoint(resolve_option_value(opts, "baseURL", "base_url").rstrip("/"), rule, managed)
    tunnel = "tunnel_url" in rule
    if tunnel:
        # An explicit deployer decision for this exact provider, never a
        # browser-editable service, numeric address or private CA.
        u = urlsplit(url)
        if (private or managed or rule["tunnel_url"] != url or u.port not in (443, None)
                or not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*", u.hostname or "")):
            raise ValueError()
    revision = _label(rule["revision"])
    if managed:
        service = web_model_settings.read_settings()["services"][managed]
        revision += ":" + service["revision"]
        key = web_model_settings.service_credential(provider, managed, url, "openai_compatible")
    else:
        key = resolve_option_value(opts, "apiKey", "api_key")
        if any(opts.get(k) for k in ("apiKeyEnv", "api_key_env", "apiKey", "api_key")) and not key:
            raise ValueError()
    return target(ref, model, rule, info, url, spec["npm"], revision, key, ca, private, tunnel)


def target(ref, model, rule, info, url, protocol, revision, key, ca="", private=False, tunnel=False):
    """Bind deployment exports and the protected operator catalog identically."""
    vision = rule.get("vision") is True and model_config_supports_images(info) is True
    meta = dict(id=_label(ref, 200), name=_label(info.get("name") or model, 160),
                recipient=_label(rule["recipient"]), tools=rule.get("tools") is True,
                inputs=["text", "png"] if vision else ["text"], streaming=True, purpose="chat")
    binding = [site().instance, meta, url, protocol, revision, ca, rule["members"]]
    if tunnel:
        binding.append("tunnel_url")
    meta["version"] = digest(binding)
    return Target(model, meta, url, key, ca, private, tunnel)


def _local(principal):
    root = Path(os.getenv("TCODE_CONFIG_ROOT", ""))
    if not root.is_absolute():
        return {}
    path = root / "tcode.json"
    if not path.exists():
        return {}
    try:
        if path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError()
        config = decode(path.read_bytes())
        return exported(principal, config, local=True)
    except (ValueError, OSError, KeyError, AttributeError, TypeError, RecursionError) as exc:
        raise HTTPException(503, "本站模型配置暂不可用") from exc


def exported(principal, config, *, local=False):
    """Apply the same member, transport, capability and version rules to both exports."""
    try:
        rules = config.get("site_inference", {})
        if not rules:
            return {}
        if not isinstance(rules, dict) or len(rules) > 64:
            raise ValueError()
        if local:
            web_model_settings.apply_settings(config)
        result = {}
        for ref, rule in rules.items():
            if not isinstance(rule, dict) or not isinstance(rule.get("members"), dict):
                raise ValueError()
            members = rule["members"].get(principal.user.tenant_id, [])
            if isinstance(members, list) and principal.user.user_id in members:
                if not local and config["provider"][ref.split("/", 1)[0]]["options"].get("webModelService"):
                    raise ValueError()
                result[ref] = _target(ref, rule, config)
        return result
    except (ValueError, OSError, KeyError, AttributeError, TypeError, RecursionError) as exc:
        raise HTTPException(503, "本站模型配置暂不可用") from exc


def exports(principal, managed):
    from . import managed_models
    local = _local(principal)
    # A collision must never turn a private route into a local model (or vice versa).
    collisions = local.keys() & managed.get("site_inference", {}).keys()
    for key in collisions:
        del local[key]
    try:
        controlled = exported(principal, managed)
    except HTTPException:
        controlled = {}
    # A managed key cannot be shadowed by a deployment or member provider.
    local = {k: v for k, v in local.items() if not managed_models.reserved(k)}
    controlled = {k: v for k, v in controlled.items() if k not in collisions and not managed_models.reserved(k)}
    controlled.update(managed_models.exports(principal))
    return local, controlled


def catalog(principal):
    principal.check()
    from ..providers.subscriptions import active
    if active():
        return {}
    require(principal.device and principal.user.tenant_id)
    if not resource_access.enabled():
        require(not principal.external, 403, "本站未开放账号资源")
        return _local(principal)
    local, managed = exports(principal, resource_access.policy().get("inference", {}))
    return managed if principal.external else local | managed


def web_catalog(principal):
    """No direct device token, local model export or implicit membership."""
    from .site_identity import cloud_session
    principal.check()
    from ..providers.subscriptions import active
    if active():
        return {}
    require(principal.user.tenant_id and principal.external and not principal.device
            and (not principal.workspace_device or cloud_session(principal)) and resource_access.enabled())
    _, managed = exports(principal, resource_access.policy().get("inference", {}))
    return managed


def resolve(principal, intent, *, web=False):
    target = (web_catalog(principal) if web else catalog(principal)).get(intent.model)
    require(target, 403, "本站未授权本机使用此模型")
    require(target.public["version"] == intent.version, 409, "模型或接收方已变化")
    return target
