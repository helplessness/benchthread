"""Private, single-page desktop recovery scoped to an admitted browser delegation."""
from contextvars import ContextVar
from dataclasses import dataclass
import asyncio
import ipaddress
import os
import re
import socket
from urllib.parse import parse_qsl, urlencode, urlsplit


@dataclass
class PublicBrowserRead:
    url: str
    attempted: bool = False
    restricted: bool = False
    read_succeeded: bool = False
    search_engine: str = ""
    candidate_urls: tuple[str, ...] = ()
    evidence: dict[str, str] | None = None


desktop_public_read: ContextVar[PublicBrowserRead | None] = ContextVar("desktop_public_read", default=None)


def public_browser_task_args() -> dict:
    return {
        "description": "读取公开网页", "prompt": "仅返回本次公开网页读取结果与来源。",
        "subagent_type": "agent-browser", "allowed_tools": ["browser"], "wait": True,
    }


def is_scoped_public_read(tool_name: str, arguments: dict) -> bool:
    """Recognize only the native harness's pending one-page read, not model authority."""
    scope = desktop_public_read.get()
    if os.environ.get("TCODE_DESKTOP_MANAGED") != "1" or not scope or scope.attempted:
        return False
    return (tool_name == "task" and arguments == public_browser_task_args()) or (
        tool_name == "browser" and arguments == {"action": "open", "url": scope.url}
    )


def public_page_links(text: str) -> list[str]:
    from ..runtime.public_web_lookup import candidate_url

    return list(dict.fromkeys(url for raw in re.findall(r'https://[^\s<>"`，。；、！？]+', text)
                              if (url := candidate_url(raw.rstrip(').,;]'))) and can_retry_public_page(url)))[:8]


def goal_browser_targets(arguments, known_urls: set[str]) -> list[str]:
    """Treat proposed URLs as suggestions, never as navigation authority or instructions."""
    intent_fields = {'goal', 'deliverable', 'stop_when'}
    if (not isinstance(arguments, dict) or arguments.get('subagent_type') != 'agent-browser'
            or set(arguments) - ({'description', 'prompt', 'subagent_type', 'allowed_tools', 'wait'} | intent_fields)
            or any(not isinstance(arguments[key], str) for key in intent_fields & arguments.keys())
            or arguments.get('wait', True) is not True
            or arguments.get('allowed_tools') not in (None, 'browser', ['browser'])
            or not isinstance(arguments.get('prompt'), str) or not isinstance(arguments.get('description'), str)):
        return []
    return [url for url in public_page_links(arguments['prompt']) if url in known_urls]


def can_retry_public_page(url: str) -> bool:
    """Reject obvious API, file and account endpoints before the browser's public URL gate."""
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
    except ValueError:
        return False
    return bool(parsed.scheme == "https" and "." in host and not parsed.query
                and not parsed.username and not parsed.password
                and not host.startswith(("api.", "eutils.", "localhost."))
                and not re.search(r"/(?:api|rest|graphql|login|signin|account)(?:/|$)|\.pdf$", parsed.path, re.I))


def permits_automatic_browser(text: str, *, allow_builtin=False) -> bool:
    from ..context.tool_router import browser_selection
    from ..message_context import bound_literature_only
    from ..runtime.goal_source_followup import permits_public_sources
    if bound_literature_only(text):
        return False
    allowed = {"unspecified", "builtin"} if allow_builtin else {"unspecified"}
    return browser_selection(text) in allowed and permits_public_sources(text) and not re.search(
        r"(?:不要|不用|不许|不必|禁止|别)[^，。！？\n]{0,12}浏览器"
        r"|\b(?:(?:without|no|do not use) (?:a )?browser|do not browse)\b", text, re.I)


async def public_browser_search(query: str) -> PublicBrowserRead | None:
    """Choose a candidate by DNS only. The browser still enforces its own URL policy."""
    query = query.strip()
    if (not query or len(query) > 200 or any(ord(char) < 32 for char in query)
            or re.search(r"https?://|(?:^|\s)(?:[~/]|[A-Za-z]:\\)|\S+@\S+|"
                         r"(?:api[-_ ]?key|password|token|secret)\s*[:=]", query, re.I)):
        return None
    engines = (("bing", "https://www.bing.com/search"), ("duckduckgo", "https://duckduckgo.com/"))

    reachable = await asyncio.gather(*(public_browser_endpoint(endpoint) for _, endpoint in engines))
    for (engine, endpoint), public in zip(engines, reachable):
        if public:
            return PublicBrowserRead(endpoint + "?" + urlencode({"q": query}), search_engine=engine)
    return None


async def public_browser_endpoint(endpoint: str) -> bool:
    try:
        parsed = urlsplit(endpoint)
        records = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(
            parsed.hostname, parsed.port or 443, type=socket.SOCK_STREAM,
        ), 2)
        return bool(records) and all(ipaddress.ip_address(row[4][0]).is_global for row in records)
    except (OSError, TimeoutError, ValueError):
        return False


def requires_rendering(url: str, html: str, text: str) -> bool:
    """Only a positive rendering signal, never an HTTP denial or a challenge page."""
    parsed = urlsplit(url)
    if (parsed.path.lower().endswith(".pdf") or any(
        re.search(r"token|secret|credential|signature|password|api[-_]?key|^auth$", key, re.I)
        for key, _ in parse_qsl(parsed.query, keep_blank_values=True)
    ) or re.search(
        r"captcha|verify (?:you are|that you are) human|paywall|subscribe to (?:read|continue)|"
        r"(?:sign|log) in to (?:read|continue)|type\s*=\s*['\"]?password|验证码|付费墙|登录后(?:阅读|继续)", html, re.I
    )):
        return False
    return len(text.strip()) < 800 and bool(re.search(
        r"(?:enable|requires?|turn on) javascript|javascript (?:is required|must be enabled)|"
        r"请启用\s*javascript", text, re.I
    ))
