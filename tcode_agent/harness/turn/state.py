"""State scoped to one turn or one model decision. Session persistence stays in the engine."""

from __future__ import annotations

from dataclasses import dataclass, field
from time import monotonic
from typing import TYPE_CHECKING, Any

from ..gui_recovery import GuiRounds
from ..tools.loop_guard import RetryState

if TYPE_CHECKING:
    from ...memory.conventions import SaveRequest
    from ...browser.fallback import PublicBrowserRead
    from ...providers.base import ChatResponse, ToolDefinition
    from ...runtime.computer import ComputerCycleTimer
    from ...runtime.guidance import GuidanceSafePoint
    from ...task.outcome_contract import OutcomeContract
    from ...types import Message, ToolCall, ToolResult
    from ..engine import AgentHarnessEngine


@dataclass(slots=True)
class SourceState:
    """Search and browser limits survive both compaction and model replanning."""

    intent: str = ""
    desktop_read: PublicBrowserRead | None = None
    queued_read: PublicBrowserRead | None = None
    fallback: PublicBrowserRead | None = None
    supplied_pages: set[str] = field(default_factory=set)
    lookup: bool = False
    automatic_browser: bool = False
    followup: list[dict[str, Any]] = field(default_factory=list)
    followup_attempts: set[str] = field(default_factory=set)
    followup_stalled: bool = True
    failed_origins: set[tuple[str, str, int]] = field(default_factory=set)
    candidates: set[str] = field(default_factory=set)
    search_count: int = 0
    last_query: str = ""
    search_unavailable: bool = False
    stage: str = ""
    page_read: bool = False
    fallback_used: bool = False
    search_used: bool = False


@dataclass(slots=True)
class RepairState:
    attempts: int = 0
    previous: str = ""
    paths: dict[str, set[str]] = field(default_factory=lambda: {"read": set(), "write": set()})
    written: set[str] = field(default_factory=set)
    calls: int = 0
    source_followup: bool = False
    source_gap: str = ""


@dataclass(slots=True)
class MethodRecovery:
    # None means no recovery has been attempted. An empty set means it has been consumed.
    names: set[str] | None = None
    result: ToolResult | None = None
    call: ToolCall | None = None
    attempts: int = 0
    workspace_only: bool = False
    last_failure: tuple[ToolResult, ToolCall, str] | None = None
    failures: int = 0
    attempted: set[str] = field(default_factory=set)


@dataclass(slots=True)
class ObservationState:
    seen_reads: set[tuple[str, str]] = field(default_factory=set)
    repeats: int = 0
    synthesis: bool = False
    actions: dict[str, Any] = field(default_factory=dict)
    gui_rounds: GuiRounds = field(default_factory=GuiRounds)
    timer: ComputerCycleTimer | None = None
    desktop_only: bool = False
    browser_only: bool = False


@dataclass(slots=True)
class TurnState:
    engine: AgentHarnessEngine
    user_message: str
    user: Message
    start: int
    contract: OutcomeContract
    turn_id: str
    goal_preparation: bool
    text_repair: bool
    goal_id: str | None = None
    preparing_local: bool = False
    station_receipts: dict[str, str] = field(default_factory=dict)
    iteration: int = 0
    max_iterations: int = 0
    tool_count: int = 0
    max_tools: int = 0
    tool_notice_sent: bool = False
    consecutive_failures: int = 0
    terminal_summary: bool = False
    terminal_result: ToolResult | None = None
    last_assistant: Message | None = None
    accepted_answer: Message | None = None
    completion_state: str = "partial"
    sources: SourceState = field(default_factory=SourceState)
    repair: RepairState = field(default_factory=RepairState)
    recovery: MethodRecovery = field(default_factory=MethodRecovery)
    progress: ObservationState = field(default_factory=ObservationState)
    retries: RetryState = field(default_factory=RetryState)
    started: float = field(default_factory=monotonic)
    tool_setup_ms: int = 0
    image_call_id: str = ""

    def refresh_start(self) -> None:
        """A normal or deferred compaction can move the active user message."""
        messages = self.engine.agent.messages
        if self.start < len(messages) and messages[self.start].id == self.user.id:
            return
        self.start = next((i for i, m in enumerate(messages) if m.id == self.user.id), self.start)

    def append_hidden(self, message: Message) -> None:
        """Keep internal steering in model history and out of the frontend stream."""
        message._internal = True
        message._hide_from_frontend = True
        self.engine.agent.messages.append(message)

    async def pending(self, safe_point: GuidanceSafePoint, **context: Any) -> list[Message]:
        """Apply the replacement contract even when the safe point emits no messages."""
        self.contract, messages = await self.engine._apply_pending_guidance(
            turn_id=self.turn_id,
            user_message_id=self.user.id,
            safe_point=safe_point,
            iteration=self.iteration,
            contract=self.contract,
            **context,
        )
        return messages

    async def claimed(self, items: list[Any], **context: Any) -> list[Message]:
        self.contract, messages = await self.engine._apply_claimed_guidance(
            items=items,
            turn_id=self.turn_id,
            user_message_id=self.user.id,
            iteration=self.iteration,
            contract=self.contract,
            **context,
        )
        return messages

    async def fence_completion(self) -> bool:
        """A new instruction may still arrive between the last safe point and commit."""
        agent = self.engine.agent
        port = getattr(agent, "_guidance_port", None)
        owner = str(getattr(agent, "_guidance_owner_id", "") or "")
        if port is not None and owner:
            result = await port.fence_completion(
                session_id=str(getattr(agent, "session_id", "") or ""),
                turn_id=self.turn_id,
                owner_id=owner,
            )
            if result == "blocked_by_guidance":
                return False
            await self.engine._persist_completion_fence(turn_id=self.turn_id)
        return True

    async def finalize(self, message: Message, state: str) -> Message:
        finalizing = monotonic()
        if self.user.input_images:
            # From turn preparation to answer generation, excluding delivery and terminal persistence.
            message.metadata = {**(message.metadata or {}), "vision_timing": {
                "tool_setup_ms": self.tool_setup_ms,
                "turn_ms": round((finalizing - self.started) * 1000),
            }}
        result = await self.engine._finalize_turn(
            user_message=self.user_message,
            final_message=message,
            turn_messages=self.engine.agent.messages[self.start :],
            turn_id=self.turn_id,
            user_message_id=self.user.id,
            completion_state=state,
        )
        if self.user.input_images:
            message.metadata["vision_timing"]["finalize_ms"] = round((monotonic() - finalizing) * 1000)
        return result

    async def interrupt(self, reason: str, stage: str, **context: Any) -> Message:
        return await self.engine._deliver_interrupted_turn(
            user_message=self.user_message,
            user_msg=self.user,
            turn_id=self.turn_id,
            turn_start_index=self.start,
            contract=self.contract,
            reason=reason,
            stage=stage,
            pending_check=self.repair.source_gap if self.repair.source_followup else "",
            **context,
        )


@dataclass(slots=True)
class Iteration:
    """Created anew at each budgeted step, including retries triggered by guidance."""

    cycle_start: float
    tools: list[ToolDefinition] = field(default_factory=list)
    initially_offered: list[ToolDefinition] = field(default_factory=list)
    lookup_catalog: list[ToolDefinition] = field(default_factory=list)
    preparation_names: set[str] = field(default_factory=set)
    allowed_reads: set[str] = field(default_factory=set)
    recovering: bool = False
    allowed_alternatives: set[str] = field(default_factory=set)
    lookup_active: bool = False
    lookup_names: set[str] = field(default_factory=set)
    followup_action: tuple[str, dict[str, Any]] | None = None
    browser_route: str = ""
    team_request: dict[str, Any] | None = None
    image_request: dict[str, Any] | None = None
    memory_request: SaveRequest | None = None
    image_answer: bool = False
    direct_only: bool = False
    browser_block: str = ""
    browser_reused: bool = False
    browser_step: bool = False
    desktop_fast: bool = False
    desktop_decision: dict[str, Any] = field(default_factory=dict)
    tool_setup_ms: int = 0
    decision_start: float = 0.0
    decision_end: float = 0.0
    stream_id: str = ""
    phase_shown: str = ""
    streamed: bool = False
    goal_chat: bool = False
    model_call_active: bool = False


@dataclass(slots=True)
class Reply:
    content: str
    calls: list[dict[str, Any]] | None
    response: ChatResponse
    partial: bool


@dataclass(slots=True)
class ToolBatch:
    """One assistant proposal. No submission or search counters leak to the next proposal."""

    turn: TurnState
    step: Iteration
    assistant: Message
    submits: set[str] = field(default_factory=set)
    search_started: bool = False
    finished: bool = False


@dataclass(slots=True)
class Receipt:
    call: ToolCall
    result: ToolResult
    message: Message
    allow_preparation: bool
    method_stop: bool
    recovery_boundary: str
    blocked_open: str | None = None
