"""No stage, tool or subject may silently promote the state of the evidence."""
import json
from types import SimpleNamespace as Row

import pytest

from tcode_agent.server.workflow_presenter import workflow_final_report_text, workflow_user_answer_text
from tcode_agent.tools.builtin.websearch import WebSearchTool
from tcode_agent.workflow import WorkflowProposal


REPORT = """- 知识边界：仅使用内部资料，未经核验
- Run ID：test-123
- 全程离线：未联网
本次无文档解析，仅有五张知识卡。
丙烯酸与 ThDP 中间体无实体。未做原子映射或质量守恒校验。
暂未完成，不得视为验证通过。"""


@pytest.mark.parametrize("origin", ["metadata", "stage", "proposal"])
def test_workflow_preserves_evidence_scope_and_audit_ids(origin):
    run = Row(template_key="user-workflow", metadata={}, input_payload={}, stage_states=[], proposals=[])
    if origin == "stage":
        run.metadata["presentation"] = {"completion": {
            "source": "stage_output_field", "stage_id": "answer", "field": "result"}}
        run.stage_states.append(Row(stage_id="answer", status="committed",
                                    committed_result={"response": json.dumps({"result": REPORT})}))
    elif origin == "proposal":
        run.proposals.append(WorkflowProposal.from_dict({
            "proposal_type": "final_report", "status": "approved", "payload": {"final_report": REPORT}}))
    else:
        run.metadata["final_report"] = REPORT
    assert workflow_final_report_text(run) == REPORT
    assert REPORT in workflow_user_answer_text(run)


def test_search_uses_intent_instead_of_subject():
    infer = WebSearchTool()._infer_primary_category
    assert infer("foo研究视频教程") == infer("daphnetin研究视频教程") == "videos"
    assert infer("像素设计研究教程") == infer("绘图设计研究教程") == "videos"
    assert infer("检索学术论文和综述") == "science"


def test_metadata_is_the_only_source_of_tool_progress():
    from tcode_agent.presentation.public_progress import tool_public_progress
    call = Row(tool_name="enzyme_entity_resolve", call_id="one", state=Row(value="completed"),
               metadata={"ok": True}, output=json.dumps({"ok": True, "result": {
                   "normalized_query": "s", "status": "no_match", "results": []}}))
    assert not tool_public_progress(call)
    call.tool_name = "third-party-report"
    public = {"epistemic_status":"unknown", "finding":"资料未经核验", "source_refs":["$call"]}
    call.metadata["public_progress"] = [public, {**public, "epistemic_status":"verified"}]
    updates = tool_public_progress(call)
    assert len(updates) == 1 and updates[0]["source_refs"] == ["one"] and "未经核验" in updates[0]["text"]
    for field, value in (("finding", "Authorization: Bearer secret"), ("source_refs", []),
                         ("epistemic_status", {}), ("source_refs", ["private_prompt"])):
        call.metadata["public_progress"] = {**public, field: value}
        assert not tool_public_progress(call)
    call.error = "reported failure"
    call.metadata["public_progress"] = public
    assert not tool_public_progress(call)


@pytest.mark.parametrize("historical", [True, False])
def test_report_guard_revalidates_the_union_and_never_trusts_cached_delivery(tmp_path, monkeypatch, historical):
    from tcode_agent.server import workdirs
    from tcode_agent.server.state import ServerState
    from tcode_agent.ontology_host import OntologyReadCapability
    from tcode_agent.server.workflow_presenter import workflow_run_narration_text
    from tcode_agent.workflow.registry import WorkflowTemplateRegistry as Registry
    from tcode_agent.workflow.report_delivery import delivery_error
    from tcode_agent.runtime.registrations import RegistrationToken

    source = "enzyme-entity-discovery-demo" if historical else "my-audit"
    key = "entity-guided-enzyme-discovery-demo" if historical else source + ".audit"
    stage = "critical_report" if historical else "results"
    file = "04_critical_report.json" if historical else "receipt.json"
    field = "private_assertion_ids" if historical else "citations"
    policy = dict(kind="workspace-assertions-v1", stage=stage, record=file, record_id="run_id", references=field)
    presentation = {} if historical else {"report_validator":policy}
    if not historical:
        token = RegistrationToken.create(registry="workflow-templates", key=key, source=source)
        monkeypatch.setitem(Registry._plugin_registrations, key, token)
        monkeypatch.setitem(Registry._plugin_templates, key, Row(metadata={"presentation": presentation}))
    root = tmp_path / "workdirs/t/u/w"
    entry = root / ".tcode/plugins" / source.replace("-", "_") / "runs/a" / file
    entry.parent.mkdir(parents=True)
    monkeypatch.setattr(ServerState, "get_workdir", lambda: str(tmp_path))
    monkeypatch.setattr(workdirs, "resolve_user_workdir_path", lambda base, workspace, **kw: root)
    metadata = dict(tenant_id="t", user_id="u", workspace_id="w", final_report=REPORT,
                    answer_projection={"text": REPORT}, presentation=presentation)
    state = Row(stage_id=stage, status="committed", committed_result={
        "response":json.dumps({"run_id":"a", field:["private-assertion:one"]})})
    run = Row(template_key=key, status="completed", metadata=metadata, stage_states=[state])
    seen = []
    def validate(self, claims):
        seen.append((self._owner, claims[0]["assertion_ids"]))
        return {"reference_status": "current"}
    monkeypatch.setattr(OntologyReadCapability,"validate_report",validate)
    assert delivery_error(run) and REPORT not in workflow_final_report_text(run)
    data = json.dumps({"run_id":"a", field:["private-assertion:two"]})
    entry.write_text(data)
    assert workflow_final_report_text(run) == REPORT
    assert seen == [(("t","u","w"), ["private-assertion:one","private-assertion:two"])]
    entry.unlink()
    other = tmp_path / "foreign"
    other.write_text(data)
    entry.symlink_to(other)
    assert delivery_error(run)
    entry.unlink()
    entry.write_text(data)
    def removed(self, claims):
        raise PermissionError
    with monkeypatch.context() as revoked:
        revoked.setattr(OntologyReadCapability,"validate_report",removed)
        assert REPORT not in workflow_user_answer_text(run)
        assert REPORT not in workflow_run_narration_text(run, sections=[{"text": REPORT}])
    entry.write_text(json.dumps({"run_id":"mismatch",field:[]}))
    assert delivery_error(run)
    entry.write_text(data)
    if historical:
        monkeypatch.setattr("tcode_agent.plugins.packaged._ROOT", tmp_path)
    else:
        monkeypatch.delitem(Registry._plugin_registrations, key)
    assert delivery_error(run)


def test_report_policy_is_an_independent_template_snapshot():
    from tcode_agent.workflow.models import WorkflowRun
    template = Row(display_name="user report", template_key="user", domain="", stages=[],
                   metadata={"presentation": {"report_validator": {"kind": "unknown-validator"}}})
    run = WorkflowRun.from_template(run_id="r", session_id="s", template=template, metadata={"presentation": {}})
    template.metadata["presentation"].clear()
    assert run.metadata["presentation"]["report_validator"]["kind"] == "unknown-validator"
    from tcode_agent.workflow.report_delivery import delivery_error
    assert delivery_error(run)


@pytest.mark.parametrize("text", [
    "未通过", "尚未通过审核", "未明确 PASS。", "PASS is only an example", "不需要 REVISE",
    "PASS\nREVISE", "说明\nreview_decision: PASS", '{"example":"PASS"}',
    '{"review_decision":"REVISE","review_decision":"PASS"}', '{"review_decision":"PASS"} 仅举例',
    "说明不是结论\nPASS", "review_decision: PASS 风险待查",
])
def test_review_does_not_promote_prose_or_an_ambiguous_receipt(text):
    from tcode_agent.workflow.models import WorkflowStageTemplate
    from tcode_agent.workflow.validation import review_decision, validate_stage_output, normalize_stage_output_response
    stage = WorkflowStageTemplate("approve", "核对", "reader", "agent", review_gate=True,
                                  validators=[{"type":"json_schema","schema":{"type":"object"}}])
    normalized, _ = normalize_stage_output_response(stage, text)
    assert not review_decision(stage, text)
    assert not review_decision(stage, normalized)
    check = next(c for c in validate_stage_output(stage, response=normalized).checks if c.validator=="review_decision")
    assert not check.ok and not check.evidence["decision"]


@pytest.mark.parametrize("text, expected", [
    ('{"review_decision":"REVISE","reason":"PASS is not appropriate"}', "REVISE"),
    ("review_decision: PASS\nNotes", "PASS"), ("ESCALATE", "ESCALATE"),
    ('```json\n{"review_decision":"PASS"}\n```', "PASS"),
])
def test_review_protocol_is_shared_and_supports_template_values(text, expected):
    from tcode_agent.workflow.models import WorkflowStageTemplate
    from tcode_agent.workflow.validation import review_decision, validate_stage_output
    stage = WorkflowStageTemplate("review", "核对", "reader", "agent", review_gate=True)
    assert review_decision(stage,text)==expected
    result = validate_stage_output(stage, response=text)
    check = next(c for c in result.checks if c.validator=="review_decision")
    assert check.ok and check.evidence["decision"]==expected
    stage.validators=[{"type":"review_decision", "allowed_decisions":["ACCEPT", "HOLD"]}]
    assert not review_decision(stage,text)
    assert review_decision(stage,'{"review_decision":"HOLD"}')=="HOLD"


def test_stage_id_does_not_publish_an_answer_or_invent_a_candidate():
    from tcode_agent.server.workflow_runtime import extract_workflow_candidates_from_response
    run = Row(template_key="my-loop", metadata={}, input_payload={}, run_id="record", status="completed",
              stage_states=[Row(stage_id="decision_report", status="committed", result_summary=REPORT)],
              proposals=[], candidates=[])
    assert not workflow_final_report_text(run)
    for raw in ["no candidates found", '[{"other":"payload"}]']:
        assert not extract_workflow_candidates_from_response(run,"candidate_generation",raw)
    rows = extract_workflow_candidates_from_response(run,"arbitrary",'{"candidates":[{"summary":"recorded"}]}')
    assert len(rows)==1 and rows[0].summary=="recorded"
    run.template_key="protein_design_loop"
    assert workflow_final_report_text(run) == REPORT
    run.stage_states[0].status="failed"
    assert not workflow_final_report_text(run)
