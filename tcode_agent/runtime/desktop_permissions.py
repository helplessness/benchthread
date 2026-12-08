"""Trusted local permissions for a single native desktop turn."""

import os
from dataclasses import dataclass, replace
from typing import Any, Awaitable, Callable, Literal


DesktopPermissionMode = Literal["ask", "review", "full"]
ReviewStatus = Literal["approved", "denied", "timed_out", "unavailable"]


@dataclass(frozen=True, slots=True)
class ApprovalReview:
    status: ReviewStatus
    reason: str = ""

    def __bool__(self) -> bool:
        return self.status == "approved"

    def refusal_message(self) -> str:
        if self.status == "timed_out":
            return "自动审批超时，操作未执行。可以告知用户审查未完成。"
        if self.status == "denied":
            return f"自动审批已拒绝。原因：{self.reason}。请改用实质上更安全的办法，或请用户处理。"
        return "自动审批暂不可用，操作未执行。"


ApprovalAnswer = str | bool | ApprovalReview


def uses_auto_review(mode: DesktopPermissionMode, tool_name: str) -> bool:
    return mode == "review" and tool_name != "computer" and not tool_name.startswith("computer_")


def approval_allowed(answer: ApprovalAnswer) -> bool:
    if isinstance(answer, (bool, ApprovalReview)):
        return bool(answer)
    return str(answer).strip().lower() in {"once", "allow", "always", "allow_always", "yes", "y", "true"}


@dataclass(slots=True)
class DesktopTurnPermissions:
    mode: DesktopPermissionMode
    reviewer: DesktopPermissionMode
    request: Callable[[DesktopPermissionMode, str, dict[str, Any], Any], Awaitable[ApprovalAnswer]]
    interactive: bool

    def change_reviewer(self, next_mode: DesktopPermissionMode) -> None:
        if self.mode != "full" and next_mode != "full":
            self.reviewer = next_mode

    def for_child(self) -> "DesktopTurnPermissions":
        return replace(self)


def has_full_access(context) -> bool:
    permissions = getattr(context, "desktop_permissions", None)
    return (os.environ.get("TCODE_DESKTOP_MANAGED") == "1"
            and isinstance(permissions, DesktopTurnPermissions) and permissions.mode == "full")


def host_command_environment() -> dict[str, str]:
    """Do not hand backend service credentials to a desktop child via its environment."""
    allowed = {
        "HOME", "USER", "LOGNAME", "SHELL", "PATH", "TMPDIR", "TMP", "TEMP", "LANG",
        "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
    }
    return {key: value for key, value in os.environ.items() if key.upper() in allowed or key.startswith("LC_")}
