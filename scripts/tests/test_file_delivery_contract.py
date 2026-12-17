"""File contents, the final chat message and explicitly requested reads have separate checks."""
import asyncio

import pytest

from tcode_agent.task.outcome_contract import OutcomeContract
from tcode_agent.task.outcome_planner import OutcomeContractPlanner as Planner


@pytest.mark.parametrize("prompt,name", [
    ("根据 roster.csv 新建 groups.jsonl。每组输出一行 JSON 对象。请读回核对。", "groups.jsonl"),
    ("请先读 rules.py 和 rows.json，生成 labels.jsonl，每个样本输出一行 JSON。", "labels.jsonl"),
    ("把结果按严格 JSON 格式写入 cache.json，聊天里只给出文件名。", "cache.json"),
    ("请生成一个 JSON 文件 report.json，保存后不要输出 JSON。", "report.json"),
    ("Write valid JSON to account.json and tell me when it's ready.", "account.json"),
    ("Generate export.jsonl with one JSON object per line. No JSON in the reply.", "export.jsonl"),
    ("Write report.json as strict JSON. Only return the path in chat.", "report.json"),
    ("按 JSON 格式写进 cfg.json，核对后返回文件路径。", "cfg.json"),
])
def test_file_serialization_does_not_constrain_the_chat_reply(tmp_path, prompt, name):
    plan = Planner.plan(prompt, workspace_root=str(tmp_path))
    assert plan.targets == (name,)
    assert plan.reason_code == "explicit_file_mutation_target"
    assert not any(d.kind == "json" for d in plan.contract.deliverables)
    assert any("artifact_changed" in c.verifier_refs for c in plan.contract.success_criteria)
    assert not any("json" in c.verifier_refs for c in plan.contract.success_criteria)
    assert plan.contract.semantic_validation == "always"


@pytest.mark.parametrize("ending,fmt", [
    ("另外在聊天里返回一个 JSON 对象。", None),
    ("最终回复使用 JSON 格式。", None),
    ("最后只输出 JSON。", None),
    ("只输出 JSON。", None),
    ("同时用 JSON 回复文件摘要。", None),
    ("Return JSON only in your reply.", None),
    ("Also reply with a JSON object.", None),
    ("", {"type": "json_schema", "schema": {"type": "object"}}),
])
def test_explicit_reply_and_written_file_are_both_checked(tmp_path, ending, fmt):
    plan = Planner.plan("请写入 report.csv。" + ending, workspace_root=str(tmp_path), output_format=fmt)
    assert plan.targets == ("report.csv",)
    assert any(d.kind == "json" and d.name == "final_response" for d in plan.contract.deliverables)
    checks = {v for c in plan.contract.success_criteria for v in c.verifier_refs}
    assert {"artifact_changed", "json_schema" if fmt else "json"} <= checks


def test_external_contract_and_response_only_precedence(tmp_path):
    root = str(tmp_path)
    explicit = Planner.plan("请写入 report.json，最终给 JSON 格式。", workspace_root=root,
                            supplied={"deliverables": [{"name": "final_response", "kind": "message"}]})
    assert explicit.source == "explicit"
    assert explicit.contract.deliverables[0].kind == "message"
    for prompt in ("只读 sample.json，聊天中返回 JSON。", "生成一个符合标准的 JSON", "用 JSON 回复。"):
        plan = Planner.plan(prompt, workspace_root=root)
        assert not plan.targets and plan.reason_code == "structured_output_requirement"
    assert OutcomeContract.compile("不要 JSON，只要文字").deliverables[0].kind == "message"


@pytest.mark.parametrize("prompt,target", [
    ("请根据 input.json 新建 rows.jsonl，每条输出一行 JSON 对象。完成后读回成品。", "rows.jsonl"),
    ("先读 format.ts 和 samples.json，按函数生成 results.jsonl，每组输出一行 JSON 对象。", "results.jsonl"),
])
def test_json_lines_are_a_file_contract_even_when_the_inputs_are_json(tmp_path, prompt, target):
    plan = asyncio.run(Planner.plan_turn(prompt, workspace_root=str(tmp_path)))
    assert plan.targets == (target,)
    assert not any(d.kind == "json" for d in plan.contract.deliverables)


@pytest.mark.parametrize("prompt", [
    "为什么不返回 JSON？", "如何返回 JSON 对象？", "请在聊天解释 JSON 格式的意思。",
    "请不要回复 JSON。", "只读 info.json，回复文件是否符合 JSON 规范。", "Don't reply with JSON.",
    "How to return JSON?", "Do not respond in JSON.", "请给我 JSON 文件的下载链接。",
])
def test_non_requests_do_not_force_json_chat(prompt):
    assert OutcomeContract.compile(prompt).deliverables[0].kind == "message"


def test_json_reply_is_no_substitute_for_the_file(tmp_path):
    from tcode_agent.guard.outcome_guard import _deterministic_validation

    fmt = "请生成 rows.jsonl，每组输出一行 JSON 对象。"
    chat = Planner.plan(fmt, workspace_root=str(tmp_path))
    both = Planner.plan(fmt + "在聊天返回 JSON。", workspace_root=str(tmp_path))

    def valid(plan, answer):
        result = _deterministic_validation(answer, plan.contract, schema_validator=None, workspace_root=str(tmp_path))
        return not result.failed_criteria and not result.missing_deliverables

    assert not valid(chat, '{"ok":true}')
    assert not valid(both, '{"ok":true}')
    (tmp_path / "rows.jsonl").write_text('{"n":1}\n{"n":2}\n', encoding="utf-8")
    assert valid(chat, "已写入两行。")
    assert not valid(both, "已写入两行。")
    assert valid(both, '{"ok":true}')


@pytest.mark.parametrize(("request_text", "files"), [
    ("先读 data.json。生成 cards.csv。data.json 中包含原始数据。", ("cards.csv",)),
    ("Read a.txt and write b.csv. a.txt contains entries.", ("b.csv",)),
    ("先读 in.csv 和 old.csv。新建 report.csv，另写入 check.txt。old.csv 用于比对。", ("report.csv", "check.txt")),
    ("先读 config.json，再原地修改 config.json。", ("config.json",)),
    ("先读 config.json，只在聊天生成一个 JSON 对象。", ()),
    ("新建以下文件\none.txt、two.txt", ("one.txt", "two.txt")),
])
def test_mutation_intent_stays_with_the_file(tmp_path, request_text, files):
    assert Planner.plan(request_text, workspace_root=str(tmp_path)).targets == files


@pytest.mark.parametrize(("prompt", "expected"), [
    ("请把我刚上传的《样例.pdf》从原文解析并收录到当前工作区的文献库，再生成研究 Wiki 的待审核提案。", ()),
    ("根据附件样例.pdf生成概述。", ()),
    ("根据《样例.pdf》生成《说明.md》。", ("说明.md",)),
    ("根据样例.pdf 生成报告。", ()),
    ("把《样例.pdf》原地修改一下。", ("样例.pdf",)),
    ("请修改《样例.pdf》。", ("样例.pdf",)),
    ("Use the attached sample.pdf and generate report.md", ("report.md",)),
])
def test_uploaded_sources_are_not_file_deliveries(tmp_path, prompt, expected):
    name = "sample.pdf" if "sample.pdf" in prompt else "样例.pdf"
    message = prompt + f"\n\n### File: {name}\nPath: /workspace/upload/{name}"
    assert Planner.plan(message, workspace_root=str(tmp_path)).targets == expected
