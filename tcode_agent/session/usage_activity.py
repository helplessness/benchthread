"""Daily token activity from timestamped canonical session events."""

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import json
from pathlib import Path

from .events import SessionEventIntegrityError, SessionEventStore


def _dated_events(path: Path):
    with path.open("rb") as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except (ValueError, TypeError):
                continue
            if event.get("event_type") == "session.baseline":
                # Reuse the verified archive reader. Rotating a log must not
                # move old usage to today or count retained IDs twice.
                sid = event.get("session_id")
                if sid and SessionEventStore._safe_session_id(sid) == path.stem:
                    kinds = frozenset({"session.patch", "verification.model.finished"})
                    owner = event.get("owner")
                    for record in SessionEventStore.list_by_type(sid, kinds, workdir=str(path.parents[2])):
                        if record.get("owner") == owner:
                            yield record
                return
            yield event


@lru_cache(maxsize=1024)
def _file_activity(path: str, size: int, mtime_ns: int, utc_offset_minutes: int):
    del size, mtime_ns  # Only used to invalidate the cached result after an append.
    zone = timezone(timedelta(minutes=utc_offset_minutes))
    seen: dict[str, tuple[int, int, int]] = {}
    days = defaultdict(lambda: [0, 0, 0])
    for event in _dated_events(Path(path)):
        try:
            if event.get("event_type") == "verification.model.finished":
                payload = event.get("payload") or {}
                if payload.get("included_in_session_usage"):
                    continue
                event = {**event, "event_type": "session.patch", "payload": {"messages": [
                    {"id": "verification:" + str(payload.get("call_id", "")), "usage": payload.get("usage")}]}}
            if event.get("event_type") != "session.patch":
                continue
            timestamp = event.get("created_at")
            messages = event.get("payload", {}).get("messages", [])
            if not isinstance(timestamp, (int, float)) or not isinstance(messages, list):
                continue
            day = datetime.fromtimestamp(timestamp, zone).date().isoformat()
            for message in messages:
                if not isinstance(message, dict) or not isinstance(message.get("usage"), dict):
                    continue
                message_id = message.get("id")
                if not message_id:
                    continue
                usage = message["usage"]
                current = tuple(max(0, int(usage.get(key) or 0)) for key in (
                    "total_tokens", "prompt_tokens", "completion_tokens"
                ))
                previous = seen.get(message_id, (0, 0, 0))
                delta = tuple(max(0, now - old) for now, old in zip(current, previous))
                seen[message_id] = tuple(max(now, old) for now, old in zip(current, previous))
                for index, value in enumerate(delta):
                    days[day][index] += value
        except (ValueError, TypeError, OverflowError):
            continue  # A partially written or legacy event must not hide valid days.
    return tuple((day, *values) for day, values in days.items())


def build_usage_activity(paths: list[Path], utc_offset_minutes: int, *, today: str) -> dict:
    """Aggregate only dated patches; snapshots cannot identify the day of past usage."""
    cutoff = (datetime.fromisoformat(today).date() - timedelta(days=365)).isoformat()
    totals = defaultdict(lambda: [0, 0, 0])
    for path in paths:
        try:
            stat = path.stat()
            records = _file_activity(str(path), stat.st_size, stat.st_mtime_ns, utc_offset_minutes)
        except (OSError, SessionEventIntegrityError):
            continue
        for day, total, prompt, completion in records:
            if cutoff <= day <= today:
                values = totals[day]
                values[0] += total
                values[1] += prompt
                values[2] += completion
    return {"days": [
        {"date": day, "total_tokens": values[0], "prompt_tokens": values[1], "completion_tokens": values[2]}
        for day, values in sorted(totals.items())
    ]}
