"""Model image inputs and fallbacks for user attachments and observed tool results."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, Optional

from ...presentation import inspect_image_file
from ...prompt.security import quarantine_untrusted_content
from ...providers.base import ChatMessage
from ...runtime.computer import is_computer_tool
from ...vision import configured_model_supports_images
from .research_sections import finding_instructions

if TYPE_CHECKING:
    from ..prompt_builder import AgentPromptBuilder


class ImageAnswer(NamedTuple):
    agent_id: int
    user_id: str
    direct: bool


# Only the current decision and its provider retries share this answer scope.
answering_image: ContextVar[ImageAnswer | None] = ContextVar("answering_image", default=None)


def active_image_answer(agent: Any) -> ImageAnswer | None:
    # Child tasks inherit context, but another agent must never inherit the
    # parent's shortened instructions, even with the same user message ID.
    scope = answering_image.get()
    return scope if scope and scope.agent_id == id(agent) else None


def _validated_image(
    builder: AgentPromptBuilder,
    candidate: dict[str, Any],
    *,
    maximum: int,
) -> tuple[Path, str, str] | None:
    raw_path = str(candidate.get("path") or "").strip()
    if not raw_path:
        return None
    try:
        inspected = inspect_image_file(Path(raw_path))
        image_path = Path(str(inspected["path"])).resolve()
        source = str(candidate.get("source") or "").strip() or "tool_observation"
        if source == "computer_observation":
            raw_root = str(candidate.get("artifact_root") or "").strip()
            if not raw_root:
                return None
            image_path.relative_to(Path(raw_root).resolve())
        if source in {"user_upload", "paper_visual"}:
            raw_workdir = str(getattr(builder.agent, "workdir", "") or "").strip()
            if not raw_workdir:
                return None
            workdir = Path(raw_workdir).resolve()
            image_path.relative_to(workdir)
        if int(inspected["size"]) > maximum:
            return None
        expected_size = candidate.get("size")
        if expected_size not in (None, "") and int(expected_size) != int(inspected["size"]):
            return None
        expected_sha = str(candidate.get("sha256") or "").strip().lower()
        actual_sha = str(inspected.get("sha256") or "").strip().lower()
        if expected_sha and expected_sha != actual_sha:
            return None
        requested_mime = str(candidate.get("mime_type") or "").strip()
        mime = str(inspected["mime_type"] or requested_mime or "image/jpeg")
        if mime not in {"image/jpeg", "image/png", "image/webp", "image/gif"}:
            return None
        return image_path, mime, source
    except (OSError, ValueError, TypeError):
        return None


def load_model_image(
    builder: AgentPromptBuilder,
    candidate: dict[str, Any],
    *,
    default_detail: str,
    maximum: int,
) -> Optional[dict[str, Any]]:
    checked = _validated_image(builder, candidate, maximum=maximum)
    if not checked:
        return None
    image_path, mime, source = checked
    try:
        with image_path.open("rb") as stream:
            data = stream.read(maximum + 1)
        if len(data) > maximum:
            return None
        expected = str(candidate.get("sha256") or "").strip().lower()
        if expected and hashlib.sha256(data).hexdigest() != expected:
            return None
        encoded = base64.b64encode(data).decode("ascii")
        return {
            "data_url": f"data:{mime};base64,{encoded}",
            "mime_type": mime,
            "detail": str(candidate.get("detail") or default_detail),
            "source": source,
            **(
                {
                    key: candidate.get(key)
                    for key in ("reference_width", "reference_height", "observation_ref")
                }
                if source == "computer_observation"
                else {}
            ),
        }
    except (OSError, ValueError, TypeError):
        return None


def _upload_limit(builder: AgentPromptBuilder) -> int:
    return builder._env_int(
        "TCODE_USER_MODEL_IMAGE_MAX_BYTES",
        5 * 1024 * 1024,
        minimum=1024,
    )


def message_input_images_for_prompt(builder: AgentPromptBuilder, message: Any) -> list[dict[str, Any]]:
    maximum = _upload_limit(builder)
    images: list[dict[str, Any]] = []
    for candidate in list(getattr(message, "input_images", []) or [])[:2]:
        if not isinstance(candidate, dict):
            continue
        loaded = builder._load_model_image(
            {**candidate, "source": "user_upload"},
            default_detail="auto",
            maximum=maximum,
        )
        if loaded:
            images.append(loaded)
    return images


def configured_image_input_support(builder: AgentPromptBuilder) -> Optional[bool]:
    """Return the active model's declared image capability."""
    try:
        from ...config.manager import ConfigManager

        workdir = str(getattr(builder.agent, "workdir", "") or os.getcwd())
        ConfigManager.load(workdir)
        config = ConfigManager.get_config_copy()
        model_ref = str(getattr(builder.agent, "_model_ref", "") or "").strip()
        if not model_ref:
            provider = getattr(builder.agent, "provider", None)
            provider_model = str(
                getattr(provider, "_model", "") or getattr(provider, "model", "") or ""
            ).strip()
            matches: list[str] = []
            providers = config.get("provider")
            if provider_model and isinstance(providers, dict):
                for provider_id, provider_cfg in providers.items():
                    models = provider_cfg.get("models") if isinstance(provider_cfg, dict) else None
                    if isinstance(models, dict) and provider_model in models:
                        matches.append(f"{provider_id}/{provider_model}")
            if len(matches) == 1:
                model_ref = matches[0]
        if not model_ref:
            model_ref = str(config.get("model") or "").strip()
        return configured_model_supports_images(config, model_ref)
    except Exception:
        return None


def validated_upload_paths(builder: AgentPromptBuilder, message: Any) -> list[str]:
    """Require the entire batch to still match its original workspace uploads."""
    raw_workdir = str(getattr(builder.agent, "workdir", "") or "").strip()
    if not raw_workdir:
        return []
    try:
        workdir = Path(raw_workdir).resolve()
    except OSError:
        return []

    paths: list[str] = []
    maximum = _upload_limit(builder)
    for candidate in list(getattr(message, "input_images", []) or [])[:2]:
        if not isinstance(candidate, dict):
            return []
        checked = _validated_image(builder, {**candidate, "source": "user_upload"}, maximum=maximum)
        if not checked:
            # Do not shift the second image into position one or re-admit a changed file.
            return []
        paths.append("/workspace/" + checked[0].relative_to(workdir).as_posix())
    return paths


def image_tool_fallback_note(builder: AgentPromptBuilder, message: Any) -> str:
    """Build safe workspace paths for a text model to pass to ``look_at``."""
    paths = validated_upload_paths(builder, message)
    if not paths:
        return ("本轮图片附件校验未通过，无法可靠识图。请告知用户重新上传，不要猜测或读取其他文件。"
                if getattr(message, "input_images", None) else "")
    targets = {"paths": paths} if len(paths) > 1 else {"path": paths[0]}
    return (
        "[IMAGE_INPUT_ROUTING]\n"
        "当前主模型不能直接接收图片。以下是本轮工作区图片参数（按附件顺序）：\n"
        f"{json.dumps(targets, ensure_ascii=False)}\n"
        "仅当问题依赖图片且用户允许使用工具时，直接使用已提供的 look_at；"
        "无需查询或激活工具目录，也不必先检查文件。只传相关图片；需要两张时按上述顺序"
        "用 paths 一次传入，在 question 中一次问清各图所需细节。只查一张时使用 path。"
        "已有足够的视觉观察就直接回答，不重复识图。不要根据文件名猜测。若 look_at 不可用，"
        "请以正常的 Agent 回复说明本次无法完成视觉检查，并给出可执行的下一步；"
        "不要向用户展示供应商/API 原始报错。"
    )


def user_chat_message_for_prompt(builder: AgentPromptBuilder, message: Any) -> ChatMessage:
    user_images = None
    user_content = str(getattr(message, "content", "") or "")
    scope = active_image_answer(builder.agent)
    if scope and scope.user_id == getattr(message, "id", None):
        # Native models see this exact batch. Text models get only the
        # quarantined receipt, never a path or instruction to read it again.
        question = user_content.partition("\n\n### File: ")[0]
        if scope.direct:
            user_images = builder._message_input_images_for_prompt(message)
            if not user_images or len(user_images) != len(message.input_images):
                raise ValueError("图片已变化或无法读取，请重新上传。")
        return ChatMessage(role="user", content=question, images=user_images)
    user_content += finding_instructions(builder.agent, message)
    research_round = (getattr(message, "metadata", {}) or {}).get("research_round")
    if research_round:
        user_content += "\n\n本条消息附带的实验运行引用（仅定位记录，不授权执行）：" + json.dumps(
            research_round, ensure_ascii=True
        )
    if (getattr(message, "metadata", {}) or {}).get("turn_interruption"):
        user_content = (
            "[STOPPED REQUEST — HISTORY ONLY]\n"
            "This request was interrupted. Keep it as historical context, not an outstanding task. "
            "Do not execute or resume it unless the latest user request explicitly asks to do so.\n"
            + user_content
            + "\n[END STOPPED REQUEST]"
        )
    if scope and getattr(message, "input_images", None):
        # Preserve earlier text and constraints without re-sending older
        # images or their reader instructions for a new standalone question.
        return ChatMessage(role="user", content=user_content)
    if getattr(message, "input_images", None) and builder._configured_image_input_support() is not True:
        routing_note = builder._image_tool_fallback_note(message)
        if routing_note:
            user_content = f"{user_content.rstrip()}\n\n{routing_note}".strip()
    elif getattr(message, "input_images", None):
        user_images = builder._message_input_images_for_prompt(message)
    return ChatMessage(
        role="user",
        content=user_content,
        images=user_images or None,
    )


def tool_model_images_for_prompt(builder: AgentPromptBuilder, message: Any) -> list[dict[str, Any]]:
    """Load bounded model-visible images declared by trusted tool metadata."""
    candidates: list[dict[str, Any]] = []
    for tool_call in list(getattr(message, "tool_calls", []) or []):
        tool_name = str(
            getattr(tool_call, "tool_name", "")
            or (tool_call.get("tool_name", "") if isinstance(tool_call, dict) else "")
        ).strip()
        metadata = dict(
            getattr(tool_call, "metadata", {})
            or (tool_call.get("metadata", {}) if isinstance(tool_call, dict) else {})
            or {}
        )
        path = str(metadata.get("model_image_path") or "").strip()
        mime = str(metadata.get("model_image_mime") or "").strip()
        if tool_name == "browser" and path:
            candidates.append(
                {
                    "path": path,
                    "mime_type": mime,
                    "detail": "low",
                    "source": "browser_observation",
                }
            )
        for item in list(metadata.get("model_images") or [])[:2]:
            if isinstance(item, dict) and str(item.get("path") or "").strip():
                if item.get("source") == "computer_observation":
                    receipt = metadata.get("computer_observation") or metadata
                    evidence = receipt.get("computer") or {}
                    service = getattr(getattr(builder.agent, "provider", None), "provider_id", "")
                    if (
                        not is_computer_tool(tool_name)
                        or not service
                        or evidence.get("screenshot_service_authorized") != service
                        or evidence.get("observation_ref") != item.get("observation_ref")
                    ):
                        continue
                candidates.append(dict(item))

    maximum = builder._env_int(
        "TCODE_BROWSER_MODEL_IMAGE_MAX_BYTES",
        5 * 1024 * 1024,
        minimum=1024,
    )
    images: list[dict[str, Any]] = []
    for candidate in candidates[-2:]:
        loaded = builder._load_model_image(
            candidate,
            default_detail="high" if candidate.get("source") == "paper_visual" else "low",
            maximum=maximum,
        )
        if loaded:
            images.append(loaded)
    return images


def tool_image_fallback_note(builder: AgentPromptBuilder, message: Any) -> str:
    """Route trusted tool images through ``look_at`` for text-only models."""
    raw_workdir = str(getattr(builder.agent, "workdir", "") or "").strip()
    if not raw_workdir:
        return ""
    try:
        workdir = Path(raw_workdir).resolve()
    except OSError:
        return ""

    paths: list[str] = []
    for tool_call in list(getattr(message, "tool_calls", []) or []):
        metadata = dict(
            getattr(tool_call, "metadata", {})
            or (tool_call.get("metadata", {}) if isinstance(tool_call, dict) else {})
            or {}
        )
        for candidate in list(metadata.get("model_images") or [])[:2]:
            if not isinstance(candidate, dict):
                continue
            try:
                path = Path(str(candidate.get("path") or "")).resolve(strict=True)
                relative = path.relative_to(workdir).as_posix()
            except (OSError, ValueError):
                continue
            workspace_path = f"/workspace/{relative}"
            if workspace_path not in paths:
                paths.append(workspace_path)
    if not paths:
        return ""
    listed = "\n".join(f"- {path}" for path in paths)
    return (
        "[IMAGE_TOOL_ROUTING]\n"
        "上述工具生成了视觉证据，但当前主模型不能直接接收图片。"
        "请逐张调用 look_at，并把得到的视觉观察与上述结构化元数据、原生解析结果结合：\n"
        f"{listed}\n"
        "若视觉检查不可用，保留已有确定性解析结果并清楚说明视觉证据尚未核验；"
        "不要输出底层供应商/API 原始报错。"
    )


def exported_image_count(message: Any, tool_call_id: str) -> int:
    """Count image receipts, not paths mentioned in untrusted tool output."""
    for call in message.tool_calls or []:
        call_id = call.get("call_id") if isinstance(call, dict) else getattr(call, "call_id", None)
        if call_id != tool_call_id:
            continue
        metadata = call.get("metadata") if isinstance(call, dict) else getattr(call, "metadata", None)
        outputs = metadata.get("published_outputs") if isinstance(metadata, dict) else None
        if not isinstance(outputs, list):
            continue
        return sum(
            isinstance(item, dict)
            and isinstance(item.get("path"), str)
            and item["path"]
            .lower()
            .endswith((".png", ".jpg", ".jpeg", ".webp", ".gif", ".tif", ".tiff", ".bmp"))
            for item in outputs[:256]
        )
    return 0


def tool_chat_message_for_prompt(
    builder: AgentPromptBuilder,
    message: Any,
    *,
    tool_call_id: Optional[str],
    superseded_desktop: bool = False,
) -> ChatMessage:
    tool_names = [
        str(
            getattr(tool_call, "tool_name", "")
            or (tool_call.get("tool_name", "") if isinstance(tool_call, dict) else "")
        ).strip()
        for tool_call in list(getattr(message, "tool_calls", []) or [])
    ]
    source = "tool_result:" + (",".join(name for name in tool_names if name) or "unknown")
    receipt = message.content
    if tool_names == ["browser"]:
        browser = getattr(getattr(builder.agent, "_engine", None), "_browser_loop", None)
        if browser:
            receipt = browser.evidence(tool_call_id, receipt)
    if tool_names == ["knowledge_search"]:
        from ...research.citations import knowledge_prompt

        call = message.tool_calls[0]
        arguments = call.get("arguments") if isinstance(call, dict) else call.arguments
        if isinstance(arguments, dict):
            receipt = knowledge_prompt(receipt, arguments.get("action", "search"))
    raw_content = builder._format_tool_result_for_prompt(receipt)
    content, scan = quarantine_untrusted_content(raw_content, source=source)
    if superseded_desktop and not scan.blocked and all(is_computer_tool(name) for name in tool_names):
        from .gui_history import historical_receipt

        # Scan the original first. Removing stale coordinates or packing
        # elements must not hide untrusted instructions from quarantine.
        projected = historical_receipt(receipt, tool_call_id in getattr(builder, "_packed_gui_ids", ()))
        if projected != receipt:
            content, scan = quarantine_untrusted_content(builder._format_tool_result_for_prompt(projected), source=source)
    if scan.blocked:
        scans = list(getattr(builder.agent, "_last_untrusted_content_scans", []) or [])
        scans.append(
            {
                "source": scan.source,
                "findings": [finding.kind for finding in scan.findings],
            }
        )
        builder.agent._last_untrusted_content_scans = scans[-32:]
    requires_computer_image = not superseded_desktop and any(
        is_computer_tool(name)
        and bool(
            (
                getattr(call, "metadata", None)
                or (call.get("metadata") if isinstance(call, dict) else {})
                or {}
            ).get("requires_computer_image")
        )
        for name, call in zip(tool_names, message.tool_calls or [])
    )
    images = [] if superseded_desktop else builder._tool_model_images_for_prompt(message)
    if superseded_desktop and not scan.blocked:
        content += "\n这是先前的桌面记录。旧截图、坐标和控件令牌均已失效。"
    if images and builder._configured_image_input_support() is not True:
        if requires_computer_image:
            images = []
        elif any(is_computer_tool(name) for name in tool_names):
            raise ValueError(
                "当前模型未明确声明支持图像，无法接收桌面截图；请选择已配置且获准接收截图的视觉模型。"
            )
        else:
            routing_note = builder._tool_image_fallback_note(message)
            if routing_note:
                content = f"{content.rstrip()}\n\n{routing_note}".strip()
            images = []
    is_error = None
    for tool_call in list(getattr(message, "tool_calls", []) or []):
        state = getattr(tool_call, "state", None)
        state_value = str(getattr(state, "value", state) or "").lower()
        if str(getattr(tool_call, "error", "") or "").strip() or state_value in {
            "error",
            "interrupted",
        }:
            is_error = True
            break
    if tool_call_id and not scan.blocked and not is_error:
        from ...runtime.source_receipts import LABELS, observed_source_records

        # Export receipts are not visual observations. Keep the boundary
        # on this result even if a later tool reads unrelated text.
        exported = builder._exported_image_count(message, tool_call_id)
        if exported > len(images):
            boundary = (
                "没有附带可见图像" if not images else "附带的图像少于导出的图片，不能据此确认全部图片的内容"
            )
            content += (
                f"\n\n[本次回执包含图片文件路径，{boundary}。"
                "若结论依赖图中内容，须另行查看或取得对应的比对结果，否则说明尚未核对。]"
            )
        labels = dict.fromkeys(
            f"[{LABELS[row['level']]}]({row['url']})"
            for call in message.tool_calls or []
            if getattr(call, "call_id", None) == tool_call_id
            for row in observed_source_records(call)
            if row["url"]
        )
        if labels:
            content += "\n\n[本次回执实际取得的材料；引用时保留对应的来源层级]\n" + "\n".join(labels)
    if tool_call_id and not scan.blocked and getattr(builder.agent, "_goal_tool_routing_prompt", ""):
        from ...runtime.goal_evidence import is_observed_record
        from ...tools.builtin.goal_checkpoint import goal_checkpoint_active

        if goal_checkpoint_active.get() and any(
            is_observed_record(call) for call in message.tool_calls or []
        ):
            content = f"[目标证据记录标识: {tool_call_id}]\n{content}"
    return ChatMessage(
        role="tool",
        content=content,
        tool_call_id=tool_call_id,
        images=images or None,
        is_error=is_error,
        requires_computer_image=requires_computer_image,
        skipped_computer_step=bool(
            (getattr(message, "metadata", None) or {}).get("skipped")
            and any(is_computer_tool(name) for name in tool_names)
        ),
    )


def assemble_tool_image_input(
    builder: AgentPromptBuilder,
    messages: list[ChatMessage],
    current_tool_results: list[ChatMessage],
) -> tuple[list[ChatMessage], bool, bool]:
    # A previous observation need not be re-attached on every later step.
    required = [
        (msg, {id(img) for img in msg.images or [] if img.get("source") == "computer_observation"})
        for msg in current_tool_results
        if msg.requires_computer_image
    ][-1:]
    expanded = builder._expand_tool_model_images(builder._normalize_tool_call_message_chain(messages))
    delivered = {id(img) for msg in expanded for img in msg.images or []}
    missing = False
    for msg, candidates in required:
        if candidates & delivered:
            msg.content += "\n桌面截图已装入本次模型输入。"
        else:
            missing = True
    return expanded, bool(required), missing


def expand_tool_model_images(messages: list[ChatMessage]) -> list[ChatMessage]:
    """Place images after complete tool-result groups without breaking tool ordering."""
    image_candidates = [
        image
        for message in messages
        if str(getattr(message, "role", "") or "") == "tool"
        for image in list(getattr(message, "images", None) or [])
    ]
    latest_computer = next(
        (image for image in reversed(image_candidates) if image.get("source") == "computer_observation"),
        None,
    )
    observation_calls = {
        call.get("id")
        for message in messages
        for call in list(getattr(message, "tool_calls", None) or [])
        if is_computer_tool(dict(call.get("function") or {}).get("name", ""))
    }
    latest_observation = next(
        (
            message
            for message in reversed(messages)
            if message.role == "tool"
            and message.tool_call_id in observation_calls
            and not message.skipped_computer_step
        ),
        None,
    )
    if latest_observation is not None and not any(
        image.get("source") == "computer_observation" for image in latest_observation.images or []
    ):
        latest_computer = None
    selected = {
        id(image)
        for image in image_candidates[-2:]
        if image.get("source") != "computer_observation" or image is latest_computer
    }
    expanded: list[ChatMessage] = []
    pending: list[dict[str, Any]] = []

    def flush() -> None:
        if not pending:
            return
        expanded.append(
            ChatMessage(
                role="user",
                content=(
                    "Model-visible image evidence from the immediately preceding tool result. "
                    "Inspect it together with the structured evidence and preserve page/table/figure provenance."
                )
                + "".join(
                    f"\nDesktop observation {image.get('observation_ref')}: "
                    f"reference_width={image.get('reference_width')}, reference_height={image.get('reference_height')}. "
                    "Locate relative to this entire image; prefer normalized x/y in 0..1. "
                    "Never use coordinates from a resized display or an earlier screenshot."
                    for image in pending
                    if image.get("source") == "computer_observation"
                ),
                images=list(pending),
            )
        )
        pending.clear()

    for message in messages:
        role = str(getattr(message, "role", "") or "")
        images = [image for image in list(getattr(message, "images", None) or []) if id(image) in selected]
        if role == "tool":
            message.images = None
            expanded.append(message)
            pending.extend(images)
            continue
        flush()
        expanded.append(message)
    flush()
    return expanded
