"""Bounded model requests and provider protocol compatibility.

Protocol traits only select wire options. They cannot grant an operation,
pick a provider or decide whether the response passed validation.
"""

from dataclasses import dataclass
from ipaddress import ip_address
from urllib.parse import urlsplit

from .base import is_deepseek_v4


# Accepted only for native IDs persisted before provider/model was required.
LEGACY_MODEL_REFS = {
    "deepseek-flash": "deepseek/deepseek-v4-flash",
    "deepseek-v4-flash": "deepseek/deepseek-v4-flash",
}


@dataclass(frozen=True)
class ModelFeatures:
    shared_output_budget: bool = False
    thinking_control: bool = False
    fixed_temperature: bool = True
    json_mode: bool = False
    short_vision: bool = False

    def vision_options(self):
        if self.short_vision:
            return {"extra_body": {"thinking": {"type": "disabled"}}}
        return {}

    def review_format(self):
        return {"response_format": {"type": "json_object"}} if self.json_mode else {}


def features(ref: str) -> ModelFeatures:
    """Supported adapter families. Never match a workspace/provider alias."""
    if is_deepseek_v4(ref):
        return ModelFeatures(shared_output_budget=True, thinking_control=True, json_mode=True)
    if str(ref or "").lower().rsplit("/", 1)[-1].startswith("kimi-k2.6"):
        return ModelFeatures(thinking_control=True, fixed_temperature=False, short_vision=True)
    return ModelFeatures()


def short_json_options(provider, *, extraction=False):
    """Preserve the selected endpoint and an explicit Responses protocol."""
    from .openai import OpenAIProvider

    if not isinstance(provider, OpenAIProvider):
        return {"reasoning_effort": "none"} if extraction else {}
    traits = features(provider._model)
    options = {} if extraction else {"allow_protocol_fallback": False}
    mode = provider.api_mode if extraction else provider._configured_api_mode()
    if traits.json_mode and mode == "responses":
        if not extraction:
            options["reasoning_effort"] = "low"
    elif traits.json_mode:
        if mode == "auto" or not extraction:
            options["api_mode"] = "chat"
        options["extra_body"] = {"thinking": {"type": "disabled"}}
    if options.get("api_mode", mode) == "chat" and (extraction or traits.json_mode):
        options["response_format"] = {"type": "json_object"}
    return options


def short_output_options(config, ref, endpoint, output_tokens):
    """Model settings only. Never forward arbitrary extra body fields."""
    key, _, name = ref.partition("/")
    provider = config.get("provider", {}).get(key, {})
    spec = provider.get("models", {}).get(name)
    option = spec.get("shortOutput") if isinstance(spec, dict) else None
    if not isinstance(option, dict) or set(option) != {"maxTokens", "enableThinking"}:
        return {}
    limit, thinking = option["maxTokens"], option["enableThinking"]
    if (type(limit) is not int or type(output_tokens) is not int or not 0 < output_tokens <= limit
            or type(thinking) is not bool):
        return {}
    transport = provider.get("options") or {}
    if (provider.get("npm") != "@ai-sdk/openai-compatible"
            or transport.get("apiMode", transport.get("api_mode")) not in ("chat", "chat_completions")
            or transport.get("webModelService")):
        return {}
    try:
        host = urlsplit(endpoint).hostname
        if host != "localhost" and not ip_address(host).is_private:
            return {}
    except ValueError:
        return {}
    return {"extra_body": {"chat_template_kwargs": {"enable_thinking": thinking}}}
