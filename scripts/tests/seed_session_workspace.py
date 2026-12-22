"""Synthetic project for the isolated session-workspace Desktop acceptance test."""
import json
import sys
from contextlib import closing
from pathlib import Path

from tcode_agent.evidence import EvidenceStore, build_evidence_record
from tcode_agent.research import ResearchTopicStore
from tcode_agent.research.experiment_store import ResearchExperimentStore
from tcode_agent.research.store import ResearchEventStore


def seed(profile: Path, workdir: Path, *, corrected=False):
    marker = profile / "test-instance.json"
    if not (profile.name.startswith("tcode-isolated-") and marker.is_file()
            and json.loads(marker.read_text())["isolated"] is True
            and workdir.is_relative_to(profile / "runtime/workdirs") and workdir.is_dir()):
        raise ValueError("Only isolated Desktop workspaces are accepted")
    owner = dict(tenant_id=workdir.parent.parent.name, user_id=workdir.parent.name, workspace_id=workdir.name)
    project, _ = ResearchTopicStore.ensure_project(
        title="校准记录", research_id="calibration", **owner, workdir=str(workdir),
    )
    if not corrected:
        with (workdir / "交接记录.txt").open("x", encoding="utf-8") as stream:
            stream.write("实验室 🔍\n已更换探头。\n未选中的记录。\n")
        with closing(ResearchEventStore._connect(str(workdir))) as db, db:
            db.execute(
                "INSERT INTO research_findings(finding_id,schema_version,tenant_id,user_id,workspace_id,research_id,"
                "statement,provenance,evidence_ids_json,created_by,created_at,updated_at,idempotency_key) "
                """VALUES ('finding',1,?,?,?,?,'读数下降。校准是唯一原因。','user_stated','["log"]',?,'','','sample')""",
                (*owner.values(), project.research_id, owner["user_id"]),
            )
    store = ResearchExperimentStore
    scope = dict(**owner, workdir=str(workdir))
    if corrected:
        experiment, = store.list_experiments(project.research_id, **scope)
    else:
        hypothesis = store.create_hypothesis(research_id=project.research_id, statement="漂移变化", **scope)
        store.set_hypothesis_status(hypothesis.hypothesis_id, "approved", **scope)
        experiment = store.create_experiment(research_id=project.research_id, hypothesis_id=hypothesis.hypothesis_id,
                                             title="漂移量比较", **scope)
    baseline = dict(id="baseline", label="校准前", values=[1, 1.4], mean=1.2, kind="measurement", metric="漂移量",
                    unit="mV", conditions="25 °C", method="同一仪器", min_repeats=2, issues=[])
    batches = [baseline, dict(baseline, id="compare", label="校准后", baseline_id="baseline", values=[0.7, 0.9],
                              mean=0.8, delta=-0.4)]
    if corrected:
        batches.append(dict(baseline, id="corrected", label="校正记录", supersedes_id="baseline",
                            conditions="35 °C", correction_reason="温度录入有误"))
    version = 2 if corrected else 1
    store.save_goal_record(experiment.experiment_id, research_id=project.research_id, **scope, record={
        "id": str(version), "session_id": "logged", "goal_id": "goal", "revision": version,
        "objective": "比较均值", "criteria": "核对原始材料", "note": "不要转交整条记录",
        "status": "completed", "progress": "", "jobs": [], "batches": batches, "files": [],
    })
    # This helper runs out of process, with no desktop lease. Stamp only
    # the already-enrolled synthetic workspace, never a guessed local ID.
    from .desktop_evidence_fixture import synthetic_evidence
    log = build_evidence_record(
        evidence_id="log", content="温度也变了，探头更换未确认。" if corrected else "复测时更换了探头。",
        locator="交接记录第 3 行" if corrected else "交接记录第 2 行",
        title="交接记录", workdir=str(workdir), defer_embedding=True,
    )
    with synthetic_evidence(workdir):
        EvidenceStore.save([log], workdir=str(workdir))
    return project.research_id


if __name__ == "__main__":
    print(seed(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), corrected=sys.argv[3:] == ["--correct"]))
