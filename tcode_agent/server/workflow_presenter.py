"""Workflow display and summary helpers used by the web server."""

import re
from typing import Any, Optional

from . import workflow_runtime
from ..presentation.public_progress import commentary_text, public_text as _text, public_updates
from ..workflow.report_delivery import delivery_error
from ..workflow import (
    WorkflowCandidate,
    WorkflowProposal,
    WorkflowRun,
    WorkflowRunManager,
    WorkflowStageState,
    WorkflowStageTemplate,
    WorkflowTemplate,
)


def workflow_candidate_result_summary(candidates: list[WorkflowCandidate]) -> str:
    return workflow_runtime.workflow_candidate_result_summary(candidates)


def workflow_marker_summary(marker_type: str, payload: dict[str, Any]) -> str:
    return workflow_runtime.workflow_marker_summary(marker_type, payload)


def workflow_review_revision_payload(
    stage: WorkflowStageTemplate,
    response: str,
) -> dict[str, Any]:
    return workflow_runtime.workflow_review_revision_payload(stage, response)


def auto_approve_workflow_loop_revision(
    run: WorkflowRun,
    template: WorkflowTemplate,
    *,
    stage_id: str,
    workdir: str,
) -> WorkflowRun:
    metadata = dict(template.metadata or {})
    if not metadata.get("loop_enabled") or not metadata.get("auto_approve_revision"):
        return run
    verification_stage_id = str(metadata.get("verification_stage_id") or "").strip()
    if (not verification_stage_id or str(stage_id or "").strip() != verification_stage_id
            or not any(stage.review_gate and stage.stage_id == verification_stage_id for stage in template.stages)):
        return run
    pending = [
        proposal
        for proposal in (run.proposals or [])
        if proposal.proposal_type == "revision"
        and proposal.status == "pending"
        and proposal.source_stage_id == verification_stage_id
    ]
    if not pending:
        return run
    requested_max = run.input_payload.get("max_loop_iterations")
    try:
        max_iterations = int(
            requested_max or metadata.get("max_loop_iterations", 3) or 3
        )
    except (TypeError, ValueError):
        max_iterations = 3
    max_iterations = max(1, min(20, max_iterations))
    return WorkflowRunManager.auto_approve_loop_revision(
        run.run_id,
        source_stage_id=verification_stage_id,
        max_iterations=max_iterations,
        workdir=workdir,
        expected_version=run.version,
    )


def workflow_async_stage_status(async_refs: list[dict[str, Any]]) -> str:
    return workflow_runtime.workflow_async_stage_status(async_refs)


def workflow_async_stage_summary(status: str, async_refs: list[dict[str, Any]]) -> str:
    return workflow_runtime.workflow_async_stage_summary(status, async_refs)


def _workflow_presentation(run: WorkflowRun) -> dict[str, Any]:
    metadata = run.metadata if isinstance(run.metadata, dict) else {}
    value = metadata.get("presentation")
    return value if isinstance(value, dict) else {}


def _workflow_status_only(run: WorkflowRun) -> bool:
    return _workflow_presentation(run).get("stage_narration") == "status_only"


def workflow_final_report_text(run: WorkflowRun) -> str:
    blocked = delivery_error(run)
    if blocked:
        return blocked
    metadata = run.metadata if isinstance(run.metadata, dict) else {}
    completion = _workflow_presentation(run).get("completion")
    if isinstance(completion, dict) and completion.get("source") == "stage_output_field":
        stage = _workflow_stage_by_id(run, str(completion.get("stage_id") or ""))
        if stage is None or stage.status != "committed":
            return ""
        # result_summary is deliberately truncated by the workflow model. Read
        # the validated, complete response so a display field never depends on
        # whether an internal receipt fits the short-summary budget.
        committed = stage.committed_result if isinstance(stage.committed_result, dict) else {}
        raw = committed.get("response") or stage.result_summary
        payload = workflow_runtime.extract_json_payload_from_text(str(raw or ""))
        value = payload.get(str(completion.get("field") or "")) if isinstance(payload, dict) else None
        if not isinstance(value, str):
            return ""
        return value.strip()

    direct = str(metadata.get("final_report", "") or "").strip()
    if direct:
        return direct

    proposals = run.proposals if isinstance(run.proposals, list) else []
    for proposal in reversed(proposals):
        if not isinstance(proposal, WorkflowProposal):
            continue
        proposal_type = str(getattr(proposal, "proposal_type", "") or "").strip().lower()
        proposal_status = str(getattr(proposal, "status", "") or "").strip().lower()
        if proposal_type != "final_report" or proposal_status != "approved":
            continue
        payload = proposal.payload if isinstance(proposal.payload, dict) else {}
        text = str(payload.get("final_report") or payload.get("summary") or payload.get("report") or "").strip()
        if text:
            return text

    # Read archived reports only from a recognized legacy template. A stage
    # with a matching name in an arbitrary workflow carries no publication right.
    from ..plugins.packaged import LEGACY_WORKFLOWS
    historical = LEGACY_WORKFLOWS["archived_report_stages"].get(run.template_key)
    if historical and getattr(run, "status", "") == "completed":
        stage = _workflow_stage_by_id(run, historical)
        if stage and stage.status == "committed" and not any(
                getattr(p, "proposal_type", "") == "final_report" for p in proposals):
            return str(stage.result_summary or "").strip()
    return ""


def workflow_original_user_request(run: WorkflowRun) -> str:
    """Return the goal snapshot captured before the Workflow started."""

    metadata = dict(getattr(run, "metadata", {}) or {})
    intent_snapshot = dict(metadata.get("intent_snapshot") or {})
    candidates = [
        intent_snapshot.get("original_user_request"),
        metadata.get("auto_route_last_message"),
        dict(metadata.get("auto_route") or {}).get("input_payload", {}).get(
            "target_description"
        ),
        dict(getattr(run, "input_payload", {}) or {}).get("natural_language_request"),
        dict(getattr(run, "input_payload", {}) or {}).get("target_description"),
    ]
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()[:6000]
    return ""


def workflow_user_answer_text(
    run: WorkflowRun,
    final_report: str = "",
) -> str:
    """Project a Workflow-centric report into a user-question-centric answer."""

    blocked = delivery_error(run)
    if blocked:
        return blocked

    metadata = dict(getattr(run, "metadata", {}) or {})
    answer_projection = dict(metadata.get("answer_projection") or {})
    composed = str(answer_projection.get("text") or "").strip()
    if composed:
        return composed

    report = str(final_report or workflow_final_report_text(run) or "").strip()
    if not report:
        return ""
    request = workflow_original_user_request(run)
    if not request:
        return (
            "所有步骤都已完成。以下是最终结果：\n\n"
            f"{report}"
        )

    compact_request = " ".join(request.split())
    if len(compact_request) > 360:
        compact_request = compact_request[:357].rstrip() + "..."
    return (
        f"针对你提出的“{compact_request}”，流程已经完成。"
        "以下是结合各阶段结果整理的回答：\n\n"
        f"{report}"
    )


def workflow_text_excerpt(text: str, *, max_chars: int = 6000) -> str:
    clean = str(text or "").strip()
    if len(clean) <= max_chars:
        return clean
    return clean[: max(0, max_chars - 44)].rstrip() + "\n\n...（内容已截断，完整结果见运行详情）"


_STAGE_FAILURE_REASON_LABELS: dict[str, str] = {
    "empty_stage_result": "这一步没有返回结果",
    "explicit_failure_signal": "这一步说明了无法继续的原因",
    "invalid_output_schema": "这一步返回的结果不完整，缺少必要信息",
    "expected_artifact_not_covered": "这一步没有说明它产出的结果文件",
    "missing_artifact": "这一步需要的结果文件没有生成",
    "artifact_file_missing": "这一步的结果文件没有成功保存",
    "required_output_text_missing": "这一步缺少必须提供的内容",
    "missing_review_decision": "这一步没有给出明确的处理结论",
    "dependency_not_committed": "上一步还没有完成，流程无法继续",
    "missing_stage_inputs": "缺少继续处理所需的信息",
    "evidence_store_unavailable": "核对结论所需的证据暂时不可用",
    "not_enough_evidence": "可核对的证据不足以支持结论",
    "missing_response_evidence_citation": "结论没有标注对应的证据来源",
    "unknown_evidence_refs": "结论引用了无法核对的证据来源",
    "required_evidence_entities_missing": "结论缺少必须覆盖的对象",
    "required_evidence_terms_missing": "结论缺少必须说明的内容",
    "unknown_validator": "流程配置需要调整",
}

_VALIDATION_SUMMARY_PREFIX_RE = re.compile(
    r"^(?:stage output rejected|output validation failed|阶段输出未通过)\s*[:：]\s*(?P<codes>.+)$",
    re.IGNORECASE,
)

_ARTIFACT_VALIDATOR_CODES = {
    "missing_artifact",
    "artifact_file_missing",
    "expected_artifact_not_covered",
}

# Known runtime messages that are still internal even though they are not
# validator codes. Keep the mapping minimal and explicit.
_INTERNAL_RUNTIME_REASONS: tuple[tuple[str, str], ...] = (
    (
        "output budget exhausted",
        "抱歉，后续处理遇到了一点问题，已有阶段结果已保留。",
    ),
    (
        "connection reset",
        "连接暂时中断。",
    ),
    (
        "workflow stage interrupted",
        "这一步因为系统中断没有完成，需要重新执行。",
    ),
    (
        "declared workflow tool receipt",
        "这一步的结果没有完整提交，需要重新执行。",
    ),
)

_INTERNAL_ERROR_HINT_RE = re.compile(
    r"(?:validator|json[-_]schema|stage_receipt|artifact(?:_refs)?|"
    r"lease expired|workflow (?:stage|run|worker|template|tool))",
    re.IGNORECASE,
)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _translate_validator_codes(code_text: str) -> str:
    codes: list[str] = []
    for chunk in re.split(r"[,，;；]+", str(code_text or "")):
        code = chunk.strip()
        if code and code not in codes:
            codes.append(code)
    reasons: list[str] = []
    if any(code in _ARTIFACT_VALIDATOR_CODES for code in codes):
        reasons.append("这一步没有生成需要的结果文件")
    for code in codes:
        if code in _ARTIFACT_VALIDATOR_CODES:
            continue
        label = _STAGE_FAILURE_REASON_LABELS.get(code)
        if label and label not in reasons:
            reasons.append(label)
    if not reasons:
        return "这一步没有按预期完成，流程没有继续。"
    return "、".join(reasons) + "。"


def workflow_user_facing_error_text(raw: str) -> str:
    """Hide internal validation and runtime errors behind plain language."""

    text = str(raw or "").strip()
    if not text:
        return ""

    prefix_match = _VALIDATION_SUMMARY_PREFIX_RE.match(text)
    if prefix_match is not None:
        return _translate_validator_codes(prefix_match.group("codes"))

    # Some persisted errors are already just a comma-separated code list.
    chunks = [
        chunk.strip() for chunk in re.split(r"[,，;；]+", text) if chunk.strip()
    ]
    if chunks and all(
        chunk in _STAGE_FAILURE_REASON_LABELS or chunk in _ARTIFACT_VALIDATOR_CODES
        for chunk in chunks
    ):
        return _translate_validator_codes(text)

    lowered = text.lower()
    for marker, label in _INTERNAL_RUNTIME_REASONS:
        if marker in lowered:
            return label
    if not _CJK_RE.search(text) and _INTERNAL_ERROR_HINT_RE.search(text):
        return "这一步没有按预期完成，流程没有继续。"
    return text


def workflow_user_facing_failure_reason(stage: Optional[WorkflowStageState]) -> str:
    """Translate a stage's internal failure into a user-facing reason."""

    if stage is None:
        return ""
    return workflow_user_facing_error_text(str(getattr(stage, "last_error", "") or ""))


def workflow_stage_status_label(status: str) -> str:
    normalized = str(status or "").strip().lower()
    labels = {
        "pending": "待执行",
        "queued": "排队中",
        "running": "执行中",
        "validating": "校验中",
        "committed": "已提交",
        "failed": "失败",
        "blocked": "已阻塞",
        "waiting_external_job": "等待外部任务",
        "review_pending": "等待审核",
        "collecting": "收集中",
        "cancelled": "已取消",
        "canceled": "已取消",
        "terminated": "已终止",
    }
    return labels.get(normalized, normalized or "未知")


def workflow_relevant_stage(run: WorkflowRun) -> Optional[WorkflowStageState]:
    current_stage_id = str(getattr(run, "current_stage_id", "") or "").strip()
    stages = list(getattr(run, "stage_states", []) or [])
    if current_stage_id:
        for stage in stages:
            if str(getattr(stage, "stage_id", "") or "") == current_stage_id:
                return stage

    for stage in reversed(stages):
        if str(getattr(stage, "status", "") or "").strip().lower() != "pending":
            return stage
    return None


def workflow_stage_display(stage: Optional[WorkflowStageState]) -> str:
    if stage is None:
        return ""
    stage_id = str(getattr(stage, "stage_id", "") or "").strip()
    label = str(getattr(stage, "label", "") or "").strip()
    status = workflow_stage_status_label(str(getattr(stage, "status", "") or ""))
    name = f"`{stage_id}`" if stage_id else "未知阶段"
    if label and label != stage_id:
        name += f"（{label}）"
    return f"{name}，{status}"


def workflow_recent_stage_summary_lines(run: WorkflowRun, *, limit: int = 5) -> list[str]:
    stages = [
        stage
        for stage in (getattr(run, "stage_states", []) or [])
        if str(getattr(stage, "status", "") or "").strip().lower() != "pending"
    ]
    lines: list[str] = []
    for stage in stages[-limit:]:
        stage_id = str(getattr(stage, "stage_id", "") or "").strip() or "unknown_stage"
        status = workflow_stage_status_label(str(getattr(stage, "status", "") or ""))
        summary = "" if _workflow_status_only(run) else str(getattr(stage, "result_summary", "") or "").strip()
        error = workflow_user_facing_failure_reason(stage)
        detail = "" if _workflow_status_only(run) else summary or error
        if detail:
            lines.append(f"- `{stage_id}`（{status}）：{workflow_text_excerpt(detail, max_chars=360)}")
        else:
            lines.append(f"- `{stage_id}`：{status}")
    return lines


def _workflow_stage_by_id(
    run: WorkflowRun,
    stage_id: str,
) -> Optional[WorkflowStageState]:
    normalized = str(stage_id or "").strip()
    if not normalized:
        return None
    return next(
        (
            stage
            for stage in (getattr(run, "stage_states", []) or [])
            if str(getattr(stage, "stage_id", "") or "").strip() == normalized
        ),
        None,
    )


def _workflow_stage_name(stage: Optional[WorkflowStageState]) -> str:
    if stage is None:
        return "当前步骤"
    return str(
        getattr(stage, "label", "")
        or getattr(stage, "stage_id", "")
        or "当前步骤"
    ).strip()


def _workflow_stage_position(run: WorkflowRun, stage_id: str) -> tuple[int, int]:
    stages = list(getattr(run, "stage_states", []) or [])
    normalized = str(stage_id or "").strip()
    for index, stage in enumerate(stages, start=1):
        if str(getattr(stage, "stage_id", "") or "").strip() == normalized:
            return index, len(stages)
    return 0, len(stages)


def _workflow_elapsed_text(elapsed_seconds: float) -> str:
    elapsed = max(0, int(elapsed_seconds or 0))
    if elapsed < 60:
        return f"约 {elapsed} 秒"
    minutes, seconds = divmod(elapsed, 60)
    if minutes < 60:
        return f"约 {minutes} 分钟" + (f" {seconds} 秒" if seconds >= 10 else "")
    hours, minutes = divmod(minutes, 60)
    return f"约 {hours} 小时" + (f" {minutes} 分钟" if minutes else "")


def _workflow_stage_goal(stage: WorkflowStageState) -> str:
    """Summarize the public stage contract without exposing its prompt."""

    metadata = dict(getattr(stage, "metadata", {}) or {})
    narration = metadata.get("narration")
    if isinstance(narration, dict):
        goal = str(narration.get("goal") or "").strip()
        if goal:
            return workflow_text_excerpt(goal, max_chars=320)
    checks = [
        workflow_text_excerpt(str(item), max_chars=180)
        for item in (metadata.get("success_checks") or [])
        if str(item or "").strip()
    ]
    return "；".join(checks[:2])


def _workflow_stage_public_result(
    run: WorkflowRun,
    stage: WorkflowStageState,
    *,
    allow_result_summary: bool = True,
) -> list[str]:
    """Only consume declared public data. Artifact interpretation belongs to its author."""
    if delivery_error(run) or getattr(stage, "status", "") != "committed":
        return []
    committed = getattr(stage, "committed_result", None) or {}
    if isinstance(committed, dict):
        updates = public_updates(committed.get("public_progress"))
        if updates:
            return [update["text"] for update in updates]
    if not allow_result_summary:
        return []
    payload = workflow_runtime.extract_json_payload_from_text(str(getattr(stage, "result_summary", "") or ""))
    if isinstance(payload, dict):
        summary = _text(payload.get("public_summary") or payload.get("user_summary"), limit=900)
        return [summary] if summary else []
    summary = str(getattr(stage, "result_summary", "") or "").strip()
    if summary.startswith(("{", "[", "```")):
        return []
    clean = _text(summary, limit=900)
    return [clean] if clean else []


def workflow_commentary_updates(message) -> list[dict[str, Any]]:
    """Only the actor's committed public notes may cross into the parent conversation."""
    if message.role != "assistant" or message.presentation != "commentary":
        return []
    meta = message.metadata or {}
    if meta.get("internal") or meta.get("superseded_by_guidance"):
        return []
    if meta.get("public_commentary"):
        return [entry for entry in meta["public_commentary"]
                if isinstance(entry, dict) and commentary_text(entry.get("text"), limit=520)]
    text = commentary_text(message.content)
    if not text:
        return []
    key = ("activity:" + meta["action_stage"] if meta.get("action_source") == "fallback"
           else "model-commentary:" + message.id)
    return [{"topic": key, "text": text, "source": "model_commentary"}]


def workflow_run_narration_text(
    run: WorkflowRun,
    *,
    transient_update: str = "",
    sections: Optional[list[dict[str, Any]]] = None,
    commentary: Optional[list[dict[str, Any]]] = None,
) -> str:
    """Render one durable, cumulative assistant reply for a Workflow run."""

    if blocked := delivery_error(run):
        return blocked
    lines = ["## Workflow 进展"]
    stages = list(getattr(run, "stage_states", []) or [])
    current_stage_id = str(getattr(run, "current_stage_id", "") or "").strip()
    for index, stage in enumerate(stages, start=1):
        status = str(getattr(stage, "status", "") or "pending").strip().lower()
        if status == "pending" and str(getattr(stage, "stage_id", "") or "") != current_stage_id and not any(item.get("stage_id") == stage.stage_id for item in (sections or [])):
            continue
        label = _workflow_stage_name(stage)
        attempt = max(0, int(getattr(stage, "attempt", 0) or 0))
        revision = f" · 修订 {attempt}" if attempt > 1 else ""
        lines.extend(["", f"### {index}. {label} · {workflow_stage_status_label(status)}{revision}"])
        saved = [item for item in (sections or []) if item.get("stage_id") == stage.stage_id]
        updates = [item for item in (commentary or []) if item.get("stage_id") == stage.stage_id]
        for item in updates:
            prefix = "此前进展（已取代）：" if item.get("attempt") != attempt else ""
            lines.extend(["", "> " + prefix + str(item.get("text") or "")])
        for item in saved:
            if item.get("attempt") != attempt:
                lines.extend(["", f"此前版本（第 {item.get('attempt')} 次提交，已取代）：", str(item.get("text") or "")])
        if status == "committed":
            current = next((item for item in reversed(saved) if item.get("attempt") == attempt), None)
            if current and current.get("text"):
                lines.append(str(current["text"]))
                continue
            result = _workflow_stage_public_result(
                run,
                stage,
                allow_result_summary=not _workflow_status_only(run),
            )
            lines.extend(result or ["已提交，但公开产物中还没有足够内容可作可靠总结。"])
        elif status in {"running", "queued", "validating"}:
            if any(item.get("attempt") == attempt and item.get("text") for item in updates):
                continue
            goal = _workflow_stage_goal(stage)
            lines.append(f"正在核对：{goal}。" if goal else "正在处理，尚未产生可核对的阶段结果。")
        elif status in {"failed", "blocked"}:
            reason = workflow_user_facing_failure_reason(stage)
            lines.append(reason or "这一步尚未按预期完成，流程已暂停。")
        elif status == "waiting_external_job":
            lines.append("正在等待外部任务返回结果；目前没有新的可核对发现，收到结果后再继续。")
        elif status == "review_pending":
            lines.append("已进入审核等待，当前结果尚未获准作为最终结论交付。")
        elif status in {"cancelled", "canceled", "terminated"}:
            lines.append("这一步已停止，已有阶段结果保留；尚未完成的部分不作为结论。")

    update = str(transient_update or "").strip()
    if update:
        lines.extend(["", f"> {update}"])

    status = str(getattr(run, "status", "") or "").strip().lower()
    if status == "completed":
        report = workflow_final_report_text(run)
        lines.extend(["", "## 整体结论"])
        if not report and (getattr(run, "metadata", None) or {}).get("created_from") == "research_pack_reproduction":
            report = "复现流程已完成，未提供公开报告。请在「实验与分支」中查看「原始/复现差异」，核对两次结果。"
        lines.append(report or "流程已经完成，但没有可安全展示的最终报告。")
    return "\n".join(lines).strip()


def workflow_stage_running_narration_text(
    run: WorkflowRun,
    stage_id: str,
    *,
    elapsed_seconds: float = 0,
) -> str:
    """Build a concise start/heartbeat update for a running workflow stage."""

    stage = _workflow_stage_by_id(run, stage_id)
    if stage is None or str(getattr(stage, "status", "") or "").strip().lower() != "running":
        return ""
    position, total = _workflow_stage_position(run, stage_id)
    progress = f"（第 {position}/{total} 步）" if position and total else ""
    elapsed = max(0, float(elapsed_seconds or 0))
    if elapsed >= 15:
        text = (
            f"“{_workflow_stage_name(stage)}”仍在处理中{progress}，"
            f"已经运行{_workflow_elapsed_text(elapsed)}。\n\n"
            "目前还没有新的已提交结果，不需要你操作；有结果后我会马上同步。"
        )
        return text
    lines = [f"我开始处理“{_workflow_stage_name(stage)}”{progress}。"]
    goal = _workflow_stage_goal(stage)
    if goal:
        lines.extend(["", f"这一步会核对：{goal}。"])
    lines.extend(
        ["", (
            "这一步完成后会自动继续，结束时统一给出结论。"
            if _workflow_status_only(run)
            else "这一步完成后，我会先把结果摘要发到这里，再继续下一步。"
        )]
    )
    return "\n".join(lines).strip()


def workflow_stage_retry_narration_text(
    run: WorkflowRun,
    stage_id: str,
    *,
    retry_attempt: int,
    total_attempts: int,
    error_text: str = "",
) -> str:
    """Explain an automatic retry without exposing workflow implementation noise."""

    stage = _workflow_stage_by_id(run, stage_id)
    if stage is None:
        return ""
    current_attempt = max(2, int(retry_attempt or 0) + 1)
    attempts = max(current_attempt, int(total_attempts or 0))
    lines = [
        f"“{_workflow_stage_name(stage)}”刚才遇到一个临时问题，"
        f"我正在自动重试（第 {current_attempt}/{attempts} 次尝试）。",
    ]
    normalized_error = workflow_user_facing_error_text(str(error_text or ""))
    if normalized_error:
        lines.extend(["", f"刚才的问题：{workflow_text_excerpt(normalized_error, max_chars=500)}"])
    lines.extend(["", "现在不需要你重新提交；如果重试仍然失败，我会把原因和可选操作告诉你。"])
    return "\n".join(lines).strip()


def workflow_stage_narration_text(run: WorkflowRun, stage_id: str) -> str:
    """Build a conversational main-chat update for one committed stage."""

    stage = _workflow_stage_by_id(run, stage_id)
    if stage is None or str(getattr(stage, "status", "") or "").strip().lower() != "committed":
        return ""

    lines = [f"“{_workflow_stage_name(stage)}”已完成。"]
    public_result = _workflow_stage_public_result(
        run,
        stage,
        allow_result_summary=not _workflow_status_only(run),
    )
    lines.extend(["", *public_result] if public_result else ["", "这一步已经提交，但公开结果里还没有足够内容可作可靠解释；我不会用数量或内部回执冒充进展。"])

    status = str(getattr(run, "status", "") or "").strip().lower()
    if status in {"blocked", "failed", "error"}:
        lines.extend(
            [
                "",
                "这里还有需要确认或补充的内容，我先暂停继续推进，具体原因会在下一条消息中说明。",
            ]
        )
        return "\n".join(lines).strip()

    next_stage = _workflow_stage_by_id(
        run,
        str(getattr(run, "current_stage_id", "") or "").strip(),
    )
    if next_stage is not None and str(getattr(next_stage, "status", "") or "").strip().lower() == "pending":
        next_goal = _workflow_stage_goal(next_stage)
        if next_goal:
            lines.extend(["", f"接下来会{next_goal}，以判断前面的结论能否继续保留。"])
        else:
            lines.extend(["", f"接下来我会继续“{_workflow_stage_name(next_stage)}”。"])
    elif status == "completed":
        lines.extend(["", "所有步骤都已完成，我正在整理最终结果。"])

    return "\n".join(lines).strip()


def workflow_main_tab_message_text(run: WorkflowRun) -> str:
    run_id = str(getattr(run, "run_id", "") or "").strip()
    if not run_id:
        return ""

    status = str(getattr(run, "status", "") or "").strip().lower()
    status_label = workflow_stage_status_label(status)
    stage = workflow_relevant_stage(run)
    stage_display = workflow_stage_display(stage)
    stage_summary = str(getattr(stage, "result_summary", "") or "").strip() if stage else ""
    if _workflow_status_only(run):
        stage_summary = ""
    metadata = dict(getattr(run, "metadata", {}) or {})

    if status == "completed":
        report = workflow_final_report_text(run)
        if report:
            return workflow_user_answer_text(run, report)
        lines = ["所有步骤都已完成。"]
        summary_lines = workflow_recent_stage_summary_lines(run)
        if summary_lines:
            lines.extend(["", "阶段摘要：", *summary_lines])
        return "\n".join(lines).strip()

    if status in {"blocked", "failed", "error", "terminated", "cancelled", "canceled"}:
        lines = [f"处理暂时{status_label}。"]
        if stage_display:
            lines.append(f"停在：{stage_display}")
        reason = (
            workflow_user_facing_failure_reason(stage)
            or workflow_user_facing_error_text(str(metadata.get("termination_reason") or ""))
            or workflow_user_facing_error_text(str(metadata.get("cancel_reason") or ""))
        )
        if reason:
            lines.extend(["", f"原因：{workflow_text_excerpt(reason, max_chars=1200)}"])
        if stage and status in {"blocked", "failed", "error"}:
            from ..workflow.diagnostics import workflow_diagnostic
            diagnostic = workflow_diagnostic(stage.last_error, stage.validation_report, review_decision=str(stage.metadata.get("review_decision") or ""))
            # 使用结构化分类解释失败，不让模型根据原始异常猜测责任归属。
            lines = [f"处理暂时{status_label}。", f"问题类型：{diagnostic['title']}"]
            if stage_display:
                lines.append(f"停在：{stage_display}")
            lines.extend(["", diagnostic["message"], f"处理建议：{diagnostic['suggestion']}"])
            if reason:
                lines.append(f"具体情况：{workflow_text_excerpt(reason, max_chars=1200)}")
            completed = [s.label or s.stage_id for s in run.stage_states if s.committed_result or s.result_summary or s.artifact_refs]
            if completed or stage.draft_result:
                lines.append("已有结果已保留，可在运行详情查看；未通过校验的阶段输出保留为草稿。")
                if completed:
                    lines.append("可查看结果的阶段：" + "、".join(completed))
        if stage_summary and stage_summary != reason:
            lines.extend(["", f"阶段摘要：{workflow_text_excerpt(stage_summary, max_chars=1600)}"])
        lines.append("")
        lines.append("你可以直接在这里补充信息或给出调整意见；完整过程仍可在运行详情中查看。")
        return "\n".join(lines).strip()

    waiting_statuses = set(getattr(workflow_runtime, "WORKFLOW_WAITING_STAGE_STATUSES", set()) or set())
    if status in waiting_statuses:
        lines = ["当前步骤已经提交后台处理，现在正在等待结果或审核。"]
        if stage_display:
            lines.append(f"正在处理：{stage_display}")
        if stage_summary:
            lines.extend(["", f"目前进展：{workflow_text_excerpt(stage_summary, max_chars=1600)}"])
        lines.append("")
        lines.append("条件满足后我会继续下一步，并在这里同步结果。")
        return "\n".join(lines).strip()

    lines = [f"这一轮处理已经推进完成，当前状态：{status_label}。"]
    if stage_display:
        lines.append(f"接下来：{stage_display}")
    summary_lines = workflow_recent_stage_summary_lines(run)
    if summary_lines:
        lines.extend(["", "最近阶段摘要：", *summary_lines])
    lines.append("")
    lines.append("我会从这里继续处理；完整工具过程仍可在运行详情和 subagent 面板查看。")
    return "\n".join(lines).strip()


def workflow_parent_message_matches_run(message: Any, run_id: str) -> bool:
    if str(getattr(message, "role", "") or "") != "assistant":
        return False
    content = str(getattr(message, "content", "") or "")
    if not run_id or run_id not in content:
        return False
    markers = (
        "已按 workflow 接管这次任务",
        "已接管为 workflow 运行",
        "工作流",
    )
    return any(marker in content for marker in markers)
