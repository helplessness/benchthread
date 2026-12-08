import hashlib
from types import SimpleNamespace as NS

import pytest

from tcode_agent.guard.deterministic_verifiers import verified_publication_links, verify_criterion_deterministic
from tcode_agent.runtime.evidence_ledger import EvidenceLedger
from tcode_agent.task.outcome_planner import OutcomeContractPlanner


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
