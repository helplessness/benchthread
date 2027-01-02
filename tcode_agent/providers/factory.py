"""Provider factory utilities (TCode-style config-driven selection)."""

from __future__ import annotations

from typing import Optional

from ..config.manager import ConfigManager
from ..context.budget import configured_window
from ..config.options import TEMPLATE_MODEL_REFS, TEMPLATE_MODEL_SETUP_HINT, resolve_option_value
from .base import LLMProvider


class ModelSelectionError(ValueError):
    """No usable model was selected. No provider request has started."""


def _provider_options(provider_cfg: dict) -> dict:
    if not isinstance(provider_cfg, dict):
        return {}
    options = provider_cfg.get("options", {})
    return options if isinstance(options, dict) else {}


def _provider_timeout_seconds(provider_cfg: dict) -> Optional[float]:
    options = _provider_options(provider_cfg)
    runtime_cfg = ConfigManager.get_runtime()
    raw_timeout = None
    for candidate in (
        options.get("timeoutSeconds"),
        options.get("timeout_seconds"),
        runtime_cfg.get("llm_timeout_seconds"),
        runtime_cfg.get("llmTimeoutSeconds"),
    ):
        if candidate not in (None, ""):
            raw_timeout = candidate
            break
    if raw_timeout in (None, ""):
        return None
    try:
        return float(raw_timeout)
    except (TypeError, ValueError):
        return None


def _normalize_ollama_base_url(base_url: str) -> str:
    value = (base_url or "").strip()
    if not value:
        return "http://localhost:11434"
    if value.endswith("/v1"):
        return value[:-3]
    return value


def _resolve_provider_selection(
    *,
    workdir: Optional[str] = None,
    model_ref: Optional[str] = None,
) -> dict:
    ConfigManager.load(workdir)

    normalized_model_ref = str(model_ref or "").strip()
    if not normalized_model_ref:
        return ConfigManager.resolve_model_selection()

    parsed = ConfigManager.parse_model_ref(normalized_model_ref)
    if not parsed:
        raise ModelSelectionError(
            f"无效模型引用: {normalized_model_ref}，应使用 provider/model 格式"
        )

    provider_id, model_id = parsed
    provider_cfg = ConfigManager.get_provider(provider_id)
    if not isinstance(provider_cfg, dict):
        raise ModelSelectionError(f"未找到 provider: {provider_id}")

    return {
        "provider_id": provider_id,
        "model_id": model_id,
        "provider": provider_cfg,
        "source": "model_override",
    }


def configured_input_limits(workdir: Optional[str], model_ref: Optional[str]) -> tuple[int | None, int | None]:
    """Resolve window and transport guard for an idle chat without creating a client."""
    selection = _resolve_provider_selection(workdir=workdir, model_ref=model_ref)
    cfg = selection.get("provider") or {}
    models = cfg.get("models") or {}
    model = models.get(selection.get("model_id")) if isinstance(models, dict) else None
    npm = str(cfg.get("npm") or "").lower()
    char_limit = None
    if not (str(selection.get("provider_id") or "").startswith("anthropic") or "anthropic" in npm):
        if "openai" in npm or _provider_options(cfg).get("baseURL"):
            from .openai import OpenAIProvider

            char_limit = OpenAIProvider._max_input_chars()
    return configured_window(model), char_limit


def create_site_provider(target, approved, signature, *, transport=None) -> LLMProvider:
    """A single, explicitly approved native chat turn. Never a global default."""
    from .go_profile import require_normal
    require_normal()
    from .site import SiteProvider
    return SiteProvider(target, approved, signature, transport=transport)


def create_provider(
    workdir: Optional[str] = None,
    model_ref: Optional[str] = None,
    *,
    session_id: Optional[str] = None,
    single_attempt: bool = False,
    allow_env_key: bool = True,
    follow_redirects: bool = True,
) -> LLMProvider:
    """Create provider from tcode.json model/provider config."""
    if str(model_ref or "").strip().startswith("site:"):
        raise ValueError("站点模型需要本机确认每次发送的内容")
    selection = _resolve_provider_selection(workdir=workdir, model_ref=model_ref)

    provider_id = str(selection.get("provider_id") or "").strip()
    model_id = str(selection.get("model_id") or "").strip()
    if not provider_id or not model_id:
        raise ModelSelectionError("尚未配置模型，请在设置中添加模型或在 tcode.json 中指定 provider/model。")
    if f"{provider_id}/{model_id}" in TEMPLATE_MODEL_REFS:
        raise ModelSelectionError(TEMPLATE_MODEL_SETUP_HINT)
    provider_cfg = selection.get("provider") if isinstance(selection.get("provider"), dict) else {}

    npm = str(provider_cfg.get("npm") or "").lower()
    options = _provider_options(provider_cfg)
    timeout_seconds = _provider_timeout_seconds(provider_cfg)
    from . import go_profile, subscriptions
    if subscriptions.selected() == subscriptions.PAUSED:
        raise subscriptions.SubscriptionBlocked("订阅已解除，请在本机选择模型来源。")
    if (subscriptions.selected() in subscriptions.CLIENTS or provider_id in subscriptions.CLIENT_PROVIDERS
            or "clientRevision" in options or npm == "benchthread/client"):
        from .client_subscription import current_profile
        from .client import ClientProvider
        profile = current_profile()
        if (f"{provider_id}/{model_id}" != profile.ref or npm != "benchthread/client"
                or options != {"clientRevision": profile.revision}):
            raise subscriptions.SubscriptionBlocked("请核对客户端授权和模型，禁止覆盖请求目标。")
        return ClientProvider(profile, session_id=session_id, timeout_seconds=timeout_seconds)
    if (subscriptions.selected() in subscriptions.LOCAL or provider_id in subscriptions.LOCAL
            or "localRevision" in options or npm == "benchthread/loopback"):
        from .local_subscription import LocalProvider, current_profile
        profile = current_profile()
        if (f"{provider_id}/{model_id}" != profile.ref or npm != "benchthread/loopback"
                or options != {"localRevision": profile.revision}):
            raise subscriptions.SubscriptionBlocked("只允许当前授权的本机模型和端口。")
        return LocalProvider(profile, session_id=session_id, timeout_seconds=timeout_seconds)
    if (subscriptions.selected() == subscriptions.CODEX or provider_id == subscriptions.CODEX
            or "codexRevision" in options or npm == "benchthread/codex-chatgpt"):
        from .codex_subscription import current_profile, CodexBlocked, NPM
        profile = current_profile()
        if (f"{provider_id}/{model_id}" != profile.ref or npm != NPM
                or options != {"codexRevision": profile.revision}):
            raise CodexBlocked("仅限已授权的 ChatGPT 订阅模型，禁止覆盖模型或请求地址。")
        from .codex import CodexProvider
        return CodexProvider(profile, session_id=session_id, timeout_seconds=timeout_seconds)
    if (go_profile.active() or provider_id == go_profile.PROVIDER or "goRevision" in options
            or npm == "benchthread/opencode-go"):
        profile = go_profile.current_profile()
        if (f"{provider_id}/{model_id}" != profile.ref or npm != "benchthread/opencode-go"
                or options != {"baseURL": go_profile.BASE_URL, "goRevision": profile.revision}):
            raise go_profile.GoBlocked("仅限已授权的 Go 模型，禁止覆盖服务、模型或请求地址。")
        from .go import GoProvider
        return GoProvider(profile, session_id=session_id, timeout_seconds=timeout_seconds)
    web_service = str(options.get("webModelService") or "")
    retry_options = {"max_retries": 0} if single_attempt else {}
    if not allow_env_key:
        retry_options["use_env_key"] = False
    local_options = {"max_attempts": 1} if single_attempt else {}
    if not follow_redirects:
        local_options["follow_redirects"] = False

    def sdk_options(api_key, *, protocol="openai"):
        if follow_redirects:
            return {"api_key": api_key, **retry_options}
        # The configured endpoint is the full scope of a metered request.
        # SDK defaults may replay a POST on 307/308 even with zero retries.
        if protocol == "anthropic":
            from .web_model_transport import anthropic_client
            client = anthropic_client(metered=True)
        else:
            import httpx
            client = httpx.AsyncClient(trust_env=False, follow_redirects=False)
        return {"api_key": api_key, **retry_options, "http_client": client}

    def managed_options(base_url: str, protocol: str) -> dict:
        from .web_model_transport import guarded_client, allow_local_models, anthropic_client
        from ..web_model_settings import service_credential
        key = service_credential(provider_id, web_service, base_url, protocol)
        return {"api_key": key, "use_env_key": False, "max_retries": 0,
                "http_client": (anthropic_client(guard=True, metered=not follow_redirects) if protocol == "anthropic"
                                else guarded_client(allow_loopback=allow_local_models()))}

    def identified(provider: LLMProvider) -> LLMProvider:
        # Stable configured identity is security-relevant for sensitive tool
        # outputs such as desktop screenshots. Provider display names and model
        # names are not unique enough for authorization decisions.
        provider.provider_id = provider_id
        provider.model_ref = f"{provider_id}/{model_id}"
        models = provider_cfg.get("models")
        if isinstance(models, dict):
            provider.context_window = configured_window(models.get(model_id))
        if web_service:
            provider._web_managed = True
        return provider

    if provider_id.startswith("anthropic") or "anthropic" in npm:
        from .anthropic import AnthropicProvider

        api_key = resolve_option_value(options, "apiKey", "api_key")
        base_url = resolve_option_value(options, "baseURL", "base_url")
        return identified(AnthropicProvider(
            model=model_id,
            base_url=base_url or None,
            timeout_seconds=timeout_seconds,
            **(managed_options(base_url, "anthropic") if web_service else sdk_options(api_key, protocol="anthropic")),
        ))

    # OpenAI-compatible providers (including local Ollama /v1 gateway)
    if "openai-compatible" in npm or "openai" in npm or options.get("baseURL"):
        from .openai import OpenAIProvider

        api_key = resolve_option_value(options, "apiKey", "api_key")
        base_url = resolve_option_value(options, "baseURL", "base_url")
        api_mode = resolve_option_value(options, "apiMode", "api_mode") or ""
        if not api_mode and "openai-responses" in npm:
            api_mode = "responses"
        return identified(OpenAIProvider(
            base_url=base_url,
            model=model_id,
            timeout_seconds=timeout_seconds,
            api_mode=api_mode or None,
            session_id=session_id,
            **(managed_options(base_url, "openai_compatible") if web_service else sdk_options(api_key)),
        ))

    if provider_id.startswith("ollama") or "ollama" in npm:
        from .ollama import OllamaProvider

        base_url = _normalize_ollama_base_url(
            resolve_option_value(
                options,
                "baseURL",
                "base_url",
                default="http://localhost:11434",
            )
        )
        return identified(OllamaProvider(base_url=base_url, model=model_id, **local_options))

    from .ollama import OllamaProvider

    return identified(OllamaProvider(model=model_id, **local_options))


def clone_provider(provider: LLMProvider) -> LLMProvider:
    """Clone provider for sub-agent use to avoid stream/session conflicts."""
    from . import go_profile, subscriptions
    if subscriptions.selected() in subscriptions.CLIENTS or getattr(provider, "provider_id", None) in subscriptions.CLIENT_PROVIDERS:
        from .client import ClientProvider
        if not isinstance(provider, ClientProvider) or provider.profile != subscriptions.current_profile():
            raise subscriptions.SubscriptionBlocked("子任务的客户端授权已变化。")
        return provider.clone()
    if subscriptions.selected() in subscriptions.LOCAL or getattr(provider, "provider_id", None) in subscriptions.LOCAL:
        from .local_subscription import LocalProvider
        if not isinstance(provider, LocalProvider) or provider.profile != subscriptions.current_profile():
            raise subscriptions.SubscriptionBlocked("本机模型的授权已变化。")
        return provider.clone()
    if subscriptions.selected() == subscriptions.CODEX or getattr(provider, "provider_id", None) == subscriptions.CODEX:
        from .codex import CodexProvider, CodexBlocked
        if not isinstance(provider, CodexProvider) or provider.profile != subscriptions.current_profile():
            raise CodexBlocked("子任务的 ChatGPT 订阅授权已变化。")
        return provider.clone()
    if go_profile.active() or getattr(provider, "requires_verified_response", False):
        from .go import GoProvider
        if not isinstance(provider, GoProvider) or provider.profile != go_profile.current_profile():
            raise go_profile.GoBlocked("子任务的 Go 订阅授权已变化。")
        return provider.clone()
    if str(getattr(provider, "model_ref", "")).startswith("site:"):
        raise ValueError("站点推理授权不可转交子任务")
    if getattr(provider, "_web_managed", False):
        from .web_model_transport import guarded_client, allow_local_models, anthropic_client
        options = dict(
            api_key=provider._api_key, base_url=provider._base_url, model=provider._model,
            timeout_seconds=provider._timeout_seconds, use_env_key=False, max_retries=0,
            http_client=(anthropic_client(guard=True) if provider.name == "anthropic"
                         else guarded_client(allow_loopback=allow_local_models())),
        )
        if hasattr(provider, "api_mode"):
            options["api_mode"] = provider.api_mode
        cloned = type(provider)(**options)
        cloned._web_managed = True
        cloned.provider_id = provider.provider_id
        cloned.model_ref = provider.model_ref
        cloned.context_window = getattr(provider, "context_window", None)
        return cloned
    provider_name = str(getattr(provider, "name", "") or "").strip().lower()
    class_name = type(provider).__name__.lower()

    def identified(cloned: LLMProvider) -> LLMProvider:
        # Keep the configured identity across clients. In particular a browser
        # worker needs the same short-call options and image recipient policy.
        # Never infer an identity from an adapter class or a display name.
        name = getattr(provider, "provider_id", None)
        model = getattr(cloned, "_model", None)
        if (name and model and model == getattr(provider, "_model", None)
                and getattr(provider, "model_ref", None) == f"{name}/{model}"):
            cloned.provider_id = name
            cloned.model_ref = provider.model_ref
            cloned.context_window = getattr(provider, "context_window", None)
        return cloned

    if provider_name == "ollama" or "ollama" in class_name:
        from .ollama import OllamaProvider

        if not getattr(provider, "_model", None):
            raise ValueError("missing configured model ID")
        return identified(OllamaProvider(
            base_url=getattr(provider, "_base_url", "http://localhost:11434"),
            model=provider._model,
        ))

    if provider_name == "openai" or "openai" in class_name:
        from .openai import OpenAIProvider

        return identified(OpenAIProvider(
            api_key=getattr(provider, "_api_key", None),
            base_url=getattr(provider, "_base_url", None),
            model=getattr(provider, "_model", None),
            timeout_seconds=getattr(provider, "_timeout_seconds", None),
            api_mode=getattr(provider, "api_mode", None),
        ))

    if provider_name == "anthropic" or "anthropic" in class_name:
        from .anthropic import AnthropicProvider

        return identified(AnthropicProvider(
            api_key=getattr(provider, "_api_key", None),
            model=getattr(provider, "_model", None),
            base_url=getattr(provider, "_base_url", None),
            timeout_seconds=getattr(provider, "_timeout_seconds", None),
        ))

    return provider
