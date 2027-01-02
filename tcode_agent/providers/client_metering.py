"""Only display explicit CLI limits for the same desktop grant. Never infer credit from tokens."""
from datetime import datetime, timezone
import json
import time

from ..atomic_storage import atomic_write_json, file_transaction
from . import subscriptions as sub


class BillingUnverified(sub.SubscriptionBlocked):
    """The peer reported paid routing or an amount we cannot reconcile."""


def _path(profile):
    if profile.kind not in sub.CLIENTS or not sub.desktop() or not (root := sub.directory()):
        raise sub.SubscriptionBlocked("客户端未授权。")
    return root / f"{profile.kind}-limits.json"


def _read(profile, path):
    if path.is_symlink():
        raise ValueError
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["account"] == profile.workspace and data["expires"] == profile.expires:
            return data
    return dict(account=profile.workspace, expires=profile.expires, meters={}, blocked="")


def snapshot(profile):
    try:
        record = _read(profile, _path(profile))
        now = time.time()
        meters = {key: value for key, value in record["meters"].items()
                  if value["reset"] > now and key in WINDOWS and
                  (not key.startswith("seven_day_") or key == "seven_day_" + profile.model)}
        blocked = record["blocked"]
        if not blocked and any(x["percent"] >= 100 for x in meters.values()):
            blocked = "客户端报告额度用尽，重置前暂停请求。"
        return meters, blocked
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}, "无法读取本机用量记录，请核对后重新授权。"


def check(profile):
    if reason := snapshot(profile)[1]:
        raise sub.SubscriptionBlocked(reason)


WINDOWS = ("five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet")
PAUSE = "客户端报告额外计费或不明费用，已暂停。请到官方客户端核对账单与付款设置后重新授权。"


def _record(profile, *, meters=None, blocked=""):
    path = _path(profile)
    with file_transaction(path):
        if profile != sub.current_profile():
            raise sub.SubscriptionBlocked("授权已变化。")
        data = _read(profile, path)
        if blocked:
            data["blocked"] = blocked
        if meters:
            data["meters"].update(meters)
        atomic_write_json(path, data)


def pause(profile):
    _record(profile, blocked=PAUSE)


def record_claude(profile, events):
    """Claude Code stream-json rate_limit_event. Cost estimates alone are not a bill."""
    now = time.time()
    meters = {}
    for info in events:
        key, status = info.get("rateLimitType"), info.get("status")
        if (key == "overage" or info.get("isUsingOverage") or info.get("overageStatus") in
                ("allowed", "allowed_warning")):
            raise BillingUnverified(PAUSE)
        used, reset = info.get("utilization"), info.get("resetsAt")
        if status == "rejected":
            used = 1
        if (key in WINDOWS and type(used) in (float, int) and 0 <= used <= 1 and
                type(reset) is int and now < reset < 253402300799):
            meters[key] = dict(percent=used * 100, checked_at=now, reset=reset,
                               resetsAt=datetime.fromtimestamp(reset, timezone.utc).isoformat())
        elif status == "rejected":
            _record(profile, blocked="Claude Code 已限流，无法确认恢复时间。请核对后重新授权。")
            raise sub.SubscriptionBlocked("Claude Code 已限流，暂停请求。")
    if meters:
        _record(profile, meters=meters)
        check(profile)
