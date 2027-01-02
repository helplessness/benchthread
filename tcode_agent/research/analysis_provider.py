"""An explicitly selected text-only provider. No agent, plugins, tools, fallback or retries."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, replace
from urllib.parse import urlsplit

from pydantic import Field, ValidationError

from ..config.manager import ConfigManager
from ..config.options import resolve_option_value
from ..session.usage import normalize_usage
from ..web_model_settings import apply_settings
from .autonomy import Autonomy, Blocked, Quote
from .decision_models import Contract, Key
from .decision_store import digest
from .models import canonical_json


class Tariff(Contract):
    """Operator rate card in millionths of the chosen currency per million tokens."""
    version: Key
    currency: str = Field(pattern="^[A-Z]{3}$")
    input_micros_per_million: int = Field(strict=True, ge=0, le=10**13)
    output_micros_per_million: int = Field(strict=True, ge=0, le=10**13)
    # Operator confirmation that this endpoint honors the explicit output limit
    # and the byte + envelope bound. Unknown pricing cannot enable a hard cap.
    bounded: bool = False
    overhead_tokens: int = Field(strict=True, ge=256, le=100000, default=512)

    def cost(self, prompt: int, output: int) -> int:
        # Round each side up to avoid authorizing an extra request on a fraction.
        return ((self.input_micros_per_million * prompt + 999999) // 1000000
                + (self.output_micros_per_million * output + 999999) // 1000000)


@dataclass(frozen=True)
class Model:
    ref: str
    revision: str
    endpoint: str
    tariff: Tariff | None
    config: dict = field(repr=False)
    _request_key_version: str = field(default="", repr=False, compare=False)

    def bind_request(self):
        """Resolve only the authorized provider after reservation, never during settings or preview."""
        options = self.config["provider"][self.ref.partition("/")[0]]["options"]
        # A provider's env variable name can stay constant across credential
        # rotations. Keep this marker in memory, out of every public revision,
        # persisted check, receipt, and error message.
        return replace(self, _request_key_version=digest(resolve_option_value(options, "apiKey", "api_key")))

    def revalidate(self, root, cfg):
        """Keep transport options private. A rotation while in flight invalidates just this answer."""
        current = select(root, cfg, self.revision)
        provider = self.ref.partition("/")[0]
        if self.config["provider"][provider].get("options") != current.config["provider"][provider].get("options"):
            raise Blocked("model_changed")
        if self._request_key_version and self._request_key_version != current.bind_request()._request_key_version:
            raise Blocked("model_changed")
        return current

    def public(self):
        return {
            "model": self.ref,
            "revision": self.revision,
            "endpoint": self.endpoint,
            "tariff": self.tariff.model_dump() if self.tariff else None,
        }

    def check(self, cfg: Autonomy):
        if not self.tariff and (cfg.has_cost_limit() or not cfg.allow_unpriced):
            raise Blocked("price_unknown")
        if self.tariff and self.tariff.currency != cfg.currency:
            raise Blocked("currency_mismatch")
        if self.tariff and not self.tariff.bounded:
            raise Blocked("unbounded_request")
        if self.ref != cfg.model or cfg.output_tokens >= cfg.per_request_tokens:
            raise Blocked("unbounded_request")

    def quote(self, cfg, messages):
        self.check(cfg)
        overhead = self.tariff.overhead_tokens if self.tariff else 512
        prompt_bound = len(canonical_json(messages).encode("utf-8")) + overhead
        amount = self.tariff.cost(prompt_bound, cfg.output_tokens) if self.tariff else None
        return Quote(prompt_bound + cfg.output_tokens, amount, cfg.currency,
                     self.tariff.version if self.tariff else "", True, self.revision)

    def history_options(self, output_tokens):
        from ..providers.request_options import short_output_options
        return short_output_options(self.config, self.ref, self.endpoint, output_tokens)

    def settlement(self, raw):
        if not isinstance(raw, dict):
            return None, None
        fields = ("input_tokens", "output_tokens") if "input_tokens" in raw else ("prompt_tokens", "completion_tokens")
        if any(type(raw.get(k)) is not int or raw[k] < 0 for k in fields):
            return None, None
        if "total_tokens" in raw and (type(raw["total_tokens"]) is not int or
                                      raw["total_tokens"] != raw[fields[0]] + raw[fields[1]]):
            return None, None
        usage = normalize_usage(raw)
        if not usage["prompt_tokens"] or not usage["completion_tokens"]:
            return None, None
        cost = self.tariff.cost(usage["prompt_tokens"], usage["completion_tokens"]) if self.tariff else None
        return usage["total_tokens"], cost

    def provider(self, root):
        from ..providers.factory import create_provider
        with ConfigManager.bind_snapshot(self.revision, self.config, workdir=str(root)):
            return create_provider(workdir=str(root), model_ref=self.ref, single_attempt=True,
                                   allow_env_key=False, follow_redirects=False)


def _rates():
    raw = os.environ.get("TCODE_RESEARCH_MODEL_RATES", "{}")
    try:
        mapping = json.loads(raw)
        if not isinstance(mapping, dict):
            raise TypeError
        return {k: Tariff.model_validate(v) for k, v in mapping.items()}
    except (TypeError, ValidationError, ValueError):
        raise Blocked("price_catalog_invalid") from None


def catalog(root):
    """Re-read only the service configuration, without mutating live chat's config cache."""
    paths = ConfigManager.get_config_paths(str(root))
    try:
        config = ConfigManager._read_config_files(paths, strict=True)
        apply_settings(config)
        providers = config.get("provider") or {}
        if not isinstance(providers, dict):
            raise TypeError
    except (OSError, TypeError, ValueError, RuntimeError):
        raise Blocked("model_config_unavailable") from None
    from ..providers.factory import TEMPLATE_MODEL_REFS

    from ..providers import go_profile, subscriptions
    if subscriptions.selected() in subscriptions.NO_AUXILIARY:
        # These clients do not expose an enforceable per-request output/cost limit.
        return {}
    go_only = go_profile.active()
    rates = {} if go_only else _rates()
    results = {}
    for key, provider in providers.items():
        if not isinstance(provider, dict) or not isinstance(provider.get("models"), dict):
            continue
        options = provider.get("options") or {}
        if not isinstance(options, dict) or key.startswith("site:") or "/" in key:
            continue
        npm = str(provider.get("npm", "")).lower()
        base = resolve_option_value(options, "baseURL", "base_url")
        if not base and (key.startswith("ollama") or "ollama" in npm):
            base = "http://localhost:11434"
        if not base:
            # Explicit destinations only. Do not inherit environment default URLs/keys.
            continue
        target = urlsplit(base)
        if target.scheme not in ("http", "https") or not target.hostname or target.username or target.password:
            continue
        if not (key.startswith(("ollama", "anthropic")) or any(p in npm for p in ("ollama", "anthropic", "openai"))
                or options.get("baseURL")):
            continue
        # Endpoint, protocol, model configuration and rate card are pinned on consent.
        # Never serialize keys, URLs with paths or user-provided headers into the public view.
        endpoint = f"{target.scheme}://{target.netloc}"
        pinned = {k: v for k, v in options.items() if not k.lower().startswith(("baseurl", "base_url"))}
        if "baseURL" in options or "openai" in npm or "anthropic" in npm:
            pinned["baseURL"] = base
        else:
            pinned["base_url"] = base
        provider = {**provider, "options": pinned}
        for name, spec in provider["models"].items():
            ref = f"{key}/{name}"
            if not name or ref in TEMPLATE_MODEL_REFS or len(ref) > 300:
                continue
            if isinstance(spec, dict) and (spec.get("disabled") or spec.get("type") in {"embedding", "image"}):
                continue
            rate = rates.get(ref)
            if go_only and npm == "benchthread/opencode-go" and key == go_profile.PROVIDER:
                # This is the cash ceiling, not the allowance or list price. The native
                # provider must verify a zero balance charge before returning any result.
                rate = Tariff(version="go-balance-v1", currency="USD", bounded=True,
                              input_micros_per_million=0, output_micros_per_million=0)
            stamp = digest([ref, base, npm, spec, options.get("apiMode"), options.get("api_mode"),
                            options.get("webModelService"), *([options["goRevision"]] if "goRevision" in options else []),
                            rate.model_dump() if rate else None])
            results[ref] = Model(ref, stamp, endpoint, rate, {"provider": {key: provider}, "model": ref})
    return results


def select(root, cfg, revision):
    model = catalog(root).get(cfg.model)
    if not model or model.revision != revision:
        raise Blocked("model_changed")
    model.check(cfg)
    return model
