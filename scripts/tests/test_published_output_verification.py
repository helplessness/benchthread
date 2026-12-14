import hashlib
from types import SimpleNamespace as NS

import pytest

from tcode_agent.guard.deterministic_verifiers import verified_publication_links, verify_criterion_deterministic
from tcode_agent.runtime.evidence_ledger import EvidenceLedger
from tcode_agent.task.outcome_planner import OutcomeContractPlanner


@pytest.mark.parametrize("source", [
    "DOI 10.55400/journal.2029.0142",
    "`10.77881/reports/supplement.pdf`",
    "`doi:10.77881/old(archive).supplement`",
    "https://example.org/papers/source.pdf?download=1",
    "[原文](https://example.org/file.pdf)",
])
def test_download_source_identifier_is_not_a_destination(tmp_path, source):
    prompt = f"下载 {source} 的文件，保存到当前工作区。"
    plan = OutcomeContractPlanner.plan(prompt, workspace_root=str(tmp_path))
    assert plan.reason_code == "current_workspace_file_delivery"
    assert not plan.targets
    assert not plan.contract.success_criteria[0].expected_artifacts
    named = OutcomeContractPlanner.plan(prompt + "请保存为 final.pdf。", workspace_root=str(tmp_path))
    assert named.targets == ("final.pdf",)


def test_unnamed_download_contract_does_not_replace_higher_risk_planning(tmp_path):
    root = str(tmp_path)
    english = OutcomeContractPlanner.plan(
        "Download https://example.org/source.pdf into the current workspace.", workspace_root=root)
    assert english.reason_code == "current_workspace_file_delivery"
    risky = OutcomeContractPlanner.plan(
        "下载 https://example.org/source.pdf 保存到当前工作区，然后发布到生产环境。", workspace_root=root)
    assert risky.reason_code != "current_workspace_file_delivery"


@pytest.mark.parametrize("scenario", [
    "current", "old", "failed", "fake", "tampered", "wrong_name", "right_name",
    "wrong_directory", "right_directory", "outside",
])
def test_download_receipt_checks_actual_file_without_weakening_explicit_paths(tmp_path, scenario):
    root = tmp_path / "workspace"
    root.mkdir()
    prompt = "下载 DOI 10.55400/journal.2029.0142 的文件，保存到当前工作区。"
    if scenario in {"wrong_name", "right_name"}:
        prompt += "请写入 final.pdf。"
    if scenario in {"wrong_directory", "right_directory"}:
        prompt += "请写入 reports/final.pdf。"
    plan = OutcomeContractPlanner.plan(prompt, workspace_root=str(root))
    relative = {"right_name": "final.pdf", "wrong_directory": "elsewhere/final.pdf",
                "right_directory": "reports/final.pdf", "outside": "../outside.pdf"}.get(scenario, "imports/actual.pdf")
    path = root / relative
    path.parent.mkdir(exist_ok=True)
    contents = b"downloaded bytes"
    path.write_bytes(b"changed since import" if scenario == "tampered" else contents)
    receipt = {"path": relative, "size": len(contents), "sha256": hashlib.sha256(contents).hexdigest()}
    ledger = EvidenceLedger.from_messages([] if scenario == "old" else [
        NS(role="tool", content="test", tool_calls=[NS(
            tool_name="untrusted_mcp" if scenario == "fake" else "artifact_import",
            call_id="import-call", state="error" if scenario == "failed" else "completed",
            arguments={}, metadata={"published_outputs": [receipt]},
        )]),
    ])
    criterion = plan.contract.success_criteria[0]
    criterion.verifier_refs = [ref for ref in criterion.verifier_refs if ref != "semantic"]
    result = verify_criterion_deterministic(f"已保存 `{relative}`", criterion, plan.contract, ledger,
                                            workspace_root=str(root))
    assert result.status == ("pass" if scenario in {"current", "right_name", "right_directory"} else "fail")


@pytest.mark.parametrize("case", [
    "published", "inline_path", "explicit_directory", "explicit_root", "unauthenticated_tool",
    "failed_execution", "no_link", "wrong_link", "tampered", "symlink", "fenced_example",
    "read_prepared_input_and_preview",
    "managed_file_write", "unrelated_file_write",
])
def test_named_link_delivery_requires_a_current_publication_receipt(tmp_path, case):
    job = "native-" + "a" * 32
    direct_write = case in {"managed_file_write", "unrelated_file_write"}
    relative = "nested/report.txt" if direct_write else f"artifacts/local/{job}/nested/report.txt"
    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    content = b"42\n"
    path.write_bytes(content)

    target = "./report.txt" if case == "explicit_directory" else "report.txt"
    location = "在工作区根目录" if case == "explicit_root" else ""
    prompt = f"实际执行计算，{location}生成 {target} 并给我可打开的文件链接。"
    if case == "read_prepared_input_and_preview":
        prompt = "运行项目配置中的初始化脚本，然后读取项目内生成的 initialized.txt，把内容写到 report.txt，并给我可点击预览的文件。"
    contract = OutcomeContractPlanner.plan(prompt, workspace_root=str(tmp_path)).contract
    criterion = contract.success_criteria[0]
    assert criterion.expected_artifacts == [{"path": "report.txt", "required": True}]
    linked = f"[结果文件](/workspace/{relative})"
    if case == "inline_path":
        linked = f"结果文件： `/workspace/{relative}`"
    elif case == "fenced_example":
        linked = f"```markdown\n[示例](/workspace/{relative})\n```"
    elif case == "no_link":
        linked = f"保存到了 {relative}"
    elif case == "wrong_link":
        linked = f"[结果文件](https://example.com/{relative})"
    elif case == "tampered":
        path.write_bytes(b"43\n")
    elif case == "symlink":
        path.unlink()
        replacement = tmp_path / "copy.txt"
        replacement.write_bytes(content)
        path.symlink_to(replacement)
    ledger = EvidenceLedger.from_messages([NS(role="tool", content="exported", tool_calls=[
        NS(
            tool_name="user_supplied_plugin" if case == "unauthenticated_tool" else "write" if direct_write else "exec",
            call_id="tool-call", state="error" if case == "failed_execution" else "completed",
            arguments={"command": "fixture"}, metadata={
                "sandbox": True, "backend": "desktop-linux", "sandbox_job_id": job,
                "relative_path": "nested/other.txt" if case == "unrelated_file_write" else relative,
                "published_outputs": [{"path": relative, "size": len(content), "sha256": hashlib.sha256(content).hexdigest()}],
            },
        )
    ])])
    result = verify_criterion_deterministic(linked, criterion, contract, ledger, workspace_root=str(tmp_path))
    recovered = verified_publication_links(contract, ledger, str(tmp_path))
    blocked_recovery = {
        "explicit_directory", "explicit_root", "unauthenticated_tool", "failed_execution",
        "tampered", "symlink", "unrelated_file_write",
    }
    assert bool(recovered) == (case not in blocked_recovery)
    delivered = case in {"published", "inline_path", "read_prepared_input_and_preview", "managed_file_write"}
    assert result.status == ("pass" if delivered else "fail")
    if delivered:
        assert result.artifact_refs[0]["requested_path"] == "report.txt"
        assert result.artifact_refs[0]["path"] == str(path)
        criterion.verifier_refs = ["artifact_exists"]
        exists = verify_criterion_deterministic(linked, criterion, contract, ledger, workspace_root=str(tmp_path))
        assert exists.status == "pass"
