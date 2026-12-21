"""User-intent routing, independent acceptance and durable run status."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tcode_agent.guard import balance_review
from tcode_agent.guard.outcome_guard import public_outcome_projection, validate_outcome
from tcode_agent.harness.turn import delegation, model
from tcode_agent.harness.turn.state import Iteration, TurnState
from tcode_agent.providers.base import ChatResponse
from tcode_agent.runtime.evidence_ledger import EvidenceLedger
from tcode_agent.server.session_presenter import _public_frontend_message_metadata as public_meta
from tcode_agent.task.outcome_contract import OutcomeContract
from tcode_agent.task.outcome_planner import OutcomeContractPlanner as Planner
from tcode_agent.types import Message


FILES = "通读这个项目的代码和测试，查明异常的根因，再给最小修复方案和回归用例。别改代码。"
TEXT = "核对几份记录，算出总量和差异，再给最划算的方案和修正后的缺口。"
BALANCES = TEXT + """
计算规则：可用量=起始+调入-调出-占用。
北A 26 调出4 占用6
北B 11 调入1 占用3
南A 13 调入4
南B 9 调出1"""


def example(text=FILES, mode="swarm", *, contract=None):
    user = Message("user", text, id="u1")
    agent = SimpleNamespace(
        agent_info=SimpleNamespace(name="build", native=True),
        _scheduler_mode=mode,
        _existing_session=SimpleNamespace(parent_id=None, metadata={}),
        _resolve_permission_action=lambda name: "allow",
        messages=[user],
        _generate_id=lambda: "t1",
    )
    turn = TurnState(SimpleNamespace(agent=agent), text, user, 0, contract or OutcomeContract.compile(text),
                     turn_id="turn1", goal_preparation=False, text_repair=False, iteration=1,
                     max_tools=20, max_iterations=12)
    step = Iteration(0, tools=[SimpleNamespace(name=name, provider_id="tcode.builtin")
                                for name in ("task", "read", "glob", "grep", "write", "exec", "inspect_file")])
    return turn, step


@pytest.mark.parametrize("mode,files,inline", [
    ("supervisor", "explore", "critic"), ("chain", "explore,general", "general,critic"),
    ("swarm", "explore,general", "general,critic"), ("auto_swarm_builder", "explore,general", "general,critic"),
])
def test_native_first_decision_delegates_a_bounded_contribution(mode, files, inline):
    for text, roles in [(FILES, files), (TEXT, inline)]:
        turn, step = example(text, mode)
        delegation.prepare(turn, step)
        request = step.team_request
        assert request and request["subagent_type"] == roles
        assert request["prompt"].endswith(text) and request["wait"]
        assert request["allowed_tools"] == (["read", "glob", "grep", "inspect_file"] if text == FILES else [])
        _, calls, _ = model._host_decision(turn, step)
        assert calls == [{"id": "t1", "function": {"name": "task", "arguments": request}}]
        turn.iteration += 1
        later = Iteration(0, tools=step.tools)
        delegation.prepare(turn, later)
        assert not later.team_request


@pytest.mark.parametrize("mode", ["supervisor", "chain", "swarm", "auto_swarm_builder"])
@pytest.mark.parametrize("text", [
    "17 加 26 等于多少？请只回复数字。", "What is 2 + 3?", "介绍一下回归测试。",
    "你好", "解释这个函数的作用", "算一下 30-12", "什么是对比分析？",
    "把“核对、分析、优化”翻译成英文，只给译文。", "请简单解释一下“核算、分析、验证”的区别。",
    "Please translate \"compare, investigate and recommend\" into Chinese.", "请用一句话解释什么是回归测试。",
])
def test_simple_requests_do_not_offer_ordinary_task(mode, text):
    turn, step = example(text, mode)
    delegation.prepare(turn, step)
    assert step.team_request is None
    assert "task" not in {t.name for t in step.tools}
    assert "read" in {t.name for t in step.tools}


@pytest.mark.parametrize("text", [
    "把这段文本翻译成中文。\n\n" + FILES * 20, "只读 config.json，告诉我版本。",
    "帮我把这句话改短一些。", "读一下 README.md。", "解释一下优化方案里的测试用例。",
    "访问网页 " + FILES, "打开浏览器 " + FILES, "发起工作流 " + FILES,
    "用子代理 " + FILES, "只用 read " + FILES, "只允许 grep " + FILES,
    "发布前的审查完成后立即发布。" + FILES, "INPUT_CONTRACT: {\"description\":\"" + FILES + "\"}",
])
def test_single_scope_explicit_and_special_paths_are_not_replaced(text):
    turn, step = example(text)
    delegation.prepare(turn, step)
    assert not step.team_request


@pytest.mark.parametrize("prefix", [
    "不要委派，", "独立完成，", "不用工具，", "不需要组队，", "禁止调用其他代理。",
    "Do not delegate. ", "Work alone. ", "No tools. ", "Without using any agents, ",
])
def test_explicit_opt_out_removes_normal_delegation(prefix):
    turn, step = example(prefix + FILES)
    delegation.prepare(turn, step)
    assert step.team_request is None and "task" not in [t.name for t in step.tools]


@pytest.mark.parametrize("where,key,value", [
    ("agent", "_plan_mode", True), ("agent", "_active_tool_trace_context", {"workflow_run_id": "w"}),
    ("agent", "_active_outcome_plan", SimpleNamespace(source="explicit")),
    ("agent", "_selected_workflow_key", lambda: "workflow"), ("agent", "_output_format", {"type": "json"}),
    ("agent", "_active_async_completion_receipt", {"id": "receipt"}),
    ("info", "name", "manager"), ("info", "native", False), ("session", "parent_id", "parent"),
    ("session", "metadata", {"request_denied_tools": ["task"]}),
    ("turn", "goal_id", "g"), ("turn", "max_tools", 0), ("turn", "max_iterations", 1),
    ("turn", "terminal_summary", True), ("turn", "tool_count", 1), ("turn", "text_repair", True),
    ("step", "recovering", True), ("step", "browser_route", "browser"), ("step", "lookup_active", True),
    ("user", "input_images", [{"name": "img"}]),
])
def test_scoped_turns_never_autostart_another_team(where, key, value):
    turn, step = example()
    agent = turn.engine.agent
    target = {"turn": turn, "step": step, "agent": agent, "info": agent.agent_info,
              "user": turn.user, "session": agent._existing_session}[where]
    setattr(target, key, value)
    delegation.prepare(turn, step)
    assert step.team_request is None


def test_router_uses_only_admitted_native_tools_and_honors_denials():
    turn, step = example()
    step.tools[0].provider_id = "another.provider"
    delegation.prepare(turn, step)
    assert step.team_request is None
    turn, step = example()
    agent = turn.engine.agent
    task = step.tools.pop(0)
    agent._discoverable_tool_definitions = lambda: [task]
    agent._existing_session.metadata["request_denied_tools"] = ["grep"]
    agent._resolve_permission_action = lambda name: "ask" if name == "glob" else "allow"
    delegation.prepare(turn, step)
    assert step.tools[-1] is task and step.team_request["allowed_tools"] == ["read", "inspect_file"]
    for name in ["read", "task"]:
        turn, step = example()
        turn.engine.agent._resolve_permission_action = lambda tool: "deny" if tool == name else "allow"
        delegation.prepare(turn, step)
        assert step.team_request is None


def test_planner_split_is_advisory_and_cannot_override_supplied_only_or_inject_members():
    def compile_split(split):
        return Planner._compile_agent_decision(
            "仅根据以下提供的材料，" + FILES, decision={"level": "V2", "work_split": split, "source_scope": "supplied_only",
                             "success_criteria": ["explain causes", "recommend fixes"]}, minimum_level="V2",
        ).contract
    contract = compile_split("parallel")
    turn, step = example(contract=contract)
    delegation.prepare(turn, step)
    assert step.team_request and step.team_request["allowed_tools"] == []
    assert compile_split(["delete"]).metadata["planning"]["work_split"] == ""
    assert not delegation.work_scope("告诉我三加四是多少", contract, "swarm")
    assert not delegation.work_scope(TEXT, contract, "unknown")
    assert not delegation.work_scope("对照工作区里两组指标，计算各自的和。", OutcomeContract.compile(""), "chain")
    assert delegation.work_scope("Review the agent repository, trace regressions and recommend fixes.",
                                 OutcomeContract.compile(""), "swarm") == "workspace"


def test_planner_unavailable_still_checks_complex_work_but_not_arithmetic(monkeypatch):
    monkeypatch.setattr(Planner, "_agent_planner_enabled", staticmethod(lambda: False))
    for text in (TEXT, FILES, "通读项目的需求，做一次发布前的代码审查，定位根因，再给修复方案。"):
        plan = asyncio.run(Planner.plan_turn(text))
        assert plan.level == "V2" and plan.formal_verification
        assert delegation.work_scope(text, plan.contract, "auto_swarm_builder")
    assert Planner._host_minimum_level("请做发布前的代码审查，然后部署到生产环境") == "V3"
    assert Planner._host_minimum_level("17 加 26 等于多少？请只回复数字。") == "V0"


def test_public_run_state_is_tied_to_a_specific_turn_and_whitelisted():
    last = {"last_turn": {"state": "partial", "user_message_id": "u", "final_message_id": "f"}}
    for role, key in (("user", "u"), ("assistant", "f")):
        message = Message(role, "...", id=key, metadata={"private": "omit"})
        assert public_meta(message, session_metadata=last) == {"outcome_status": "partial"}
        message.id = "older"
        assert public_meta(message, session_metadata=last) == {}
        message.metadata["outcome_status"] = "blocked"
        assert public_meta(message, session_metadata=last) == {"outcome_status": "blocked"}
        for invalid in ("in_progress", {"url": "private"}, "secret"):
            message.metadata["outcome_status"] = invalid
            assert public_meta(message, session_metadata=last) == {}
    cancelled = Message("user", "...", metadata={"turn_interruption": {"state": "cancelled", "reason": "hidden"}})
    assert public_meta(cancelled) == {"outcome_status": "cancelled"}
    accepted = dict(last, delivery_acceptance={"state": "accepted", "message_id": "f"})
    assert public_meta(Message("assistant", "...", id="f", metadata={"outcome_status": "partial"}),
                       session_metadata=accepted) == {"outcome_status": "completed"}


def evaluate(text, candidate, *, changes=None, records=None, enabled=True):
    contract = Planner._compile_agent_decision(
        text, decision={"level": "V2", "success_criteria": ["检查记录", "核对结论"]}, minimum_level="V2",
    ).contract
    review = {"verdict": "pass", "confidence": 0.99,
              "criterion_assessments": {c.criterion_id: "pass" for c in contract.success_criteria}}
    review.update(changes or {})
    replies = ([records] if records is not None else []) + [review]
    provider = SimpleNamespace(name="openai", _model="fixture",
        chat=AsyncMock(side_effect=[ChatResponse(content=json.dumps(r, ensure_ascii=False)) for r in replies]))
    result = asyncio.run(validate_outcome(candidate, contract, EvidenceLedger(), provider=provider,
                                         verification_mode="standard", verification_enabled=enabled))
    return result, public_outcome_projection(result.to_dict()), provider.chat


@pytest.mark.parametrize("changes", [
    {"criterion_assessments": {}}, {"findings": [{"status": "failed", "reason": "未检索"}]},
    {"findings": [{"status": "unverified", "title": "待复核"}]}, {"unsupported_claims": ["无来源"]},
    {"missing_deliverables": ["缺结论"]}, {"failed_criteria": ["数量冲突"]},
])
def test_standard_global_pass_cannot_cover_missing_or_contradictory_checks(changes):
    verdict, display, calls = evaluate("审查材料并提出结论", "都核对过了", changes=changes)
    assert calls.await_count == 1
    assert verdict.verdict != "pass" and verdict.verification_status != "VERIFIED"
    assert display["criteria_passed"] < display["criteria_total"] and display["confidence"] < .9


@pytest.mark.parametrize("first,verified", [(20, False), (16, True)])
def test_independent_arithmetic_can_overrule_a_confident_review(first, verified):
    records = {"all_records_checked": True, "rows": [
        {"label": name, "components": dict(zip(("起始", "调入", "调出", "占用"), terms))}
        for name, terms in zip(("北A", "北B", "南A", "南B"),
                               ([26, 0, 4, 6], [11, 1, 0, 3], [13, 4, 0, 0], [9, 0, 1, 0]))
    ]}
    review = {"reported_balances": [first, 9, 17, 8], "constraints_checked": True}
    result, display, calls = evaluate(BALANCES, f"候选清单 北A {first} 北B 9 南A 17 南B 8", changes=review, records=records)
    assert calls.await_count == 2
    assert "候选清单" not in calls.await_args_list[0].kwargs["messages"][-1].content
    assert "候选清单" in calls.await_args_list[1].kwargs["messages"][-1].content
    assert (result.verification_status == "VERIFIED") is verified
    assert (display["criteria_passed"] == 2) is verified
    if not verified:
        assert result.verdict == "repair" and display["confidence"] < .9
        assert "16" in str(result.failed_criteria) and "20" in str(result.failed_criteria)


def test_invalid_inputs_or_no_claim_do_not_create_new_evidence():
    formula = balance_review._formula("净额＝期初 ＋ 收入 − 支出。")
    assert formula == {"期初": 1, "收入": 1, "支出": -1}

    def balances(columns):
        return balance_review._balances(
            {"all_records_checked": True, "rows": [{"label": "净额", "components": columns}]}, formula,
        )

    assert balances({"收入": [0.5, 0.7], "支出": "0.2", "期初": 1.1})[0]["expected"] == "2.1"
    for terms in (["NaN"], [True], [1, "x"], [-1], [1] * 101):
        assert balances({"期初": 0, "收入": 3, "支出": terms}) is None
    assert balances({"收入": 2, "支出": 3}) is None
    assert balances({"收入": [], "支出": [], "期初": []}) is None
    assert not balance_review._formula("余额=期初+收入-支出。余额=期初-收入+支出。")
    assert not balance_review._formula("合计=收入+收入-支出。")
    assert not balance_review._formula("合计=期初+入库-扣减*比例。")
    assert not balance_review.source_material("算出金额", {"entries": [{
        "tool_name": "task", "status": "completed", "references": {"delegation": {"member_reports": [BALANCES]}},
    }]})
    assert balance_review.source_material("算出金额", {"entries": [{
        "tool_name": "task", "status": "completed",
        "references": {"delegation": {"observed_reads": [{"excerpt": BALANCES}]}},
    }]})
    assert balance_review.check_reports(
        {"rows": [{"expected": "16"}]}, {"reported_balances": [16], "constraints_checked": True}, "暂无结论",
    )[0] == "partial"
    assert evaluate(BALANCES, "无", enabled=False)[2].await_count == 0


def test_file_names_do_not_substitute_for_reading_the_requested_workspace():
    text = "请对照工作区里的记录，按 policy.txt 的规则，核算总量和差异，再给方案。"
    decision = {"level": "V2", "work_split": "parallel", "source_scope": "supplied_only"}
    contract = Planner._compile_agent_decision(text, decision=decision, minimum_level="V2").contract
    assert delegation.work_scope(text, contract, "swarm") == "workspace"
    assert any("tool_success" in c.verifier_refs for c in contract.success_criteria)
    constrained = "只根据下文，禁止访问工作区。" + text
    contract = Planner._compile_agent_decision(constrained, decision=decision, minimum_level="V2").contract
    assert contract.source_policy["scope"] == "supplied_only"
    assert delegation.work_scope(constrained, contract, "swarm") != "workspace"
    explicit = OutcomeContract.compile(text, supplied={"source_policy": {"scope": "supplied_only"}})
    assert delegation.work_scope(text, explicit, "swarm") == "supplied"


def test_unresolved_incomplete_adjudication_is_readable_and_keeps_required_ids_in_schema():
    result, display, calls = evaluate("核查结果", "答案", changes={"criterion_assessments": {}})
    prompt = calls.await_args.kwargs["messages"][-1].content
    before, _ = prompt.split('{"contract":', maxsplit=1)
    assert '"criterion_assessments"' in before
    for item in result.criterion_results:
        assert item["criterion_id"] in before
        assert item["criterion_id"] not in str(display["issues"])
    assert not any(item["reason"] == "相关项目" for item in display["findings"])


def test_incomplete_arithmetic_review_does_not_certify_and_cancellation_propagates():
    result, display, calls = evaluate(BALANCES, "候选", records={"all_records_checked": False})
    assert calls.await_count == 2 and display["verification_status"] == "PARTIAL"
    assert result.verdict == "partial"
    provider = SimpleNamespace(name="openai", _model="test", chat=AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(balance_review.reconcile("额=甲+乙-丙。", provider, None, "standard",
                    {"max_tokens": 512}, {"max_tokens": 1024, "timeout": 2, "candidate_chars": 100}))


def test_port_binding_preserves_desktop_entry_mode(tmp_path, monkeypatch):
    import os
    from tcode_agent.server.desktop_launcher import configure_environment, _configure_port

    for login, single_user in (("0", "1"), ("1", "0")):
        with monkeypatch.context() as patch:
            patch.setattr(os, "environ", {
                "TCODE_DESKTOP_TEST_INSTANCE": "1", "TCODE_AUTH_REQUIRED": login,
            })
            configure_environment(tmp_path, tmp_path / "runtime", None)
            _configure_port(23456)
            assert os.environ["TCODE_DESKTOP_SINGLE_USER"] == single_user
            assert os.environ["TCODE_AUTH_REQUIRED"] == "1"
            assert os.environ["TCODE_TRACKER_API_BASE"] == "http://127.0.0.1:23456"


def test_fixed_budget_shortfall_uses_unspent_allowance_without_assuming_missing_prices():
    rows = [{"expected": "16", "unit_cost": "6", "target": "20"},
            {"expected": "5", "unit_cost": "9", "target": "10"}]
    raw = {"resource_limit": 55}
    inputs = "预算55，6元和9元，目标20和10"
    expected = {"limit": "55", "full_cost": "69", "minimum_increase": "14"}
    assert balance_review._resource_limit(raw, rows, inputs) == expected
    assert balance_review._resource_limit(raw, rows, "预算55") is None
    assert balance_review._resource_limit({}, rows, inputs) is None
    baseline = {"rows": rows, "resources": expected}
    review = {"reported_balances": [16, 5], "constraints_checked": True, "claimed_increase": None}

    def outcome(text):
        return balance_review.check_reports(baseline, review, "结果 16 和 5，" + text)[0]

    assert outcome("剩余货物价值18元，可用4元，需追加14元。") == "pass"
    assert outcome("剩余货物价值18元。") == "pass"
    assert outcome("需再追加**18元**。") == "repair"
    assert outcome("追加18件运输物资。") == "pass"
    assert outcome("若追加18元则还能结余4元。") == "pass"
    assert outcome("要补齐第二项还差18元。") == "repair"
    assert outcome("满足全部目标仍差 14 元。") == "pass"
    assert outcome("补足计划还差18件，买完最低需追加14元。") == "pass"
    assert outcome("若要补齐其他目标还差18元。") == "pass"
    assert outcome("无需追加18元，只需追加14元。") == "pass"
    assert outcome("至少追加18元。") == "repair"
    assert outcome("需追加18×2元。") == "pass"
    review["claimed_increase"] = 18
    assert outcome("要补齐第二项还差18元。") == "repair"
    assert outcome("没有提到预算。") == "partial"
    review["claimed_increase"] = 14
    assert outcome("需要的额外资金为14元，尾款18元。") == "pass"
    # A correct derived gap is not itself evidence the candidate made a
    # claim. The answer may specify just the total and original cap.
    assert outcome("总费用69元，预算55元。") == "pass"
    assert outcome("需追加预算18元。") == "repair"
    assert balance_review.check_reports(baseline, {"reported_balances": [16, 5]}, "16 和 5")[0] == "partial"


def test_claims_in_summary_must_match_the_independent_comparison():
    records = {"all_records_checked": True, "rows": [
        {"label": "甲", "components": {"起始": 26, "调入": [], "调出": [4], "占用": 6}, "comparison": 13},
        {"label": "乙", "components": {"起始": 11, "调入": 1, "调出": [], "占用": 3}, "comparison": 9},
    ]}
    review = {"reported_balances": [16, 9], "constraints_checked": True}
    for count, expected in ((1, "pass"), (2, "repair"), (True, "partial")):
        review["claimed_differences"] = count
        result, _, calls = evaluate(BALANCES + "\n请对比原报表 13、9。", f"甲 16，乙 9，共 {count} 项不符。",
                                    changes=review, records=records)
        prompt = calls.await_args_list[-1].kwargs["messages"][-1].content
        assert '"reported_balances":[],"constraints_checked":false,"claimed_differences":null' in prompt
        assert result.verdict == expected


def test_no_unoffered_task_executes_on_a_direct_turn():
    from tcode_agent.harness.turn.response import _restrict_calls
    from tcode_agent.harness.turn.state import Reply

    for text in ("不要组队。" + FILES, "17 加 26 等于多少？请只回复数字。"):
        turn, step = example(text)
        delegation.prepare(turn, step)
        task = {"function": {"name": "task"}}
        read = {"function": {"name": "read"}}
        reply = Reply("", [task, read], ChatResponse(content=""), False)
        _restrict_calls(turn, step, reply)
        assert reply.calls == [read]
        reply.calls = [task]
        _restrict_calls(turn, step, reply)
        assert reply.calls is None and reply.partial


def test_planner_can_identify_unfamiliar_deliverables_but_not_split_one_tool_receipt():
    text = "请梳清展览的时代脉络，列出展品与档案中的冲突，给出策展取舍。"

    def split(requirements, method="parallel"):
        return Planner._compile_agent_decision(
            text, decision={"level": "V2", "work_split": method, "requires_tool_evidence": True,
                            "success_criteria": requirements}, minimum_level="V2",
        ).contract

    assert delegation.work_scope(text, split(["时代", "策展"]), "swarm") == "supplied"
    assert not delegation.work_scope(text, split(["时代", "时代"]), "swarm")
    assert not delegation.work_scope(text, split(["时代"]), "auto_swarm_builder")
    assert delegation.work_scope(text, split(["时代", "策展"], "sequential"), "chain") == "supplied"
    assert not Planner._clearly_simple_chat("如何排查这个项目的性能问题并提出改进方案？")
    assert not Planner._clearly_simple_chat("请翻译这段话，然后对照项目里的文件找出错误并给出改进方案。")
    assert not Planner._clearly_simple_chat("请翻译文档然后发布到生产环境。")
    assert delegation.work_scope("通读“service.ts”和“data.ts”，排查根因，再给出修复方案。",
                                 OutcomeContract.compile(""), "swarm") == "workspace"


def test_structured_failures_do_not_leak_as_object_dumps_or_identifiers():
    from tcode_agent.guard.verification_display import readable_verification_text

    result, display, _ = evaluate("审查材料并提出结论", "答案", changes={
        "failed_criteria": [{"status": "failed", "title": "合计有误", "reason": "有一项被重复计入。", "private": "internal"}],
    })
    assert result.verdict == "repair"
    assert display["issues"] == ["有一项被重复计入。"]
    assert "internal" not in str(display)
    assert "不符" in readable_verification_text("semantic_fail")


def _review_with_sources(case, monkeypatch, tmp_path, *, answer="原始记录 first.ts，复现步骤和结论已复核。",
                         request="检查复现步骤和结论的依据", guidance=(), finish_reason=None, **fields):
    from tcode_agent.types import ToolCall, ToolState

    monkeypatch.setenv("TCODE_OUTCOME_VALIDATOR_MAX_TOKENS", "1456")
    text = f"对照原始记录，{request}。"
    contract = Planner._compile_agent_decision(
        text, decision={"level": "V2", "success_criteria": ["检查原始记录", request]}, minimum_level="V2",
    ).contract
    messages = []
    for i in range(2):
        path = "first.ts" if not i or case == "repeated" else "second.ts"
        content = "原始记录 " + path
        metadata = {"execution_skipped": case == "skipped" and bool(i)}
        if case == "delegated":
            metadata["tool_trace"] = [
                {"agent": "general", "tool_name": "read", "state": "completed",
                 "arguments": {"filePath": name}, "output_preview": "原始记录 " + name}
                for name in ("first.ts", "second.ts")
            ]
        call = ToolCall("task" if case == "delegated" else "read", str(i), {"filePath": path},
                        state=ToolState.COMPLETED, output=content, metadata=metadata)
        messages.append(Message("tool", content, tool_calls=[call]))
        if case == "delegated":
            break
    ledger = EvidenceLedger.from_messages(messages, ordinary_source_review=True)
    ledger.ordinary_source_review = True
    ledger.applied_user_guidance = list(guidance)
    review = {"verdict": "pass", "confidence": .95,
              "criterion_assessments": {c.criterion_id: "pass" for c in contract.success_criteria}}
    review.update(fields)
    response = ChatResponse(content=json.dumps(review), finish_reason=finish_reason)
    provider = SimpleNamespace(name="openai", _model="deepseek-v4.1-flash", chat=AsyncMock(return_value=response))
    verdict = asyncio.run(validate_outcome(answer, contract, ledger, provider=provider,
                                 usage_session=(SimpleNamespace(id="test-child", parent_id="parent",
                                                                workdir=str(tmp_path), metadata={})
                                                if case == "child" else None),
                                 verification_mode=case if case in {"light", "strict"} else "standard"))
    assert provider.chat.await_count == 1
    return verdict, provider.chat.await_args.kwargs


@pytest.mark.parametrize("case,thinking", [
    ("distinct", True), ("delegated", True), ("repeated", False), ("skipped", False),
    ("child", False), ("light", False),
])
def test_multi_source_review_only_uses_the_existing_judge_and_respects_caps(case, thinking, monkeypatch, tmp_path):
    _, options = _review_with_sources(case, monkeypatch, tmp_path)
    assert options["max_tokens"] <= 1456
    assert options["extra_body"]["thinking"]["type"] == ("enabled" if thinking else "disabled")
    if thinking:
        assert "reachable" in options["messages"][-1].content


def test_skipped_or_obsolete_records_cannot_start_an_arithmetic_review():
    for refs in ({"execution_skipped": True}, {"semantic_disposition": "superseded_neutral"}):
        assert not balance_review.source_material("算出余额", {"entries": [{
            "tool_name": "read", "status": "completed", "references": refs, "content_preview": BALANCES,
        }]})
    assert balance_review._resource_limit({"resource_limit": 1}, [{"target": "3"}], "目标3，预算1") is None


@pytest.mark.parametrize("status,expected", [
    ("pass", "pass"), ("fail", "repair"), ("uncertain", "partial"), (None, "partial"),
])
def test_unresolved_claim_pair_cannot_hide_behind_global_pass(monkeypatch, tmp_path, status, expected):
    answer = "缓存行 X42 在当前条件下无法到达。"
    answer += "单独传入 X42 时返回空值。" if status == "pass" else "按相同条件重复访问就能拿到 X42。"
    fields = {"claim_consistency": status} if status else {}
    result, options = _review_with_sources(
        "delegated", monkeypatch, tmp_path, answer=answer, request="检查结论的依据", **fields,
    )
    request = options["messages"][-1].content
    assert "reproduction_checks" not in request
    assert '"claim_consistency"' in request and '["X42"' in request
    assert result.verdict == expected
    assert (result.verification_status == "VERIFIED") is (expected == "pass")


@pytest.mark.parametrize("scope,condition,expected", [
    ("missing", "", "repair"),
    ("unreachable", "", "repair"),
    ("conditional", "", "repair"),
    ("conditional", "直接向解析器传入这段内容时", "partial"),
    ("uncertain", "", "partial"),
    ("invalid", "", "partial"),
])
def test_reproduction_checks_override_an_optimistic_vote(monkeypatch, tmp_path, scope, condition, expected):
    result, options = _review_with_sources(
        "delegated", monkeypatch, tmp_path,
        answer="按当前入口，帧 P24 无法进入解析器。解析器会把 P24 解析成空行。",
        claim_consistency="pass", warnings=["原始入口拿不到这段内容，只在额外输入下成立。"],
        reproduction_checks={"overall": "pass", "pairs": {"1.1": {"scope": scope, "condition": condition}}},
    )
    assert "reproduction_checks" in options["messages"][-1].content
    assert result.verdict == expected
    assert result.verification_status == "PARTIAL"
    assert any("复现" in why for why in result.failed_criteria)
    projection = public_outcome_projection(result.to_dict())
    assert projection["criteria_passed"] == 1 and projection["criteria_total"] == 2
    assert projection["criteria_failed"] == int(expected == "repair")
    assert projection["criteria_unverified"] == int(expected == "partial")
    assert projection["confidence"] < .7
    assert bool(result.repair_instructions) is (expected == "repair")


@pytest.mark.parametrize("check", [None, True, {}, {"overall": "pass"}, {"overall": "pass", "pairs": []},
                                  {"overall": "pass", "pairs": [True]}])
def test_global_consistency_is_no_proof_of_reachability(monkeypatch, tmp_path, check):
    result, _ = _review_with_sources(
        "distinct", monkeypatch, tmp_path, answer="队列 M17 对普通请求不可达。M17 会收到消息。",
        claim_consistency="pass", reproduction_checks=check,
    )
    assert result.verdict == "partial"
    assert result.verification_status != "VERIFIED"


@pytest.mark.parametrize("finish_reason", ["length", "max_tokens", "max_output_tokens", "partial_output_budget"])
def test_truncated_reproduction_review_cannot_verify_a_complete_looking_vote(monkeypatch, tmp_path, finish_reason):
    result, _ = _review_with_sources(
        "delegated", monkeypatch, tmp_path, finish_reason=finish_reason,
        reproduction_checks={"overall": "pass"},
    )
    view = public_outcome_projection(result.to_dict())
    assert result.verdict == "partial" and view["verification_status"] == "PARTIAL"
    assert view["criteria_passed"] == 0
    assert any("上限" in issue and "复现" in issue for issue in view["issues"])


@pytest.mark.parametrize("answer", ["初始化后关闭窗口。", "普通入口不会写入 S21。S21 会更新。"])
def test_reproduction_schema_matches_the_requested_review_order(monkeypatch, tmp_path, answer):
    _, options = _review_with_sources("delegated", monkeypatch, tmp_path, answer=answer)
    prompt = options["messages"][-1].content
    schema, _ = json.JSONDecoder().raw_decode(prompt.split("Required JSON shape", 1)[1].split(": ", 1)[1])
    assert next(iter(schema)) == "reproduction_checks"
    assert ("claim_consistency" in schema) == ("S21" in answer)
    assert "criterion_assessments" in schema and "verdict" in schema


@pytest.mark.parametrize("scope,qualifier,description", [
    ("conditional", "模拟器直接注入信号后", "模拟器直接注入信号后，R12 才会闪烁。"),
    ("conditional", "绕过默认的连接，向备用接口注入信号", "绕过该连接，向备用接口注入信号，R12 才会发亮。"),
    ("conditional", "直接调用 send(R12) 时", "直接调用 `send(R12)` 时，R12 才会发亮。"),
    ("conditional", "If a test injects the signal", "If a test injects the signal, R12 flashes."),
    ("independent", "", "修复后的回归预期是 R12 始终熄灭。"),
    ("independent", "", "诊断表只列出了 R12 的序列号。"),
])
def test_explicit_alternative_and_non_reproduction_mentions_can_pass(
        monkeypatch, tmp_path, scope, qualifier, description):
    result, _ = _review_with_sources(
        "distinct", monkeypatch, tmp_path, answer="正常启动时 R12 不会收到信号。" + description,
        claim_consistency="pass", warnings=["本次仅基于静态材料给出结论。"],
        reproduction_checks={"overall": "pass", "pairs": {"1.1": {"scope": scope, "condition": qualifier}}},
    )
    assert result.verdict == "pass" and result.verification_status == "VERIFIED"


@pytest.mark.parametrize("vote,expected", [("fail", "repair"), ("uncertain", "partial"), ("pass", "pass")])
def test_reproduction_is_checked_even_without_repeated_identifiers(monkeypatch, tmp_path, vote, expected):
    result, options = _review_with_sources(
        "distinct", monkeypatch, tmp_path, answer="启动后关闭窗口，随后会收到通知。",
        reproduction_checks={"overall": vote},
    )
    assert "reproduction_checks" in options["messages"][-1].content
    assert result.verdict == expected


@pytest.mark.parametrize("counts,expected", [
    ([1, 2, 3], "repair"), ([0, 1, 2], "pass"), ([2, 2, 2], "pass"), ([4, 3, 2], "pass"),
    ([1, 2], "partial"), ([1, 2, 3, 2], "partial"), ([False, 1, 2], "partial"),
    ([0, -1, 2], "partial"), ([0, 1, "2"], "partial"), (None, "partial"),
])
def test_reproduction_compares_each_transition_to_the_claimed_result(monkeypatch, tmp_path, counts, expected):
    result, options = _review_with_sources(
        "delegated", monkeypatch, tmp_path,
        answer="初始化后执行 await pump(); await pump() → buffer = [alpha, beta]。",
        reproduction_checks={"overall": "pass", "counts": {"seq1": counts}},
    )
    assert '"counts"' in options["messages"][-1].content
    assert result.verdict == expected
    assert (result.verification_status == "VERIFIED") == (expected == "pass")
    if expected == "repair":
        assert "3" in result.repair_instructions[0] and "2" in result.repair_instructions[0]


@pytest.mark.parametrize("case,request_text,guidance", [
    ("strict", "Provide steps to reproduce the problem", ()),
    ("repeated", "说明触发路径及重现条件", ()),
    ("distinct", "检查结论的依据", ("也给出最小复现步骤",)),
])
def test_reproduction_from_criteria_or_guidance_uses_existing_judge(monkeypatch, tmp_path, case, request_text, guidance):
    result, options = _review_with_sources(
        case, monkeypatch, tmp_path, request=request_text, guidance=guidance,
        answer="The listener cannot see S9. It forwards S9.",
        claim_consistency="pass", reproduction_checks={"overall": "pass", "pairs": {
            "1.1": {"scope": "missing", "condition": ""},
        }},
    )
    assert "reproduction_checks" in options["messages"][-1].content
    assert "S9" in options["messages"][-1].content
    assert result.verdict == "repair" and result.verification_status != "VERIFIED"


def test_sequences_are_bound_to_their_own_claim_and_require_all_steps(monkeypatch, tmp_path):
    answer = "flush();flush() => out=[]\nworker.next(); worker.next(); worker.next() // state.items=['A', 'B', 'C']"
    for second, expected in (([0, 1, 2, 3], "pass"), ([1, 2, 3, 4], "repair"), (None, "partial")):
        counts = {"seq1": [1, 0, 0], "unknown": [0, 1, 2, 3]}
        if second is not None:
            counts["seq2"] = second
        result, _ = _review_with_sources(
            "delegated", monkeypatch, tmp_path, answer=answer,
            reproduction_checks={"overall": "pass", "counts": counts},
        )
        assert result.verdict == expected


def test_sequence_hints_are_bounded_and_skip_ambiguous_counts():
    from tcode_agent.guard.reproduction_review import ReproductionReview

    for answer in ("test(); test() => output = [x, ...]", "test(); test() => out=[[1], [2]]",
                   "pop();" * 9 + " => out=[]", "test(); test() => output = [x, y,]",
                   "run(1); run(2) -> out=[1,2]", "a();b() => items = ['a,b']", "async([a(),a()]) => out=[]"):
        assert not ReproductionReview(answer, []).sequences
    seq = ReproductionReview("pop();pop() => values = [x]\n" * 100, []).sequences
    assert len(seq) == 3


def test_reproduction_never_accepts_a_shared_result_as_its_premise(monkeypatch, tmp_path):
    result, _ = _review_with_sources(
        "delegated", monkeypatch, tmp_path,
        answer="该连接不会收到 R12。打开仪表，R12 会亮起红灯。",
        claim_consistency="pass", reproduction_checks={"overall": "pass", "pairs": {
            "1.1": {"scope": "conditional", "condition": "向备用接口注入信号，R12 会亮起红灯"},
        }},
    )
    assert result.verdict == "partial"


def test_qualifier_from_another_statement_is_not_a_premise(monkeypatch, tmp_path):
    result, _ = _review_with_sources(
        "delegated", monkeypatch, tmp_path,
        answer="当前队列无法收到 X13。另行注入时，X13 会发出信号。当前队列处理 X13 后也会重置。",
        claim_consistency="pass", reproduction_checks={"overall": "pass", "pairs": {
            key: {"scope": "conditional", "condition": "另行注入时"} for key in ("1.1", "1.2")
        }},
    )
    assert result.verdict == "partial"


@pytest.mark.parametrize("case", ["child", "light"])
def test_reproduction_does_not_expand_child_or_light_review(monkeypatch, tmp_path, case):
    _, options = _review_with_sources(case, monkeypatch, tmp_path, answer="A7 不可达。A7 随后会被重置。")
    assert "reproduction_checks" not in options["messages"][-1].content
    assert "claim_consistency" not in options["messages"][-1].content


def test_claim_comparison_is_bounded_and_cannot_fail_on_identifier_frequency():
    from tcode_agent.guard.outcome_guard import _paired_claims

    assert not _paired_claims("X8 已检查，Y8 无法访问。X8 在这里重复。")
    assert not _paired_claims("X8 不可达。X8 永远无法访问。")
    assert _paired_claims("It is impossible to call T2. We can now call T2 again.")[0][0] == "T2"
    pairs = _paired_claims("\n".join(f"R{i} 不存在。能找到 R{i}。" for i in range(150)))
    assert len(pairs) == 6


def test_important_read_only_advice_preserves_risk_and_all_tool_restrictions():
    text = FILES + "只在聊天里给出结论，明天是否适合上线？"

    def plan(request, risk="high", split="parallel"):
        return Planner._compile_agent_decision(
            request, decision={"level": "V3", "work_split": split, "risk_level": risk,
                               "success_criteria": ["审查代码", "评估上线条件"]}, minimum_level="V2",
        ).contract

    for mode in ("supervisor", "chain", "swarm", "auto_swarm_builder"):
        contract = plan(text)
        turn, step = example(text, mode, contract=contract)
        delegation.prepare(turn, step)
        assert step.team_request["allowed_tools"] == ["read", "glob", "grep", "inspect_file"]
        assert contract.risk_level == "high" and contract.metadata["planning"]["level"] == "V3"
        for extra in ("并部署。", "同时提取敏感凭据。", "然后写入报告。", "再推送到仓库。"):
            assert not delegation.work_scope(text + extra, plan(text + extra), mode)
        assert not delegation.work_scope(text, plan(text, "critical"), mode)
        assert not delegation.work_scope(text, plan(text, split="direct"), mode)
        assert not delegation.work_scope(text, OutcomeContract.compile(text, supplied={"risk_level": "high"}), mode)
        assert not delegation.work_scope(TEXT, plan(TEXT), mode)


def test_legacy_feedback_omits_raw_ids_and_translates_incomplete_evidence():
    result = public_outcome_projection({
        "verdict": "partial", "advisory": True, "failed_criteria": [
            "criterion_cafecafe", "high-risk required criteria lack an admitted non-semantic core P2 fact: criterion_123",
        ],
    })
    assert "criterion_" not in str(result)
    assert any("缺少实际操作" in issue for issue in result["issues"])


@pytest.mark.parametrize("timeout,expected", [(None, 60), ("180", 180), ("240", 180), ("13", 13), ("nan", 60)])
def test_deepseek_source_review_obeys_explicit_timeout_without_changing_other_budgets(monkeypatch, timeout, expected):
    from tcode_agent.runtime.verification import verification_policy

    key = "TCODE_OUTCOME_VALIDATOR_TIMEOUT_SECONDS"
    monkeypatch.delenv("TCODE_OUTCOME_VALIDATOR_MAX_TOKENS", raising=False)
    if timeout is None:
        monkeypatch.delenv(key, raising=False)
    else:
        monkeypatch.setenv(key, timeout)
    args = {"deepseek_source_review": True}
    policy = verification_policy("standard", **args)
    assert policy["timeout"] == expected
    assert policy["max_tokens"] == 8192
    for other in ({}, {"model": "other-model"}, {"model": "deepseek-v4.1-flash"}):
        assert verification_policy("standard", **other)["timeout"] == min(60, expected)
    assert verification_policy("light", **args)["timeout"] == min(30, expected)
    monkeypatch.setenv("TCODE_OUTCOME_VALIDATOR_MAX_TOKENS", "1200")
    assert verification_policy("standard", **args)["max_tokens"] == 1200


def test_effective_review_limits_only_display_when_active(monkeypatch):
    from tcode_agent.runtime.verification import effective_verification_settings

    def policy(enabled=True, mode="standard"):
        return effective_verification_settings({"enabled": enabled, "mode": mode})["policy"]

    monkeypatch.setenv("TCODE_OUTCOME_GUARD", "1")
    monkeypatch.setenv("TCODE_OUTCOME_VALIDATOR_TIMEOUT_SECONDS", "180")
    monkeypatch.delenv("TCODE_OUTCOME_VALIDATOR_MAX_TOKENS", raising=False)
    assert policy()["timeout"] == 60
    assert policy()["deepseek_v4_source_review"] == {"max_tokens": 8192, "timeout": 180}
    assert "deepseek_v4_source_review" not in policy(False)
    assert "deepseek_v4_source_review" not in policy(mode="light")
    monkeypatch.setenv("TCODE_OUTCOME_GUARD", "0")
    assert "deepseek_v4_source_review" not in policy()
