"""每次实际模型调用的旁路溯源；不记录提示词、响应正文、URL 或密钥。"""
from __future__ import annotations

from datetime import datetime, timezone
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import monotonic_ns
import json
from pathlib import Path
from uuid import uuid4


_job_scope = ContextVar("background_model_call_scope", default=None)
_observation = ContextVar("model_provider_observation", default=None)
call_context: ContextVar[dict | None] = ContextVar("model_call_context", default=None)


@dataclass
class ProviderObservation:
    """One provider call, including SDK retries. Never retain requests or headers."""

    started: int = field(default_factory=monotonic_ns)
    first_response_ms: int | None = None
    first_text_ms: int | None = None
    connection_ms: int = 0
    connections: int = 0
    reused: int = 0
    http_requests: int = 0
    retry_count: int | None = 0
    request_started: bool = False
    connect_failure: str = ""

    def can_reconnect(self) -> bool:
        """Only a traced, pre-send failure of the very first transport attempt."""
        return bool(self.connect_failure and not self.request_started and self.http_requests == 1
                    and self.retry_count == 0 and self.first_response_ms is None and self.first_text_ms is None)

    def elapsed(self) -> int:
        return (monotonic_ns() - self.started) // 1_000_000

    def metrics(self) -> dict:
        metrics = {"elapsed_ms": self.elapsed()}
        if self.first_response_ms is not None:
            metrics["first_response_ms"] = self.first_response_ms
        if self.first_text_ms is not None:
            metrics["first_text_ms"] = self.first_text_ms
        if self.connections or self.reused:
            metrics.update(new_connections=self.connections, reused_connections=self.reused,
                           connection_ms=self.connection_ms)
        if self.http_requests:
            metrics["http_requests"] = self.http_requests
            if self.connect_failure:
                metrics["connect_failure"] = self.connect_failure
            if self.retry_count is not None:
                metrics["retry_count"] = self.retry_count
        return metrics


@contextmanager
def observe_provider_call(record=None):
    context_token = call_context.set(record)
    observation = ProviderObservation()
    token = _observation.set(observation)
    try:
        yield observation
    finally:
        _observation.reset(token)
        call_context.reset(context_token)


def observe_model_response() -> None:
    """First decoded stream event or non-streaming response, not first visible token."""
    current = _observation.get()
    if current is not None and current.first_response_ms is None:
        current.first_response_ms = current.elapsed()


def observe_model_text() -> None:
    """First nonempty public text chunk. Never infer it from a nonstreamed reply."""
    current = _observation.get()
    if current is not None and current.first_text_ms is None:
        current.first_text_ms = current.elapsed()


def observe_http_attempt(retry_index: int | None) -> None:
    current = _observation.get()
    if current is None:
        return
    current.http_requests += 1
    if retry_index is None:
        current.retry_count = None
    elif current.retry_count is not None and retry_index > 0:
        current.retry_count += 1


async def _sdk_request(request) -> None:
    current = _observation.get()
    extensions = getattr(request, "extensions", None)
    if current is None or (isinstance(extensions, dict) and extensions.get("gui_preconnect")):
        return
    # Count actual retries only. A separate fallback request also starts at 0.
    count = request.headers.get("x-stainless-retry-count", "")
    observe_http_attempt(int(count) if count.isascii() and count.isdigit() and len(count) < 10 else None)
    if not isinstance(extensions, dict) or "trace" in extensions:
        return
    # httpcore supplies lifecycle events on the existing transport. Do not
    # export URLs, headers, connection objects, or change other trace hooks.
    started = None
    sent = False
    tunnel = False

    async def trace(event, info):
        nonlocal started, sent, tunnel
        if event.endswith(".connect_tcp.started"):
            current.connections += 1
            started = current.elapsed()
        elif event.endswith(".connect_tcp.failed"):
            current.connect_failure = "tcp"
        elif event.endswith(".start_tls.failed"):
            current.connect_failure = "tls"
        elif tunnel and event == "http11.receive_response_headers.failed":
            current.connect_failure = "proxy"
        elif event in ("http11.send_request_headers.started", "http2.send_request_headers.started") and not sent:
            # A proxy CONNECT sets up the tunnel. Only the following request
            # carries the model input. Unknown methods conservatively count as sent.
            tunnel = getattr((info or {}).get("request"), "method", None) == b"CONNECT"
            if tunnel:
                return
            current.request_started = True
            sent = True
            if started is None:
                current.reused += 1
            else:
                current.connection_ms += current.elapsed() - started

    extensions["trace"] = trace


def observe_sdk_retries(sdk) -> None:
    """Use the SDK transport's existing hooks when available. Never change its retry policy."""
    hooks = getattr(getattr(sdk, "_client", None), "event_hooks", None)
    requests = hooks.get("request") if isinstance(hooks, dict) else None
    if isinstance(requests, list) and _sdk_request not in requests:
        requests.append(_sdk_request)


@contextmanager
def background_model_calls(directory, job_id):
    """Scope non-chat model diagnostics to this job's workspace and child tasks."""
    token = _job_scope.set((directory, job_id))
    try:
        yield
    finally:
        _job_scope.reset(token)


def background_call_scope():
    return _job_scope.get()


def new_model_call(model, **context):
    """请求模型与服务端报告模型分开；不把配置别名冒充服务端身份。"""
    requested = next((getattr(model, key, None) for key in ("_model", "model_name", "model")
                      if isinstance(getattr(model, key, None), str) and getattr(model, key)), None)
    return {"call_id": uuid4().hex, "timestamp": datetime.now(timezone.utc).isoformat(),
            "status": "requested", "provider": type(model).__name__, "requested_model": requested,
            "reported_model": None, "model_identity_source": "request_only", **context}


def finish_model_call(call, response=None, error=None, *, elapsed_ms=None):
    """缺失、超时与截断均如实记录，响应模型只能取服务端回包。"""
    metadata = getattr(response, "response_metadata", None) or {}
    reported = getattr(response, "reported_model", None) or metadata.get("model_name") or metadata.get("model")
    usage = getattr(response, "usage", None)
    counters = {key: usage[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens", "cached_prompt_tokens")
                if isinstance(usage, dict) and type(usage.get(key)) is int and usage[key] >= 0}
    return {**call, "timestamp": datetime.now(timezone.utc).isoformat(),
            "status": "failed" if error is not None else "completed",
            "reported_model": reported if isinstance(reported, str) and reported else None,
            "model_identity_source": "response" if isinstance(reported, str) and reported else "request_only",
            "finish_reason": getattr(response, "finish_reason", None) or metadata.get("finish_reason"),
            **({"elapsed_ms": elapsed_ms} if elapsed_ms is not None else {}),
            **({"usage": counters} if counters else {}),
            **({"error_type": type(error).__name__} if error is not None else {})}


def turn_model_calls(session_id: str, user_message_id: str, owner: dict[str, str]) -> list[dict]:
    """Project only explicit, matching events. A requested/terminal pair is one call."""
    from ..session.events import SessionEventStore

    def label(value):
        if not isinstance(value, str) or "://" in value or len(value) > 160:
            return None
        return value.strip() or None

    def counter(value):
        return value if type(value) is int and value >= 0 else None

    calls = {}
    for event in SessionEventStore.list_by_type(session_id, "model.call"):
        if event.get("event_type") != "model.call" or event.get("session_id") != session_id:
            continue
        scope = event.get("owner")
        if not isinstance(scope, dict) or any(scope.get(k) != v for k, v in owner.items()):
            continue
        record = event.get("payload")
        if (not isinstance(record, dict) or record.get("session_id") != session_id
                or record.get("turn_id") != f"turn-{user_message_id}"):
            continue
        call_id, status = record.get("call_id"), record.get("status")
        if not isinstance(call_id, str) or not call_id or status not in ("requested", "completed", "failed"):
            continue
        if call_id in calls and status == "requested":
            continue
        calls[call_id] = {
            "status": status,
            **({"stage": "look_at"} if record.get("stage") == "look_at" else {}),
            **{key: label(record.get(key)) for key in
               ("provider", "requested_model", "reported_model", "error_type")},
            **{key: counter(record.get(key)) for key in
               ("elapsed_ms", "first_response_ms", "http_requests", "retry_count")},
            **{key: counter(record[key]) for key in
               ("first_text_ms", "new_connections", "reused_connections", "connection_ms",
                "preconnect_ms", "preconnect_requests") if key in record},
            **({"cached_prompt_tokens":counter(record["usage"]["cached_prompt_tokens"])}
               if isinstance(record.get("usage"),dict) and "cached_prompt_tokens" in record["usage"] else {}),
        }
    return list(calls.values())


def append_model_call(directory, record):
    """追加而不覆盖续跑前的模型身份记录；该日志不进入科学推理上下文。"""
    path = Path(directory) / "model_calls.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + "\n")

