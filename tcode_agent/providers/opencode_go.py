"""Routing headers for the official OpenCode Go inference endpoints."""

from hashlib import sha256
from urllib.parse import urlsplit
from uuid import uuid4


def accepts_tool_history_without_reasoning(base_url: str | None, model: str) -> bool:
    """This Go chat endpoint can omit reasoning on a valid tool call and accept it back as-is."""
    return (
        (base_url or "").rstrip("/") == "https://opencode.ai/inference/go/openai/v1"
        and model == "deepseek-v4.1-flash"
    )


def opencode_go_headers(base_url: str | None, session_id: str | None = None) -> dict[str, str]:
    endpoint = urlsplit(base_url or "")
    path = endpoint.path.rstrip("/")
    if (
        endpoint.scheme != "https"
        or endpoint.hostname != "opencode.ai"
        or not (path == "/zen/go/v1" or path.startswith("/inference/go/"))
    ):
        return {}
    identity = sha256((session_id or uuid4().hex).encode()).hexdigest()
    return {"User-Agent": "TCode/1.0", "x-opencode-session": f"tcode-{identity}"}
