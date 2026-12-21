"""Turn-level verification planning.

The planner has one deliberately small job: decide whether a turn needs formal
verification and compile the corresponding :class:`OutcomeContract`.  It never
executes the task and it never decides whether the result passed.

Planning is conservative.  Explicit workflow/API contracts always win.  Automatic
planning is limited to facts that the host can identify without asking a model to
guess: structured output requirements and explicit workspace file mutation targets.
Everything else falls back to a non-enforcing legacy contract.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

from ..providers.base import ChatMessage
from ..runtime.async_completion import async_continuation_identifier
from ..runtime.verification import parse_verification_object, verification_chat
from .outcome_contract import OutcomeContract, _message_requests_json

_MUTATION_WORDS = re.compile(
    r"(?:修改|更新|编辑|重写|写入|写进|修正|写(?=\s|`|到|成|入)|创建|新建|生成|保存|落地|实现|修复|"
    # The global scan sees the filename. The per-candidate prefix ends just before it.
    r"输出(?:到|至|为)(?=\s*(?:$|[`《]?[^\s，、。；;：:<>《》]+\.[a-z0-9][a-z0-9._-]{0,15}(?![a-z0-9_.-])))|"
    r"(?<![A-Za-z0-9_])(?:modify|update|edit|rewrite|write|create|generate|save|"
    r"implement|fix)(?![A-Za-z0-9_]))",
    re.IGNORECASE,
)
_MARKDOWN_LINK = re.compile(r"\[[^\]]*\]\((?P<target>[^)]+)\)")
_CODE_SPAN = re.compile(r"`(?P<target>[^`]+)`")
_BOOK_TITLE_FILE = re.compile(r"《(?P<target>[^《》\r\n]+\.[A-Za-z0-9][A-Za-z0-9._-]{0,15})》")
_ATTACHMENT_BLOCK = re.compile(
    r"(?mi)^[ \t]*#{1,6}[ \t]+File:(?P<name>[^\r\n]*)"
    r"(?:\r?\n[ \t]*Path:(?P<path>[^\r\n]*))?"
)
_RESOURCE_CONTEXT_BLOCK = re.compile(r"(?ms)^# Resource Context\n.*?(?=^# |\Z)")
_SOURCE_IDENTIFIER = re.compile(
    r"(?:\b[a-z][a-z0-9+.-]*://|(?<![\w./])10\.\d{4,9}/)"
    r"[^\s，、。；！？<>\"'`\]\[(){}]+",
    re.IGNORECASE,
)
_WORKSPACE_DOWNLOAD = re.compile(
    r"(?:(?:保存|下载[^，。！？；\n]{0,160}?)(?:到|至|在)|\b(?:save|download)\b[^\n!?;]{0,160}?\b(?:to|in|into)\b)"
    r"\s*(?:(?:当前|本地|这个|本)\s*)?(?:工作区|\b(?:(?:the|current|this)\s+){0,2}workspace\b)",
    re.IGNORECASE,
)
_BARE_FILE = re.compile(
    r"(?P<target>(?:\.\.?/|/)?(?:[^\s，、。；;：:()\[\]{}<>《》]+/)*"
    r"[^\s，、。；;：:()\[\]{}<>《》/]+\.[A-Za-z0-9][A-Za-z0-9._-]{0,15}"
    r"(?::\d+(?::\d+)?)?)(?![A-Za-z0-9_.-])"
)
_NEGATED_MUTATION = re.compile(r"(?:不要|不能|不得|无需|不必|禁止|勿|do\s+not\b|don't\b|without\b)[^。；;！!？?\n]{0,48}$", re.IGNORECASE)
_ATTRIBUTIVE_MUTATION = re.compile(r"(?:完成|出来|好)?(?:了|过)?的")
_LINE_SUFFIX = re.compile(r":\d+(?::\d+)?$")
_INPUT_WORDS = re.compile(r"输入|只读|读取|先读|阅读|读回|核对|对照|打开|(?<![A-Za-z])(?:read|inspect|open)(?![A-Za-z])", re.IGNORECASE)
_COMPLEX_TASK_WORDS = re.compile(
    r"(?:调研|研究|分析|比较|评估|规划|设计|实现|开发|修复|排查|测试|运行|执行|"
    r"下载|克隆|拉取|\bclone\b|\bdownload\b|生成报告|生成方案|工作流|workflow|research|analy[sz]e|compare|evaluate|plan|"
    r"design|implement|develop|debug|test|execute|investigate)",
    re.IGNORECASE,
)
_HIGH_RISK_WORDS = re.compile(
    r"(?:删除|清空|覆盖|发布|部署|发送|付款|转账|授权|生产环境|不可逆|"
    r"delete|purge|overwrite|publish|deploy|send|payment|transfer|authorize|production)",
    re.IGNORECASE,
)
# Explicit read-only file constraints are common in delegation briefs.
# Recognize only a complete prohibition, not a wide window after "don't":
# a later positive action in the same request must still trigger the floor.
_PROHIBITED_FILE_MUTATION = re.compile(
    r"(?:不得|不要|禁止|不允许|严禁|切勿)\s*"
    r"(?:(?:修改|新建|创建|写入|编辑|移动|删除|覆盖)\s*(?:、|或|和|及|以及)\s*)*"
    r"(?:修改|新建|创建|写入|编辑|移动|删除|覆盖)\s*(?:任何|任意|原始?|已有|现有|其他|其它|本地)?文件"
    r"(?=[，。；！、,.!; \t\n]|$)|"
    r"\b(?:do not|don't|never|must not)\s+"
    r"(?:(?:modify|create|write|edit|move|delete|overwrite)(?:,?\s+(?:or |and )?))*"
    r"(?:modify|create|write|edit|move|delete|overwrite)\s+(?:any |existing |other |local )?files?\b(?=[.,!;\s]|$)",
    re.IGNORECASE,
)


_PRE_RELEASE_REVIEW = re.compile(
    r"发布前(?:的)?(?:代码|质量|上线)?(?:审查|审核|评审|检查|复核)"
    r"|\bpre-(?:deployment|release) (?:code )?(?:review|audit|check)\b", re.I,
)


def _requests_high_risk_action(text: str) -> bool:
    # A review milestone alone is not permission to publish. Preserve any
    # separate request to deploy, send or otherwise affect external state.
    return bool(_HIGH_RISK_WORDS.search(_PROHIBITED_FILE_MUTATION.sub("", _PRE_RELEASE_REVIEW.sub("", text))))


_DELIVERY_LINK = re.compile(
    r"文件链接|下载链接|产物链接|可打开的[^。；;]{0,20}链接|"
    r"可(?:直接)?(?:点击)?(?:打开|预览|下载)的(?:文件|附件|产物)|"
    r"\b(?:download|file|artifact) link\b|\blink to (?:the )?(?:file|artifact|result)\b", re.IGNORECASE,
)
_EXPLICIT_ROOT = re.compile(r"根目录|\b(?:workspace|repository|project|repo) root\b|\broot directory\b", re.IGNORECASE)
_WORKFLOW_WORDS = re.compile(r"(?:workflow|工作流|流程模板|子任务编排)", re.IGNORECASE)
_CLEAR_SIMPLE_CHAT = re.compile(
    r"^(?:(?P<greeting>你好|您好|嗨|谢谢|感谢|再见|(?:hello|hi|thanks|thank\s+you|bye)\b)|"
    r"解释|介绍|什么是|为什么|为何|如何|怎么|怎样|(?:explain|what\s+is|why|how\s+to)\b)",
    re.IGNORECASE,
)
_DIRECT_TRANSFORM = re.compile(
    r"^(?:把|将)?(?:[「“『\"《][^”」』\"》\n]{1,600}[”」』\"》]|(?:这|以下|下面|下)(?:段|句|些|文|面)?(?:文字|文本|话|词语|内容)?)?"
    r"(?:翻译|译成|润色|改写|缩写|改短|转成大写|转成小写)|^(?:translate|rephrase|paraphrase|proofread)\b", re.I,
)
_POLITE_PREFIX = re.compile(
    r"^(?:(?:请问|请|麻烦|帮我|帮忙|简单|简要|简短|用一句话|please\b|briefly\b)\s*)+", re.I,
)
_WORKSPACE = re.compile(
    r"工作区|项目(?:中|里|的|下|代码)|仓库|本地文件|源代码|源码|代码库|目录下|日志文件|现有(?:实现|代码|项目)|"
    r"\b(?:repository|repo|codebase|workspace|project files|source files|source code)\b|"
    r"[\w/-]+\.(?:txt|md|csv|tsv|jsonl?|ya?ml|py|[jt]sx?|log|sql|go|rs|java|cpp)\b", re.I,
)
# Independent facets, not raw length, token count, or a single "complex" verb.
_FACETS = tuple(re.compile(pattern, re.I) for pattern in (
    r"对照|核对|核清|查阅|通读|梳理|逐项|交叉|比对|比较|对比|\b(?:compare|reconcile|cross-check|trace|inspect)\b",
    r"计算|算出|核算|汇总|估算|统计|推导|\b(?:compute|calculate|aggregate|estimate|derive)\b",
    r"排查|分析|审查|评估|诊断|根因|定位|差异|偏差|异常|不对|风险|\b(?:analy[sz]e|debug|review|audit|investigate|risks?|root causes?)\b",
    r"方案|建议|取舍|优化|最优|最划算|决策|优先级|设计|修复|实现|重构|改进|\b(?:fix|implement|refactor|design|optimi[sz]e|recommend\w*|trade-offs?|prioriti[sz]e)\b",
    r"验证|复核|回归|复现|测试用例|补.{0,4}测试|验算|反例|\b(?:verify|validate|regression|reproduce|test cases?)\b",
))
_FOLLOW_ON = re.compile(r"再(?:给|把|做|根据|分析)|然后|最后|据此|根据.{0,12}结果|\b(?:then|based on|followed by)\b", re.I)
_SIMPLE_CALCULATION = re.compile(
    r"(?:请|帮我|算一下|算算|计算|一下|what is|calculate|\s)*"
    r"-?[\d.]+(?:\s*(?:加|减|乘以?|除以?|[+*/×÷−-])\s*-?[\d.]+)+"
    r"(?:是多少|等于多少|是多少呢|[=？?。！.,，\s]|请|只|回复|回答|数字|结果|answer only|the number)*",
    re.I,
)
_SUPPLIED_MATERIAL = re.compile(
    r"(?:只|仅|限)(?:能|可|允许)?(?:使用|根据|依据|参考|看|分析|用|基于|从|按)(?:我|本次|本条|这条)?"
    r"(?:提供|给出|粘贴|贴出|发来|下文|下面|以下|上述|上面|已有|给定|消息|正文|原文|所给|本段|当前对话)|"
    r"(?:禁止|不要|不能|不用|无需|不得|不允许|别)(?:访问|打开|检索|读取|查看|查阅|搜索|用|使用)(?:任何|本地|项目)?(?:工作区|文件|目录|仓库|工具)|"
    r"\b(?:(?:use|from|based on) only (?:the )?(?:following|given|supplied|provided|pasted|inline)|"
    r"(?:do not|don't|without|no) (?:read\w*|open\w*|access\w*|us\w*)? ?(?:any )?(?:files?|tools?|workspace))\b", re.I,
)
_WORKSPACE_REQUEST = re.compile(
    r"工作区(?:中|的|里|下)|(?:通读|查阅|检查|分析|阅读|排查|查看|梳理|核对|审查|对照).{0,22}"
    r"(?:工作区|仓库|项目(?:的|里|中|下)|代码库|代码文件)|"
    r"\b(?:read|inspect|review|audit|analy[sz]e|check)\b.{0,32}\b(?:repository|repo|workspace|codebase)\b", re.I,
)
_LEVEL_RANK = {"V0": 0, "V1": 1, "V2": 2, "V3": 3}
_RISK_RANK = {"low": 0, "medium": 1, "high": 2, "critical": 3}


def work_signals(text: str) -> tuple[str, int, bool, bool]:
    """Share the conservative multi-step fallback with native task routing."""
    # Ignore pasted examples and code when the instruction itself is simple.
    brief = re.split(r"\n\s*\n|^\x60{3}", text.strip(), maxsplit=1, flags=re.M)[0]
    # Quoted terms are often the object of a translation or definition.
    # Keep filenames in scope even if they were quoted by the user.
    actions = re.sub(r'“[^”\n]*”|「[^」\n]*」|『[^』\n]*』|"[^"\n]*"', "", brief)
    facets = sum(bool(pattern.search(actions)) for pattern in _FACETS)
    workspace = bool(_WORKSPACE.search(brief)) and not _SUPPLIED_MATERIAL.search(text)
    return brief, facets, workspace, bool(_FOLLOW_ON.search(actions))


@dataclass(frozen=True, slots=True)
class OutcomePlan:
    """Explainable result of planning one turn."""

    contract: OutcomeContract
    level: str
    source: str
    reason_code: str
    formal_verification: bool
    confidence: float
    targets: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "source": self.source,
            "reason_code": self.reason_code,
            "formal_verification": self.formal_verification,
            "confidence": self.confidence,
            "targets": list(self.targets),
            "contract_id": self.contract.contract_id,
            "contract_version": self.contract.version,
        }


class OutcomeContractPlanner:
    """Build the verification contract before the Agent starts executing."""

    @classmethod
    def plan(
        cls,
        user_message: str,
        *,
        output_format: Optional[dict[str, Any]] = None,
        supplied: Optional[dict[str, Any]] = None,
        workspace_root: Optional[str] = None,
    ) -> OutcomePlan:
        explicit = dict(supplied or {}) if isinstance(supplied, dict) else {}
        if explicit:
            contract = OutcomeContract.compile(
                user_message,
                output_format=output_format,
                supplied=explicit,
            )
            return OutcomePlan(
                contract=contract,
                level=cls._explicit_level(contract),
                source="explicit",
                reason_code="explicit_contract",
                formal_verification=contract.compatibility_mode == "native_v2",
                confidence=1.0,
                targets=cls._contract_targets(contract),
            )

        structured = cls._structured_output_contract(user_message, output_format)
        managed_delivery_targets: list[str] = []
        targets = cls._mutation_targets(user_message, workspace_root, delivery_targets=managed_delivery_targets)
        if targets:
            # A file and a machine-readable reply can both be required. Keep
            # file verification even when the caller supplies a response schema.
            replies, reply_checks = [], []
            if structured is not None and (
                structured.contract.deliverables[0].schema or _message_requests_json(user_message, file_delivery=True)
            ):
                replies = [asdict(d) for d in structured.contract.deliverables]
                reply_checks = [asdict(c) for c in structured.contract.success_criteria]
            baselines = [
                cls._artifact_baseline(path, workspace_root)
                for path in targets
            ]
            content_review = cls._host_minimum_level(user_message) != "V0" or bool(
                re.search(r"审查|复核|\breview\b|\baudit\b", user_message, re.IGNORECASE)
            )
            contract = OutcomeContract.compile(
                user_message,
                output_format=output_format,
                supplied={
                    "schema_version": "tcode.outcome/v2",
                    "required_proof_level": "P2",
                    "semantic_validation": "always",
                    "max_repair_attempts": 2,
                    "deliverables": replies + [{"name": "workspace_file", "kind": "artifact"}],
                    "success_criteria": reply_checks + [
                        {
                            "description": (
                                "Every explicitly requested workspace file was created "
                                "or changed during this turn."
                            ),
                            "verifier_refs": ["artifact_changed"],
                            "expected_artifacts": [
                                {"path": path, "required": True} for path in targets
                            ],
                            "parameters": {"artifact_baselines": baselines},
                        }
                    ] + ([{
                        "description": "The saved file content satisfies the original goal, evidence, scope and review requirements; file existence alone is not content acceptance.",
                        "verifier_refs": ["semantic"],
                        "expected_artifacts": [{"path": path, "required": True} for path in targets],
                    }] if content_review else []),
                    "metadata": {
                        "planning": {
                            "source": "automatic",
                            "reason_code": "explicit_file_mutation_target",
                            "level": "V2",
                            "targets": targets,
                            "managed_delivery_targets": managed_delivery_targets,
                        }
                    },
                },
            )
            return OutcomePlan(
                contract=contract,
                level="V2",
                source="automatic",
                reason_code="explicit_file_mutation_target",
                formal_verification=True,
                confidence=0.95,
                targets=tuple(targets),
            )

        if structured is not None:
            return structured

        if (workspace_root and cls._host_minimum_level(user_message) != "V3"
                and re.search(r"下载|\bdownload\b", user_message, re.IGNORECASE)
                and any(not _NEGATED_MUTATION.search(user_message[max(0, match.start()-64):match.start()])
                        for match in _WORKSPACE_DOWNLOAD.finditer(user_message))):
            reason = "current_workspace_file_delivery"
            contract = OutcomeContract.compile(user_message, supplied={
                "schema_version": "tcode.outcome/v2",
                "required_proof_level": "P2",
                "semantic_validation": "always",
                "deliverables": [{"name": "workspace_file", "kind": "artifact"}],
                "success_criteria": [{
                    "description": "The requested file was delivered into this workspace during this turn.",
                    "verifier_refs": ["artifact_changed", "semantic"],
                    "parameters": {"workspace_root_only": bool(_EXPLICIT_ROOT.search(user_message))},
                }],
                "metadata": {"planning": {"source": "automatic", "reason_code": reason, "level": "V2"}},
            })
            return OutcomePlan(contract, "V2", "automatic", reason, True, 0.95)

        contract = OutcomeContract.compile(
            user_message,
            output_format=output_format,
        )
        return OutcomePlan(
            contract=contract,
            level="V0",
            source="fallback",
            reason_code="no_objective_verification_target",
            formal_verification=False,
            confidence=1.0,
        )

    @classmethod
    async def plan_turn(
        cls,
        user_message: str,
        *,
        output_format: Optional[dict[str, Any]] = None,
        supplied: Optional[dict[str, Any]] = None,
        workspace_root: Optional[str] = None,
        provider: Any = None,
        verification_enabled: bool = True,
        usage_session: Any = None,
    ) -> OutcomePlan:
        """Plan one turn, using a bounded planner Agent only for complex free text."""

        if not verification_enabled:
            return OutcomePlan(
                contract=OutcomeContract.compile(user_message, output_format=output_format, supplied=supplied),
                level="V0", source="user_preference", reason_code="result_verification_disabled",
                formal_verification=False, confidence=1.0,
            )

        if cls._uses_injected_async_result(user_message):
            contract = OutcomeContract.compile(
                user_message,
                supplied={
                    "schema_version": "tcode.outcome/v2",
                    "required_proof_level": "P1",
                    "risk_level": "low",
                    "semantic_validation": "never",
                    "max_repair_attempts": 0,
                    "success_criteria": [
                        {
                            "description": (
                                "The host-recorded asynchronous job completed and its "
                                "returned result passed validation."
                            ),
                            "required": True,
                            "verifier_refs": ["semantic"],
                        }
                    ],
                    "metadata": {
                        "planning": {
                            "source": "automatic",
                            "reason_code": "async_result_continuation",
                            "level": "V1",
                            "requires_trusted_async_receipt": True,
                        }
                    },
                },
            )
            return OutcomePlan(
                contract=contract,
                level="V1",
                source="automatic",
                reason_code="async_result_continuation",
                formal_verification=True,
                confidence=1.0,
            )

        deterministic = cls.plan(
            user_message,
            output_format=output_format,
            supplied=supplied,
            workspace_root=workspace_root,
        )
        if deterministic.source != "fallback":
            return deterministic

        minimum_level = cls._host_minimum_level(user_message)
        if minimum_level == "V0" and cls._clearly_simple_chat(user_message):
            return deterministic

        decision = (
            await cls._ask_planner_agent(user_message, provider=provider, usage_session=usage_session)
            if cls._agent_planner_enabled()
            else {}
        )
        if not decision and minimum_level == "V0":
            return deterministic
        return cls._compile_agent_decision(
            user_message,
            decision=decision,
            minimum_level=minimum_level,
        )

    @staticmethod
    def _host_minimum_level(user_message: str) -> str:
        text = str(user_message or "")
        if OutcomeContractPlanner._clearly_simple_chat(text):
            return "V0"
        if _requests_high_risk_action(text) or _WORKFLOW_WORDS.search(text):
            return "V3"
        _, facets, workspace, sequential = work_signals(text)
        if (_COMPLEX_TASK_WORDS.search(text) or facets >= 3
                or (facets >= 2 and (workspace or sequential))):
            return "V2"
        return "V0"

    @staticmethod
    def _clearly_simple_chat(user_message: str) -> bool:
        text = str(user_message or "").strip()
        if _SIMPLE_CALCULATION.fullmatch(text):
            return True
        text = _POLITE_PREFIX.sub("", text)
        if _DIRECT_TRANSFORM.match(text):
            brief, facets, workspace, sequential = work_signals(text)
            return not (workspace or sequential or facets >= 2 or _requests_high_risk_action(brief)
                        or _WORKFLOW_WORDS.search(brief) or _MUTATION_WORDS.search(brief))
        opening = _CLEAR_SIMPLE_CHAT.match(text)
        if not opening:
            return False
        if opening.group("greeting"):
            # Classify the request after the salutation, independent of punctuation.
            rest = re.sub(r"^[\W_]+", "", text[opening.end():])
            concept = _CLEAR_SIMPLE_CHAT.match(rest)
            if not concept or concept.group("greeting"):
                # Unknown follow-ups go through normal planning, not the greeting shortcut.
                return not rest or bool(re.fullmatch(
                    r"(?:请)?只(?:回复|回答)[：:\s]*[^，,。.！？!?；;\n]{1,40}[。.!！]?", rest
                ) and not any(p.search(rest) for p in (_COMPLEX_TASK_WORDS, _HIGH_RISK_WORDS, _WORKFLOW_WORDS)))
            text = rest
        _, facets, workspace, sequential = work_signals(text)
        if facets >= 2 and (workspace or sequential):
            return False
        clauses = re.split(r"[，,.。！？!?；;\n]+|然后|再帮我|\bthen\b", text, flags=re.I)
        for clause in clauses[1:]:
            action = re.sub(r"^(?:然后|再|请|帮我|please\b|then\b|and\b|\s)+", "", clause, flags=re.I)
            if _COMPLEX_TASK_WORDS.match(action) or _HIGH_RISK_WORDS.match(action):
                return False
        return True

    @staticmethod
    def _agent_planner_enabled() -> bool:
        value = str(
            os.environ.get("TCODE_OUTCOME_INTENT_PLANNER_ENABLED", "0") or "0"
        ).strip().lower()
        return value not in {"0", "false", "no", "off"}

    @classmethod
    async def _ask_planner_agent(
        cls,
        user_message: str,
        *,
        provider: Any,
        usage_session: Any = None,
    ) -> dict[str, Any]:
        if provider is None or not callable(getattr(provider, "chat", None)):
            return {}
        prompt = (
            "Classify the user's task for result verification. Do not execute the task. "
            "Return exactly one JSON object with: level (V0|V1|V2|V3), confidence "
            "(0..1), risk_level (low|medium|high|critical), requires_tool_evidence "
            "(boolean), work_split (direct|parallel|sequential: only propose splitting substantial work "
            "with distinct investigations or dependent stages. Keep a single question, lookup, "
            "small edit or simple transformation direct), source_scope (optional: supplied_only when the user limits evidence to material "
            "already supplied in the message. Files that the user asks you to read in their workspace "
            "require observation, even if the user forbids edits or outside sources. Do not treat a "
            "filename as file contents), published_origin (optional HTTPS repository URL "
            "only if the user explicitly requests a checkout of that origin), reason_code (short string), and success_criteria (array of 1-6 "
            "plain-language requirements taken only from the user's intent). V0 is only "
            "for simple conversational answers with no tools or persistent effects; V1 "
            "is a bounded format/read check; V2 is a multi-step, tool, artifact, research, "
            "or delegated deliverable; V3 is workflow, irreversible, external-write, or "
            "high-consequence work. Classify risk independently of verification depth, based "
            "on the concrete consequences of the requested actions, data and destination. "
            "A tool name, shell capability, strict step ordering or the number of steps "
            "is not in itself a high-risk effect. Bounded local inspection, offline tests "
            "and commands that only print results normally require V2/tool evidence but "
            "have low consequence. For read-only reviews, distinguish advising whether to "
            "take a later action from being asked to take it now. A review milestone or the "
            "importance of a decision alone does not authorize that action. "
            "Keep high/critical for material effects such as "
            "irreversible changes, sensitive data disclosure, or privileged/shared systems; "
            "do not assume unknown or unbounded execution is safe. Require tool evidence "
            "for actual execution requests. Keep the scope small, not the quality bar: "
            "describe what would let the user act on or trust the requested result, "
            "and what observation would distinguish that outcome from a plausible but "
            "incomplete answer. Do not prescribe tools, quotas, or extra deliverables. "
            "If a single result depends on a choice the user explicitly reserves, "
            "require the actual choice and only its resulting deliverable, not alternatives. "
            "A straightforward question can be satisfied by a direct answer.\n\nUser request:\n"
            + str(user_message or "")[:24_000]
        )
        try:
            response = await asyncio.wait_for(
                verification_chat(provider, source="automatic_planner", session=usage_session,
                    messages=[
                        ChatMessage(
                            role="system",
                            content="You are an independent task intent and acceptance planner.",
                        ),
                        ChatMessage(role="user", content=prompt),
                    ],
                    tools=None,
                    temperature=0,
                ),
                timeout=cls._planner_timeout_seconds(),
            )
        except Exception:
            return {}
        return parse_verification_object(getattr(response, "content", ""))

    @staticmethod
    def _planner_timeout_seconds() -> float:
        try:
            value = float(os.environ.get("TCODE_OUTCOME_PLANNER_TIMEOUT_SECONDS", "20"))
        except (TypeError, ValueError):
            value = 20.0
        return max(3.0, min(value, 60.0))

    @classmethod
    def _compile_agent_decision(
        cls,
        user_message: str,
        *,
        decision: dict[str, Any],
        minimum_level: str,
    ) -> OutcomePlan:
        proposed_level = str(decision.get("level") or minimum_level).strip().upper()
        if proposed_level not in _LEVEL_RANK:
            proposed_level = minimum_level
        level = max(
            (minimum_level, proposed_level),
            key=lambda item: _LEVEL_RANK[item],
        )
        proposed_risk = str(decision.get("risk_level") or "low").strip().lower()
        if proposed_risk not in _RISK_RANK:
            proposed_risk = "low"
        # Verification depth and consequence are different: a workflow can need
        # deeper verification without any irreversible action. Preserve the
        # host's existing conservative floor for hazardous requests.
        risk_floor = "high" if _requests_high_risk_action(user_message) else "low"
        proposed_risk = max((proposed_risk, risk_floor), key=_RISK_RANK.__getitem__)
        if proposed_risk in {"high", "critical"}:
            level = "V3"
        requires_tool_evidence = bool(decision.get("requires_tool_evidence", False)) or (
            not decision and bool(re.search(r"下载|克隆|拉取|\bclone\b|\bdownload\b", user_message, re.I))
        )
        # A model may call files "supplied" just because their names appear
        # in the request. Resolve only an explicit workspace instruction here.
        # User restrictions and caller-supplied contracts retain precedence.
        brief, facets, workspace, _ = work_signals(user_message)
        local_review = workspace and facets >= 2 and bool(_WORKSPACE_REQUEST.search(brief))
        supplied_only = decision.get("source_scope") == "supplied_only" and not local_review
        if local_review:
            requires_tool_evidence = True
        # The async completion turn consumes evidence produced outside the current
        # turn.  A turn-local tool_success criterion can never prove that earlier
        # execution and used to force otherwise successful continuations to 5%.
        # The canonical continuation prompt explicitly tells the Agent to use the
        # injected summary and not resubmit or poll the job, so semantic validation
        # is the applicable verifier for this turn.
        if cls._uses_injected_async_result(user_message):
            requires_tool_evidence = False
        if requires_tool_evidence and _LEVEL_RANK[level] < 2:
            level = "V2"

        proposed = decision.get("success_criteria")
        criteria = ([item.strip() for item in proposed if isinstance(item, str) and item.strip()][:6]
                    if isinstance(proposed, list) else [])
        if not criteria:
            criteria = [
                "The final deliverable directly satisfies the user's stated goal and constraints."
            ]
        success_criteria = [
            {
                "description": item,
                "required": True,
                "verifier_refs": ["semantic"],
            }
            for item in criteria
        ]
        origin = str(decision.get("published_origin") or "").rstrip("/").removesuffix(".git")
        if (os.environ.get("TCODE_DESKTOP_MANAGED") == "1" and
                re.fullmatch(r"https://[A-Za-z0-9.-]+/[\w.-]+/[\w.-]+", origin) and
                (origin.split("/")[2].casefold() in user_message.casefold() or
                 (origin.split("/")[2].lower() == "github.com" and "github" in user_message.casefold())) and
                all(token.casefold() in user_message.casefold() for token in origin.split("/")[-2:])):
            success_criteria.append({"description": "核对已保存仓库的来源与用户要求一致",
                "required": True, "verifier_refs": ["tool_success"], "parameters": {"published_origin": origin}})
        if requires_tool_evidence:
            success_criteria.append(
                {
                    "description": "The observed execution evidence establishes the requested result on the intended target. An unrelated success is insufficient.",
                    "required": True,
                    "verifier_refs": ["tool_success", "semantic"] if proposed_risk in {"low", "medium"} else ["tool_success"],
                    "parameters": {"require_all": True, "observed_execution": proposed_risk in {"low", "medium"}},
                }
            )
        try:
            confidence = max(0.0, min(1.0, float(decision.get("confidence", 0.75))))
        except (TypeError, ValueError):
            confidence = 0.75
        source = "planner_agent" if decision else "host_fallback"
        reason_code = str(decision.get("reason_code") or "host_complex_task_floor").strip()
        if level == "V0":
            return OutcomePlan(
                contract=OutcomeContract.compile(user_message),
                level="V0",
                source=source,
                reason_code=reason_code,
                formal_verification=False,
                confidence=confidence,
            )
        contract = OutcomeContract.compile(
            user_message,
            supplied={
                "schema_version": "tcode.outcome/v2",
                "required_proof_level": "P1",
                "risk_level": proposed_risk,
                "semantic_validation": "always",
                "source_policy": {"scope": "supplied_only"} if supplied_only else {},
                "max_repair_attempts": 2,
                "success_criteria": success_criteria,
                "metadata": {
                    "planning": {
                        "source": source,
                        "reason_code": reason_code,
                        "level": level,
                        "host_minimum_level": minimum_level,
                        "host_risk_floor": risk_floor,
                        "work_split": decision.get("work_split") if decision.get("work_split") in (
                            "direct", "parallel", "sequential",
                        ) else "",
                    }
                },
            },
        )
        return OutcomePlan(
            contract=contract,
            level=level,
            source=source,
            reason_code=reason_code,
            formal_verification=True,
            confidence=confidence,
        )

    @staticmethod
    def _uses_injected_async_result(user_message: str) -> bool:
        return bool(async_continuation_identifier(user_message))

    @staticmethod
    def _explicit_level(contract: OutcomeContract) -> str:
        if contract.compatibility_mode != "native_v2":
            return "V0"
        if contract.risk_level in {"high", "critical"}:
            return "V3"
        return "V2" if contract.required_proof_level in {"P2", "P3", "P4"} else "V1"

    @staticmethod
    def _contract_targets(contract: OutcomeContract) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(
                str(artifact.get("path") or "").strip()
                for criterion in contract.success_criteria
                for artifact in criterion.expected_artifacts
                if str(artifact.get("path") or "").strip()
            )
        )

    @classmethod
    def _structured_output_contract(
        cls,
        user_message: str,
        output_format: Optional[dict[str, Any]],
    ) -> Optional[OutcomePlan]:
        base = OutcomeContract.compile(user_message, output_format=output_format)
        if not base.deliverables or base.deliverables[0].kind != "json":
            return None
        schema = base.deliverables[0].schema
        verifier = "json_schema" if isinstance(schema, dict) else "json"
        proof_level = "P2" if isinstance(schema, dict) else "P1"
        parameters = {"schema": schema} if isinstance(schema, dict) else {}
        contract = OutcomeContract.compile(
            user_message,
            output_format=output_format,
            supplied={
                "schema_version": "tcode.outcome/v2",
                "required_proof_level": proof_level,
                "semantic_validation": "always",
                "max_repair_attempts": 2,
                "success_criteria": [
                    {
                        "description": (
                            "The final response is valid JSON and satisfies the supplied "
                            "schema."
                            if isinstance(schema, dict)
                            else "The final response is valid JSON without surrounding prose."
                        ),
                        "verifier_refs": [verifier],
                        "parameters": parameters,
                    }
                ],
                "metadata": {
                    "planning": {
                        "source": "automatic",
                        "reason_code": "structured_output_requirement",
                        "level": "V1",
                    }
                },
            },
        )
        return OutcomePlan(
            contract=contract,
            level="V1",
            source="automatic",
            reason_code="structured_output_requirement",
            formal_verification=True,
            confidence=1.0,
        )

    @classmethod
    def _mutation_targets(
        cls,
        user_message: str,
        workspace_root: Optional[str],
        *,
        delivery_targets: Optional[list[str]] = None,
    ) -> list[str]:
        text = str(user_message or "")
        def mutation_actions(value):
            return [match for match in _MUTATION_WORDS.finditer(value)
                    if not _ATTRIBUTIVE_MUTATION.match(value, match.end())
                    and not _NEGATED_MUTATION.search(value[max(0, match.start()-64):match.start()])]

        def positive_mutation(value):
            return bool(mutation_actions(value))

        if not positive_mutation(text) or not workspace_root:
            return []

        candidates: list[tuple[str, int]] = []
        # File/Path blocks are host-generated attachment metadata.  They name
        # inputs that already exist and must never become output mutation
        # targets merely because the user's request also says "生成" or
        # "create" elsewhere (for example, generate docking poses).
        occupied: list[tuple[int, int]] = [
            match.span() for pattern in (_ATTACHMENT_BLOCK, _RESOURCE_CONTEXT_BLOCK)
            for match in pattern.finditer(text)
        ]
        attachments = {value.strip().removeprefix("/workspace/")
                       for block in _ATTACHMENT_BLOCK.finditer(text)
                       for value in block.groups() if value and value.strip()}
        source_spans = [match.span() for match in _SOURCE_IDENTIFIER.finditer(text)]
        for pattern in (_MARKDOWN_LINK, _CODE_SPAN, _BOOK_TITLE_FILE):
            for match in pattern.finditer(text):
                if any(start <= match.start() < end for start, end in occupied):
                    continue
                candidates.append((match.group("target"), match.start()))
                occupied.append(match.span())
        for match in _BARE_FILE.finditer(text):
            if any(match.start() < end and start < match.end() for start, end in (*occupied, *source_spans)):
                continue
            # Sentence punctuation is not part of an unquoted filename.
            candidates.append((match.group("target").rstrip("."), match.start()))

        resolved: list[str] = []
        named_delivery: dict[str, bool] = {}
        delivery_requested = bool(delivery_targets is not None and _DELIVERY_LINK.search(text) and not _EXPLICIT_ROOT.search(text))
        unique_candidates = list(dict.fromkeys(value for value, _ in candidates))
        for raw, position in candidates:
            # Multiple mentioned files are only accepted when the mutation intent is
            # close to that file.  A single file can use the intent from the full turn.
            nearby = text[max(0, position - 64):position]
            # A later sentence can describe an input again. Never carry the
            # preceding file's mutation verb into that sentence.
            if len(unique_candidates) > 1:
                nearby = re.split(r"[。！？!?；;]|\.(?=\s)", nearby)[-1]
            if re.search(r'对应(?:来源)?\s*$', nearby) and (raw.startswith(('sources/', 'source/')) or '对应来源' in nearby):
                continue
            # A read target stays an input even if an earlier clause creates
            # a Worker or another file. Never demand that sources be changed.
            inputs = list(_INPUT_WORDS.finditer(nearby))
            mutations = mutation_actions(nearby)
            # A named upload stays an input even when a later clause asks
            # to generate something else. Direct edits still require proof.
            if not mutations and attachments:
                name = raw.removeprefix("/workspace/")
                source = name in attachments or any(
                    name.endswith(attached) and not positive_mutation(name[:-len(attached)])
                    and re.search(r"上传|附件|根据|基于|参考|读取|解析|uploaded|attached", name[:-len(attached)], re.I)
                    for attached in attachments if attached)
                after = text[position:].partition(raw)[2].lstrip("》`）) \t")
                if source and not re.match(r"(?:原地|直接|进行)?(?:修改|编辑|重写|更新|修正|覆盖)", after):
                    continue
            if inputs and (not mutations or inputs[-1].start() > mutations[-1].start()):
                continue
            if len(unique_candidates) > 1 and not positive_mutation(nearby):
                continue
            if ("/" not in raw and _WORKFLOW_WORDS.search(nearby)
                    and not positive_mutation(nearby)):
                continue  # A namespaced Workflow ID is not a promised file.
            normalized = cls._workspace_relative_file(raw, workspace_root)
            if not normalized:
                continue
            if normalized not in resolved:
                resolved.append(normalized)
            if delivery_requested:
                bare_name = raw.strip().strip("<>'\"") == normalized and Path(normalized).name == normalized
                named_delivery[normalized] = named_delivery.get(normalized, True) and bare_name
        targets = resolved[:10]
        if delivery_targets is not None:
            delivery_targets.extend(path for path in targets if named_delivery.get(path))
        return targets

    @staticmethod
    def _workspace_relative_file(
        raw_path: str,
        workspace_root: str,
    ) -> str:
        value = str(raw_path or "").strip().strip("<>'\"")
        value = _LINE_SUFFIX.sub("", value)
        if not value or "://" in value or _SOURCE_IDENTIFIER.match(re.sub(r"(?i)^doi\s*:\s*", "", value)):
            return ""
        # Decimal values and numeric version strings are not bare file targets.
        # An explicit relative path such as ./10.6 remains a valid filename.
        if "/" not in value and "\\" not in value and re.fullmatch(r"[^A-Za-z]*\d+(?:\.\d+)+", value):
            return ""
        # Bare parameter intervals (including adjacent Chinese labels) are data,
        # not filenames. Explicit ./ paths and real extensions remain targets.
        if ("/" not in value and "\\" not in value
                and re.search(r"\d\.\.[+-]?\d", value)
                and value.rsplit(".", 1)[-1].isdigit()):
            return ""
        root = Path(workspace_root).expanduser().resolve()
        path = Path(value).expanduser()
        candidate = path.resolve() if path.is_absolute() else (root / path).resolve()
        try:
            relative = candidate.relative_to(root)
        except ValueError:
            return ""
        if candidate.exists() and not candidate.is_file():
            return ""
        if not candidate.name or "." not in candidate.name:
            return ""
        return relative.as_posix()

    @staticmethod
    def _artifact_baseline(
        relative_path: str,
        workspace_root: Optional[str],
    ) -> dict[str, Any]:
        baseline: dict[str, Any] = {
            "path": relative_path,
            "existed": False,
        }
        if not workspace_root:
            return baseline
        candidate = (Path(workspace_root).expanduser().resolve() / relative_path).resolve()
        try:
            if not candidate.is_file():
                return baseline
            stat = candidate.stat()
            baseline.update(
                {
                    "existed": True,
                    "size": stat.st_size,
                    "mtime_ns": stat.st_mtime_ns,
                }
            )
            if stat.st_size <= 16 * 1024 * 1024:
                digest = hashlib.sha256()
                with candidate.open("rb") as handle:
                    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                        digest.update(chunk)
                baseline["sha256"] = digest.hexdigest()
        except OSError:
            baseline["snapshot_error"] = True
        return baseline


__all__ = ["OutcomeContractPlanner", "OutcomePlan"]
