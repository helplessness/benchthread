"""Validated, non-executable contracts shared by the API, Goal and the evaluator."""
from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, StrictBool, field_validator, model_serializer, model_validator

from .batches import BatchInput

Key = Annotated[str, Field(min_length=1, max_length=200)]
Note = Annotated[str, Field(min_length=1, max_length=2000)]
Count = Annotated[int, Field(ge=0, le=10**9, strict=True)]
Choice = Literal["VERIFY", "BRANCH", "REPLICATE", "CONTINUE", "REQUEST_INPUT", "CHECK_DATA",
                 "ADD_CONTROL", "REVIEW", "REVISE_HYPOTHESIS", "CONCLUDE", "STOP", "CHECK_STATUS", "WAIT_EXISTING"]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)


class Write(Contract):
    operation_id: str = Field(min_length=1, max_length=160, pattern=r"^[A-Za-z0-9_.:\-]+$")
    expected_revision: Count


class Group(Contract):
    group: Key
    n: int = Field(gt=0, le=10**9, strict=True)
    a: Count
    b: Count

    @model_validator(mode="after")
    def totals(self):
        if max(self.a, self.b) > self.n:
            raise ValueError("答对数不能超过对应组的样本数")
        return self


class Explanation(Contract):
    id: Key
    explanation: str = Field(default="", max_length=400)
    # Labels describe what would change. They are never route actions or grants.
    action: Key
    forecast: str = Field(default="", max_length=200)


class CandidateCheck(Contract):
    key: Key
    title: str = Field(default="", max_length=200)
    cost: Count
    available: StrictBool = False
    predictions: dict[Key, Key | None] = Field(default_factory=dict, max_length=16)


class CheckPlan(Contract):
    """Prospective, categorical predictions. Observations must come from a separate source."""
    worlds: list[Explanation] = Field(min_length=1, max_length=16)
    choices: list[CandidateCheck] = Field(max_length=32)
    budget: Count

    @model_validator(mode="after")
    def identifiers(self):
        ids = {w.id for w in self.worlds}
        if len(ids) != len(self.worlds) or len({c.key for c in self.choices}) != len(self.choices):
            raise ValueError("解释和检查各自需要唯一的名称")
        if any(c.predictions.keys() - ids for c in self.choices):
            raise ValueError("预测引用了未登记的解释")
        return self


class Recheck(Contract):
    type: Literal["field_available", "source_changed", "independent_batch", "prediction_failed",
                  "paired_count", "discriminate", "manual"] = "manual"
    comparison: CheckPlan | None = None
    field: str = Field(default="", max_length=200)
    description: str = Field(default="", max_length=500)
    groups: list[Group] = Field(default_factory=list, max_length=100)
    threshold: Count | None = None
    sample_id: str = Field(default="", max_length=160)
    label_version: str = Field(default="", max_length=160)
    same_samples: bool = False
    disjoint: bool = False
    review_at: str = Field(default="", max_length=40)

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        # Old question versions and idempotent writes are bound to the original JSON.
        data = handler(self)
        if self.comparison is None:
            data.pop("comparison", None)
        return data

    @model_validator(mode="after")
    def valid(self):
        if (self.type == "discriminate") != (self.comparison is not None):
            raise ValueError("区分解释时请登记候选检查、预测和本次可用额度")
        if self.review_at:
            when = datetime.fromisoformat(self.review_at.replace("Z", "+00:00"))
            if when.tzinfo is None:
                raise ValueError("复查时间需要包含时区")
        if self.type == "paired_count":
            if self.threshold is None or not self.groups:
                raise ValueError("请提供各组样本、正确数及筛选门槛")
            if len({g.group for g in self.groups}) != len(self.groups):
                raise ValueError("分组名称不能重复")
            self.groups.sort(key=lambda g: g.group)
        if self.type == "field_available" and not self.field:
            raise ValueError("请注明等待的字段")
        return self


class QuestionDraft(Contract):
    text: Note
    purpose: Note
    origin_refs: list[Key] = Field(default_factory=list, max_length=32)
    missing_info: str = Field(default="", max_length=1000)
    revisit_when: Recheck = Field(default_factory=Recheck)


class FirstQuestion(Contract):
    expected_revision: Literal[0] = 0
    text: str = Field(min_length=1, max_length=160)
    operation_id: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_.:\-]+$")


class TrackQuestion(QuestionDraft, Write):
    expected_revision: Count = 0


class QuestionAction(Write):
    action: Literal["edit", "snooze", "resume", "resolve", "stop", "reopen", "recheck",
                    "delivered", "adopt", "not_adopted", "validation_failed", "validation_passed",
                    "start_follow", "end_follow", "select_evidence"]
    preview_digest: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    follow_revision: Count | None = None
    option_id: str | None = Field(default=None, min_length=1, max_length=100)
    question: QuestionDraft | None = None
    until: str = Field(default="", max_length=50)
    decision_id: str = Field(default="", max_length=200)
    note: str = Field(default="", max_length=1000)


class Limits(Contract):
    max_runs: int = Field(default=2, ge=1, le=1000, strict=True)
    max_minutes: int = Field(default=60, ge=1, le=525600, strict=True)
    max_tokens: Count = 0
    max_tool_calls: Count = 0
    max_failures: Count = 0
    max_cost_micros: int = Field(default=0, ge=0, le=10**15, strict=True)


class Rule(Contract):
    kind: Literal["measurement"] = "measurement"
    metric: Key
    unit: Key
    conditions: str = Field(min_length=1, max_length=400)
    method: Key
    min_repeats: int = Field(ge=1, le=1000, strict=True)
    statistic: Literal["mean", "delta"] = "mean"
    direction: Literal["le", "ge"] = "le"
    threshold: FiniteFloat
    baseline_required: bool = True

    @field_validator("threshold", mode="before")
    @classmethod
    def valid_number(cls, value):
        if type(value) not in (int, float):
            raise ValueError("阈值必须是有限数值")
        return value


class PlanDraft(Contract):
    purpose: Note
    experiment_id: Key
    hypothesis_revision: int = Field(ge=1, strict=True)
    alternative_id: str = Field(default="", max_length=200)
    alternative_revision: Count = 0
    question_id: str = Field(default="", max_length=200)
    question_revision: Count = 0
    # A prefilled live notebook can already contain results before its first snapshot.
    observations_seen: bool = Field(default=False, strict=True)
    prediction_id: Key = "P1"
    step_id: Literal["first_check", "independent_check", "check_times"] = "first_check"
    observation: Rule
    met: Literal["VERIFY", "REPLICATE", "CONTINUE", "STOP", "REVIEW"] = "VERIFY"
    missed: Literal["BRANCH", "REVIEW", "STOP", "ADD_CONTROL", "REVISE_HYPOTHESIS"] = "REVIEW"
    next_check: str = Field(default="", max_length=400)
    limits: Limits = Field(default_factory=Limits)
    mode: Literal["suggest", "shadow"] = "suggest"

    @model_validator(mode="after")
    def valid(self):
        if bool(self.alternative_id) != bool(self.alternative_revision):
            raise ValueError("请核对备选假说版本")
        if bool(self.question_id) != bool(self.question_revision):
            raise ValueError("请核对关联问题版本")
        if self.missed == "BRANCH" and not self.alternative_id:
            raise ValueError("转向需选定已批准的备选假说")
        if self.met in ("REPLICATE", "CONTINUE") and not self.next_check:
            raise ValueError("重复或继续前需要明确新检查和停止条件")
        return self


class PlanConfirm(Write):
    plan: PlanDraft
    preview_digest: Key
    take_over: bool = False


class ProposalAction(Contract):
    action: Choice
    reason: str = Field(min_length=1, max_length=500)
    refs: list[Key] = Field(min_length=1, max_length=8)
    hypothesis_id: str = Field(default="", max_length=200)
    revision: Count = 0
    prediction: str = Field(default="", max_length=500)
    alternative: str = Field(default="", max_length=500)


class ResearchProposal(Contract):
    question: QuestionDraft | None = None
    actions: list[ProposalAction] = Field(min_length=1, max_length=3)


class DecisionPreview(Contract):
    plan_revision: int = Field(ge=1, strict=True)
    input_ids: list[Key] = Field(default_factory=list, max_length=100)
    proposal: ResearchProposal | None = None


class DecisionRecord(DecisionPreview, Write):
    preview_digest: str = Field(default="", max_length=100)


class DecisionReview(Write):
    action: Literal["accept", "reject", "revise", "close_route"]
    reason: str = Field(default="", max_length=1000)
    input_digest: Key


class GoalSource(Contract):
    session_id: Key
    goal_id: Key
    batch_id: Key
    record_id: str = Field(default="", max_length=200)
    confirm_project: bool = False


class Material(Write):
    """A reference to an authorized notebook, or an explicit user observation."""
    question_id: str = Field(default="", max_length=200)
    experiment_id: str = Field(default="", max_length=200)
    kind: Literal["batch", "goal", "paired_count", "fact", "withdraw", "reference"]
    source: Key
    source_version: Key = "1"
    intent: Literal["save", "evaluate"] = "save"
    batch: BatchInput | None = None
    goal: GoalSource | None = None
    baseline_id: str = Field(default="", max_length=200)
    supersedes_id: str = Field(default="", max_length=200)
    origin_id: str = Field(default="", max_length=200)
    role: Literal["observation", "baseline", "independent", "sampling_times"] = "observation"
    field: str = Field(default="", max_length=200)
    value: str = Field(default="", max_length=2000)
    count: Count | None = None
    sample_id: str = Field(default="", max_length=160)
    label_version: str = Field(default="", max_length=160)
    reason: str = Field(default="", max_length=500)
    independent: bool = False

    @model_validator(mode="after")
    def valid(self):
        if not (self.question_id or self.experiment_id):
            raise ValueError("请选择关联问题或实验")
        if (self.kind == "batch") != bool(self.batch) or (self.kind == "goal") != bool(self.goal):
            raise ValueError("材料类型与引用不一致")
        if self.kind == "paired_count" and (self.count is None or not self.sample_id or not self.label_version):
            raise ValueError("请核对配对计数、样本及标签版本")
        if self.kind == "fact" and not (self.field and self.value):
            raise ValueError("请注明字段及事实")
        if self.kind == "reference" and not self.origin_id:
            raise ValueError("请选择原始观察")
        if self.kind == "withdraw" and not self.supersedes_id:
            raise ValueError("请选择撤回的依据")
        if self.supersedes_id and not self.reason:
            raise ValueError("请说明更正或撤回原因")
        if self.batch and (self.batch.baseline_id or self.batch.supersedes_id):
            raise ValueError("请用材料编号指定基线和被更正记录")
        if self.batch and (self.batch.csv_base64 or self.batch.job_id):
            raise ValueError("表格与作业请先通过原目标验证，再选择已保存批次")
        return self
