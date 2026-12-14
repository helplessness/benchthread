"""Bounded text matching shared with the standalone file worker."""

from typing import Callable, TextIO

_BLOCK_CHARS = 64 * 1024
_MAX_MATCHES = 1000
_OUTPUT_CHARS = 128000
_NO_MATCHES = (
    "No literal substring matches. Regex syntax is not interpreted; "
    "this does not establish absence of structured records."
)


def _match_long_line(source: TextIO, chunk: str, pattern: str, preview_limit: int) -> tuple[str, int] | None:
    overlap = max(0, len(pattern) - 1)
    tail = ""
    matched = False
    length = trimmed_length = 0
    preview = []
    while chunk:
        if not matched:
            window = tail + chunk
            matched = pattern in window
            tail = window[-overlap:] if overlap and not matched else ""
        if length < preview_limit:
            preview.append(chunk[:preview_limit - length])
        nonblank_length = len(chunk.rstrip())
        if nonblank_length:
            trimmed_length = length + nonblank_length
        length += len(chunk)
        if len(chunk) < _BLOCK_CHARS or chunk.endswith("\n"):
            break
        chunk = source.readline(_BLOCK_CHARS)
    if matched:
        return "".join(preview)[:trimmed_length], trimmed_length
    return None


class GrepMatches:
    """Count matches while retaining only the displayed result prefix."""

    def __init__(self) -> None:
        self.count = 0
        self._parts = []
        self._remaining = _OUTPUT_CHARS
        self._truncated = False

    @property
    def full(self) -> bool:
        return self.count >= _MAX_MATCHES

    def scan(self, source: TextIO, pattern: str, display_path: Callable[[], str]) -> None:
        number = 0
        label = None
        while not self.full and (chunk := source.readline(_BLOCK_CHARS)):
            number += 1
            if len(chunk) == _BLOCK_CHARS and not chunk.endswith("\n"):
                match = _match_long_line(source, chunk, pattern, self._remaining)
                if match is None:
                    continue
                preview, trimmed_length = match
            elif pattern in chunk:
                content = chunk.rstrip()
                preview, trimmed_length = content[:self._remaining], len(content)
            else:
                continue
            self.count += 1
            if not self._remaining:
                self._truncated = True
                continue
            if label is None:
                label = display_path()
            separator = "\n" if self.count > 1 else ""
            prefix = f"{separator}{label}:{number}: "
            rendered = (prefix + preview)[:self._remaining]
            self._truncated |= len(prefix) + trimmed_length > self._remaining
            self._parts.append(rendered)
            self._remaining -= len(rendered)

    def report(self, scanned: int, errors: list[str]) -> dict:
        truncated = self.full or self._truncated
        result = {
            "output": "".join(self._parts) or _NO_MATCHES,
            "count": self.count,
            "scanned_files": scanned,
            "complete": not errors and not truncated,
            "truncated": truncated,
        }
        if errors:
            result["error"] = "search incomplete: " + "; ".join(errors)
        return result
